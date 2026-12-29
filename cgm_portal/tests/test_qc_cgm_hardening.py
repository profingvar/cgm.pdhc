"""QC Batch #4 hardening (DEBT-57..59).

Covers: INV-04 boot guards, constant-time X-Push-Secret / X-Service-Key
checks, CSRF on CGM's own portal forms, ProxyFix, and the committed
.dockerignore / loopback compose bindings.
"""
import hmac
import os
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest

from app import InsecureConfigError, create_app
from app.extensions import db as _db
from config import TestConfig
from pdhc_keyauth import security as keyauth_security

PORTAL_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = PORTAL_DIR.parent


# ---------------------------------------------------------------------------
# Boot guards (INV-04)
# ---------------------------------------------------------------------------

def _prod_config(secret_key, database_url='sqlite:///:memory:'):
    class ProdLike(TestConfig):
        TESTING = False
        SECRET_KEY = secret_key
        SQLALCHEMY_DATABASE_URI = database_url
        SYNC_ENABLED = False
    return ProdLike


@pytest.fixture
def no_cgm_env(monkeypatch):
    monkeypatch.delenv('CGM_ENV', raising=False)


@pytest.mark.parametrize('bad_key', ['', '   ', 'change-me', 'CHANGE-ME', 'dev', 'short-key-15chr'])
def test_boot_refuses_bad_secret_key(no_cgm_env, bad_key):
    with pytest.raises(InsecureConfigError) as exc:
        create_app(_prod_config(bad_key))
    assert 'SECRET_KEY' in str(exc.value)
    if len(bad_key.strip()) > 5:
        assert bad_key not in str(exc.value)  # never echo the value


@pytest.mark.parametrize('bad_url', [None, '', '   '])
def test_boot_refuses_empty_database_url(no_cgm_env, bad_url):
    with pytest.raises(InsecureConfigError) as exc:
        create_app(_prod_config('a-perfectly-long-random-secret', bad_url))
    assert 'DATABASE_URL' in str(exc.value)


def test_boot_accepts_strong_config(no_cgm_env):
    app = create_app(_prod_config('a-perfectly-long-random-secret'))
    assert app.config['SECRET_KEY'] == 'a-perfectly-long-random-secret'


def test_boot_guard_skipped_in_development(monkeypatch):
    monkeypatch.setenv('CGM_ENV', 'development')
    app = create_app(_prod_config('dev'))
    assert app.config['SECRET_KEY'] == 'dev'


def test_boot_guard_skipped_when_testing(no_cgm_env):
    class T(TestConfig):
        SECRET_KEY = 'dev'
    assert create_app(T).config['TESTING'] is True


def test_base_config_has_no_placeholder_default():
    from config import Config
    assert Config.SECRET_KEY != 'change-me'


# ---------------------------------------------------------------------------
# ProxyFix
# ---------------------------------------------------------------------------

def test_proxyfix_trusts_one_proxy(app):
    from werkzeug.middleware.proxy_fix import ProxyFix
    assert isinstance(app.wsgi_app, ProxyFix)
    assert (app.wsgi_app.x_for, app.wsgi_app.x_proto, app.wsgi_app.x_host) == (1, 1, 1)


# ---------------------------------------------------------------------------
# Constant-time shared secrets
# ---------------------------------------------------------------------------

BUNDLE = {'resourceType': 'Bundle', 'type': 'collection', 'entry': []}


def test_push_secret_uses_compare_digest(client):
    with patch('app.api.inbound.hmac.compare_digest', wraps=hmac.compare_digest) as cd:
        resp = client.post('/api/v1/inbound/push', json=BUNDLE,
                           headers={'X-Push-Secret': 'wrong-secret'})
    assert resp.status_code == 401
    assert cd.called
    a, b = cd.call_args[0]
    assert isinstance(a, bytes) and isinstance(b, bytes)


@pytest.mark.parametrize('header', [None, '', 'test-push-secreT', 'test-push-secret ', 'x'])
def test_push_secret_rejects_wrong_or_missing(client, header):
    headers = {} if header is None else {'X-Push-Secret': header}
    resp = client.post('/api/v1/inbound/push', json=BUNDLE, headers=headers)
    assert resp.status_code == 401


