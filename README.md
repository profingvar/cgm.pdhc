# cgm.pdhc

Continuous-glucose-monitor (CGM) provider service for the **PDHC** platform.

This is one of the service repositories that together form
[Planned Data in Healthcare](https://pdhc.se). It provides the
provider-side portal for CGM devices (Abbott FreeStyle and similar):
receiving CarePlan requests, performing continuous batched glucose
observations, and submitting them back through the PDHC gateway.

## What this service does

- Receives `ServiceRequest` payloads pushed from `request.pdhc`
- Acknowledges, runs monitoring, and streams batched observations via
  `POST /provider-tasks/<token>/observe` / `/observe/complete`
- Submits the resulting `Observation` bundles to `gateway.pdhc` with
  HMAC-signed grant tokens
- Tracks delivery receipts and observation logs for audit

Architecture follows the same pattern as `provider.pdhc`, extended for
the continuous-monitoring use case.

## Layout

- `cgm_portal/` — Flask application, models, services, API endpoints, migrations
- `docs/cgm_technical_guide.md` — technical integration guide
- `server_configs/` — example nginx server blocks for the production host
- `start.sh` — production entry point on the Mac mini (containerised, #162): runs `docker-compose up -d` for the `db` and `app` containers, both bound to `127.0.0.1` with `restart: unless-stopped`, then waits for `/api/v1/health`
- `.env.example` — required environment variables

## Running locally

```bash
cd cgm_portal
cp .env.example .env       # then fill in the values
docker compose up -d db    # postgres on 127.0.0.1:9081
export CGM_ENV=development # dev only: skips the SECRET_KEY / DATABASE_URL boot guards
flask db upgrade
python -m gunicorn --bind 127.0.0.1:9080 'app:create_app()'
```

Outside `CGM_ENV=development` and tests the app refuses to boot if
`SECRET_KEY` is empty, a placeholder (`change-me`, `dev`, ...) or shorter
than 16 characters, or if `DATABASE_URL` is empty. `pdhc_keyauth` is pinned in
`cgm_portal/requirements.txt` to commit `723b396`; the repository is private,
so the machine that installs it must be able to fetch that archive URL.

See `docs/cgm_technical_guide.md` for the full integration model
and `cgm_portal/.env.example` for required environment.

## License

MIT — see [LICENSE](LICENSE).
