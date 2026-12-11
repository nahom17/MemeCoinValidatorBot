# Deployment

Keep paper trading enabled while validating a deployment. The GitHub Actions workflow deploys after tests pass on a push to `master`; opening a pull request runs tests without deploying.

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

## Railway deployment from GitHub Actions

The workflow in `.github/workflows/python-app.yml` installs Node.js 22 and the official `@railway/cli` package, pinned to version `5.80.5`. The unscoped npm package `railway` is not the official CLI. The workflow checks `railway --version` before deployment.

### Configure the deployment secret

1. Open the existing bot project in the [Railway dashboard](https://railway.com/dashboard).
2. In that project's **Settings > Tokens**, create a project token for the environment you intend to deploy to. Use a descriptive name such as `github-actions-memecoin-bot`.
3. Open the repository's [Actions secrets settings](https://github.com/nahom17/MemeCoinValidatorBot/settings/secrets/actions).
4. Choose **New repository secret**. Set the name to `RAILWAY_TOKEN` and paste the Railway project token into the secret value field. Save it there, not in chat, Git, `.env.example`, or a workflow file.
5. Confirm `RAILWAY_TOKEN` appears in the repository secrets list. GitHub hides the saved value.

Use a **project token**, scoped to the intended project environment. Railway account/workspace API tokens use `RAILWAY_API_TOKEN` and are not interchangeable with `RAILWAY_TOKEN`. See Railway's [CLI authentication](https://docs.railway.com/cli) and [project-token documentation](https://docs.railway.com/integrations/api#project-token).

A repository Actions secret is separate from Railway service variables. The CLI needs `RAILWAY_TOKEN` in the GitHub runner; the deployed app does not need this deployment token. Keep the app's RPC and ingress credentials in Railway service variables.

### Deployment behavior

After the workflow repair is merged into `master`, both Python test jobs must pass before the deploy job starts. Deployment targets the verified existing service `web` in project `exquisite-tenderness`, environment `production`, by its stable service ID:

```bash
railway up --service f3114a8b-37ac-4d16-8838-7efd2bf22a5e --ci
```

The project token selects the project and environment, so interactive `railway login` or `railway link` is unnecessary. The verified project ID is `5487275e-6a18-40d5-a097-b4e16bf2b623` and the production environment ID is `addaa4c0-8d1d-4e22-ac44-cf004577e6af`. Create the token for this environment. The previous service name `memecoin-bot` did not match the existing service; using its ID avoids name mismatches.

The deploy job fails with an explicit error if `RAILWAY_TOKEN` is empty. Deploy jobs are serialized, and an in-progress deployment is not canceled by a newer push. GitHub can replace pending runs and does not guarantee deployment order; this is not a first-in-first-out queue. Each deploy job has a 20-minute timeout.

`--ci` streams build logs and exits when the build completes. Check the Railway deployment status and worker logs afterward; a successful build alone does not establish application readiness. See [Railway's deployment guide](https://docs.railway.com/cli/deploying).

Keep `TRADING_MODE=paper` and `ENABLE_LIVE_TRADING=false` in the Railway service while checking startup. Runner test variables do not set Railway service variables. For a combined service, use the Dockerfile entrypoint or `python deploy.py` as the start command, and attach persistent storage for the state database and webhook queue.

### Troubleshooting

- **`railway: command not found`:** confirm the workflow installs `@railway/cli`, not `railway`, and that its version check succeeds.
- **Missing `RAILWAY_TOKEN`:** create the repository Actions secret with exactly that name. The deploy job has no GitHub environment binding, so an environment-only GitHub secret is not available to it.
- **Authentication rejected:** replace the Actions secret with a valid Railway project token for the intended project environment. A secret's presence alone does not validate the credential.
- **Service not found:** confirm the token targets the verified production environment and service ID above.
- **Trial expired:** Railway showed an expired trial and an offline service on December 11, 2026. An active Railway plan is required to resume deployment; fixing the workflow and saving the token does not remove this billing restriction. No plan purchase is included in this repair.
- **Build passes but startup fails:** inspect Railway runtime logs, required service variables, start command, and persistent volume paths.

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