def test_push_secret_correct_is_accepted(client):
    resp = client.post('/api/v1/inbound/push', json=BUNDLE,
                       headers={'X-Push-Secret': 'test-push-secret'})
    assert resp.status_code != 401


def test_push_fails_closed_when_unconfigured(app, client):
    app.config['PUSH_SECRET'] = ''
    resp = client.post('/api/v1/inbound/push', json=BUNDLE, headers={'X-Push-Secret': ''})
    assert resp.status_code == 503


def test_push_secret_non_ascii_header_rejected(client):
    from app.api.inbound import _secret_matches
    assert _secret_matches('tést-push-secret', 'test-push-secret') is False
    assert _secret_matches('', '') is False


RECEIPT = {'receipt_guid': 'r-1', 'service_request_guid': 'sr-1'}


def test_service_key_uses_compare_digest(client):
    with patch('app.api.receipts.hmac.compare_digest', wraps=hmac.compare_digest) as cd:
        resp = client.post('/api/v1/receipts/ingest', json=RECEIPT,
                           headers={'X-Service-Key': 'wrong-key'})
    assert resp.status_code == 401
    # Compared against BOTH accepted keys — no short-circuit on the first.
    assert cd.call_count == 2


@pytest.mark.parametrize('key', ['test-gateway-key', 'test-push-secret'])
def test_service_key_accepts_either_configured_key(client, key):
    resp = client.post('/api/v1/receipts/ingest', json=RECEIPT,
                       headers={'X-Service-Key': key})
    assert resp.status_code == 202


@pytest.mark.parametrize('header', [None, '', 'test-gateway-ke', 'TEST-GATEWAY-KEY'])
def test_service_key_rejects_wrong_or_missing(client, header):
    headers = {} if header is None else {'X-Service-Key': header}
    resp = client.post('/api/v1/receipts/ingest', json=RECEIPT, headers=headers)
    assert resp.status_code == 401


def test_service_key_fails_closed_when_unconfigured(app, client):
    app.config['GATEWAY_SERVICE_KEY'] = ''
    app.config['PUSH_SECRET'] = ''
    resp = client.post('/api/v1/receipts/ingest', json=RECEIPT,
                       headers={'X-Service-Key': ''})
    assert resp.status_code == 503


# ---------------------------------------------------------------------------
# CSRF on CGM's portal forms
# ---------------------------------------------------------------------------

class CsrfConfig(TestConfig):
    KEYAUTH_CSRF_ENABLED = True


@pytest.fixture
def csrf_app():
    app = create_app(CsrfConfig)
    with app.app_context():
        _db.create_all()
        yield app
        _db.session.remove()
        _db.drop_all()


@pytest.fixture
def logged_in(csrf_app):
    User = csrf_app.extensions['keyauth']['User']
    user = User(guid=str(uuid.uuid4()), username='csrf-tester', role='admin', is_active=True)
    _db.session.add(user)
    _db.session.commit()
    client = csrf_app.test_client()
    token = 'csrf-token-for-tests-0123456789'
    with client.session_transaction() as sess:
        sess['keyauth_user'] = {'guid': user.guid, 'username': user.username, 'role': 'admin'}
        sess[keyauth_security._CSRF_SESSION_KEY] = token
    return client, token


FORM_POSTS = ['/sync', '/tasks/no-such-task/accept', '/tasks/no-such-task/complete']


@pytest.mark.parametrize('url', FORM_POSTS)
def test_portal_form_without_token_is_rejected(logged_in, url):
    client, _ = logged_in
    resp = client.post(url, data={})
    assert resp.status_code == 400


@pytest.mark.parametrize('url', FORM_POSTS)
def test_portal_form_with_wrong_token_is_rejected(logged_in, url):
    client, _ = logged_in
    resp = client.post(url, data={keyauth_security.CSRF_FIELD: 'wrong-token'})
    assert resp.status_code == 400


@pytest.mark.parametrize('url', FORM_POSTS)
def test_portal_form_with_valid_token_passes_csrf(logged_in, url):
    client, token = logged_in
    with patch('app.services.subscription.RequestSubscriptionService.sync',
               return_value=(0, 0, 0)):
        resp = client.post(url, data={keyauth_security.CSRF_FIELD: token})
    assert resp.status_code == 302


