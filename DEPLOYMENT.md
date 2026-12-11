# Deployment

Keep paper trading enabled while validating a deployment. This repair does not deploy a service or enable real trading.

## Local supervised processes

```bash
python deploy.py
```

This starts the worker and the web server as separate supervised processes. `PORT` controls the web port. Production debug mode is disabled. A failing child must stop the combined process rather than leave a healthy-looking web server hiding a dead worker.

To run separately:

```bash
python run.py
python -m gunicorn wsgi:app --bind 0.0.0.0:8080 --workers 2 --timeout 120
```

The Gunicorn app is web-only. Do not import/start a trading worker in the web app or repeat it for each Gunicorn process.

## Procfile platforms

The Procfile defines a web process and a worker process. Explicitly enable one worker service; enabling only the web process starts no trading engine.

On Railway or similar platforms, use `python deploy.py` for one combined service, or configure two services with the commands above. Give the worker and web ingress access to the same durable state volume if using the SQLite webhook queue. Two isolated service filesystems cannot share that queue automatically.

If your platform cannot share a writable volume between services, use the combined process model on one volume or replace SQLite ingress with an external durable queue. Do not assume that container-local databases are persistent.

## Docker

```bash
docker build -t memecoin-detector .
docker run --rm --env-file .env -p 8080:8080 \
  -v "$PWD/bot-state:/app/state" \
  -e STATE_DB_PATH=/app/state/positions.sqlite3 \
  -e WEBHOOK_QUEUE_PATH=/app/state/webhook_events.sqlite3 \
  memecoin-detector
```

The image uses the supervised combined entrypoint. `.env`, historical databases, and local runtime files are excluded from the build context. Supply secrets as environment variables or a secrets manager.

## Settings

Start with the `.env.example` template. Paper mode needs no wallet key. An RPC URL and accessible public price/feed services are needed to observe real market data.

Use a strong `WEBHOOK_SECRET` only when enabling ingress. Keep RPC credentials, Telegram tokens, and private keys out of logs, images, Git, and downloadable archives.

For a later separately reviewed live setup, both `TRADING_MODE=live` and `ENABLE_LIVE_TRADING=true` are required. A valid key and reviewed program allowlist are also required, and unsupported transaction routes still fail closed.

## Readiness and recovery

The dashboard `/health` is a web-liveness endpoint. Do not use it alone to infer the worker is connected or trading. Watch the worker process, logs/heartbeat, queue backlog, and unresolved positions.

Retain state through restart. The worker reloads positions, reconciles submitted signatures, and checks live wallet holdings. Do not delete state during unresolved submissions or to bypass a duplicate-purchase guard.

Legacy `db/trades.db` records are dashboard snapshots, not a reconstruction of wallet balances or pending transactions. They are not automatically migrated into funded positions.
