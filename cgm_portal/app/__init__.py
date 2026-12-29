import os
from datetime import timezone
from zoneinfo import ZoneInfo

from flask import Flask
from werkzeug.middleware.proxy_fix import ProxyFix
from .extensions import db, migrate
from config import Config

# Models store timestamps as UTC (explicit tzinfo or naive-UTC — see
# careplan_cache.py / api_key.py). Templates want local wall-clock time for
# display. Default format matches the majority of |local(...) callsites.
_LOCAL_TZ = ZoneInfo('Europe/Stockholm')


def _format_local(value, fmt='%Y-%m-%d %H:%M:%S'):
    """Jinja filter: UTC datetime -> Europe/Stockholm formatted string."""
    if value is None:
        return ''
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(_LOCAL_TZ).strftime(fmt)


# INV-04 boot guards (DEBT-59). Values that must never reach production.
_PLACEHOLDER_SECRET_KEYS = frozenset({
    'change-me', 'changeme', 'change_me', 'dev', 'secret', 'secret-key',
    'your-secret-key', 'please-change-me',
})
MIN_SECRET_KEY_LENGTH = 16


class InsecureConfigError(RuntimeError):
    """Raised at boot when required secrets are missing or placeholders."""


def _check_boot_config(app):
    """Refuse to start with an empty/placeholder SECRET_KEY or no DATABASE_URL.

    Skipped when TESTING is set or CGM_ENV=development. The error never
    includes the offending value.
    """
    if app.config.get('TESTING'):
        return
    if (os.environ.get('CGM_ENV') or '').strip().lower() == 'development':
        return
    problems = []
    secret = app.config.get('SECRET_KEY')
    secret = secret.strip() if isinstance(secret, str) else ''
    if not secret:
        problems.append('SECRET_KEY is empty')
    elif secret.lower() in _PLACEHOLDER_SECRET_KEYS:
        problems.append('SECRET_KEY is a placeholder value')
    elif len(secret) < MIN_SECRET_KEY_LENGTH:
        problems.append(f'SECRET_KEY is shorter than {MIN_SECRET_KEY_LENGTH} characters')
    db_url = app.config.get('SQLALCHEMY_DATABASE_URI')
    if not (isinstance(db_url, str) and db_url.strip()):
        problems.append('DATABASE_URL is empty')
    if problems:
        raise InsecureConfigError(
            'cgm.pdhc refuses to start: ' + '; '.join(problems)
            + '. Set them in .env (or CGM_ENV=development for local work).'
        )


def create_app(config_class=Config):
    app = Flask(
        __name__,
        static_folder='../static',
        template_folder='../templates',
    )
    app.config.from_object(config_class)
    _check_boot_config(app)

    # Exactly one trusted reverse proxy (host nginx) sits in front of the
    # container; take client IP, scheme and host from its X-Forwarded-* headers.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    db.init_app(app)
    migrate.init_app(app, db)

    # Jinja filter used across templates (dashboard, tasks, receipts, audit, ...).
    app.add_template_filter(_format_local, 'local')

    from .api import api_bp
    app.register_blueprint(api_bp, url_prefix='/api/v1')

    from .web import web_bp
    app.register_blueprint(web_bp)

    from .errors import register_error_handlers
    register_error_handlers(app)

    from .cli import sync_cli
    app.cli.add_command(sync_cli)

    # Key-based user authentication
    app.config.setdefault('KEYAUTH_PORTAL_NAME', 'CGM Portal')
    app.config.setdefault('KEYAUTH_DASHBOARD_ENDPOINT', 'web.dashboard')
    app.config.setdefault('KEYAUTH_BOOTSTRAP_USER', 'admin')
    if app.config.get('BOOTSTRAP_API_KEY'):
        app.config.setdefault('KEYAUTH_BOOTSTRAP_KEY', app.config['BOOTSTRAP_API_KEY'])

    from pdhc_keyauth import init_keyauth
    init_keyauth(app, db)

    @app.route('/api/v1/health')
    def health():
        from flask import jsonify
        from sqlalchemy import text
        db_ok = False
        try:
            db.session.execute(text('SELECT 1'))
            db_ok = True
        except Exception:
            pass
        status = 'ok' if db_ok else 'degraded'
        code = 200 if db_ok else 503
        resp = jsonify({
            'status': status,
            'database': 'connected' if db_ok else 'unavailable',
            'service': 'cgm.pdhc',
        })
        # Allow www.pdhc.se/services.html to read the JSON body cross-origin
        # so it can drive real status/DB dots (ticket #70 / CLAUDE.md §10).
        # Specific origin + Vary: Origin (not "*") stays spec-compliant if we
        # ever enable Allow-Credentials.
        resp.headers['Access-Control-Allow-Origin'] = 'https://www.pdhc.se'
        resp.headers['Access-Control-Allow-Methods'] = 'GET'
        resp.headers['Vary'] = 'Origin'
        resp.headers['Cache-Control'] = 'no-store'
        return resp, code

    with app.app_context():
        _bootstrap_admin(app)

    # Start background sync if enabled (not in testing)
    if app.config.get('SYNC_ENABLED') and not app.config.get('TESTING'):
        _start_background_sync(app)

    return app


def _start_background_sync(app):
    from .services.subscription import RequestSubscriptionService
    from .services.sync_scheduler import SyncScheduler

    svc = RequestSubscriptionService(app=app)
    scheduler = SyncScheduler(app=app, subscription_service=svc)
    scheduler.start()
    app.extensions['sync_scheduler'] = scheduler


def _bootstrap_admin(app):
    """Create bootstrap provider + API key on first run if table exists."""
    from sqlalchemy import inspect
    inspector = inspect(db.engine)
    if not inspector.has_table('providers'):
        return

    from .models import Provider, ApiKey
    bootstrap_key = app.config.get('BOOTSTRAP_API_KEY')
    if not bootstrap_key:
        return

    existing = Provider.query.filter_by(name=app.config['BOOTSTRAP_PROVIDER_NAME']).first()
    if existing:
        return

    import uuid
    provider = Provider(
        guid=app.config.get('PROVIDER_GUID') or str(uuid.uuid4()),
        name=app.config['BOOTSTRAP_PROVIDER_NAME'],
        is_active=True,
    )
    db.session.add(provider)
    db.session.flush()

    api_key = ApiKey.create(
        provider_guid=provider.guid,
        raw_key=bootstrap_key,
        scopes='read,write',
        label='bootstrap',
    )
    db.session.add(api_key)
    db.session.commit()