def test_portal_form_accepts_header_token(logged_in):
    client, token = logged_in
    with patch('app.services.subscription.RequestSubscriptionService.sync',
               return_value=(0, 0, 0)):
        resp = client.post('/sync', headers={keyauth_security.CSRF_HEADER: token})
    assert resp.status_code == 302


def test_csrf_does_not_apply_to_api_blueprint(csrf_app):
    # Machine-to-machine endpoints have no browser session and use secrets.
    client = csrf_app.test_client()
    resp = client.post('/api/v1/receipts/ingest', json=RECEIPT,
                       headers={'X-Service-Key': 'test-gateway-key'})
    assert resp.status_code == 202


@pytest.mark.parametrize('template,count', [('dashboard.html', 1), ('task_detail.html', 2)])
def test_portal_templates_carry_csrf_field(template, count):
    src = (PORTAL_DIR / 'templates' / template).read_text()
    assert src.count('name="{{ keyauth_csrf_field }}"') == count
    assert src.count("keyauth_csrf_token()") == count


def test_destructive_forms_ask_for_confirmation():
    assert 'confirm(' in (PORTAL_DIR / 'templates' / 'dashboard.html').read_text()
    detail = (PORTAL_DIR / 'templates' / 'task_detail.html').read_text()
    assert "onsubmit=\"return confirm('Complete monitoring?" in detail


# ---------------------------------------------------------------------------
# Deployment artefacts: .dockerignore, compose bindings
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('path', [PORTAL_DIR / '.dockerignore', REPO_DIR / '.dockerignore'])
def test_dockerignore_excludes_secrets_and_backups(path):
    lines = {l.strip() for l in path.read_text().splitlines()}
    for pattern in ('.env', '.env.*', '*.bak*', '*.pre*', 'tickets_*'):
        assert pattern in lines, f'{pattern} missing from {path}'
    assert any(l.endswith('tests/') for l in lines)


def test_portal_dockerignore_excludes_local_keyauth_copy():
    lines = {l.strip() for l in (PORTAL_DIR / '.dockerignore').read_text().splitlines()}
    assert 'pdhc_keyauth' in lines


def _compose():
    return (PORTAL_DIR / 'docker-compose.yml').read_text()


def test_compose_binds_loopback_only():
    src = _compose()
    assert '"127.0.0.1:9080:9080"' in src
    assert '"127.0.0.1:9081:5432"' in src
    assert '"9080:9080"' not in src.replace('127.0.0.1:9080:9080', '')
    assert '"9081:5432"' not in src.replace('127.0.0.1:9081:5432', '')


def test_compose_has_no_bind_mount_and_restarts():
    src = _compose()
    assert not any(l.strip().startswith('- .:') for l in src.splitlines())
    assert ':/app' not in src
    assert src.count('restart: unless-stopped') == 2


def test_compose_password_fails_closed():
    src = _compose()
    assert '${POSTGRES_PASSWORD:?POSTGRES_PASSWORD must be set}' in src
    assert 'POSTGRES_PASSWORD:-' not in src


def test_requirements_pin_keyauth_commit():
    req = (PORTAL_DIR / 'requirements.txt').read_text()
    assert 'pdhc_keyauth @ https://github.com/profingvar/pdhc_keyauth/archive/723b396.tar.gz' in req


def test_env_example_has_no_values_and_no_legacy_sso_key():
    lines = [l for l in (PORTAL_DIR / '.env.example').read_text().splitlines()
             if l.strip() and not l.lstrip().startswith('#')]
    keys = {l.split('=', 1)[0].strip() for l in lines}
    assert 'KEYAUTH_INTERNAL_SERVICE_KEY' in keys
    assert 'SSO_API_KEY' not in keys
    for l in lines:
        k, _, v = l.partition('=')
        if k.strip() in ('SECRET_KEY', 'POSTGRES_PASSWORD', 'PUSH_SECRET', 'GATEWAY_SERVICE_KEY',
                         'KEYAUTH_INTERNAL_SERVICE_KEY', 'BOOTSTRAP_API_KEY', 'PROVIDER_TOKEN',
                         'DATABASE_URL'):
            assert v.strip() == '', f'{k} must be empty in .env.example'
