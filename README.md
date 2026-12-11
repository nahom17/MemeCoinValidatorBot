# PumpFun memecoin detector and paper-trading bot

This bot receives PumpPortal creation events, evaluates trading eligibility, records positions in SQLite, and monitors exits. **Paper trading is the default.** Paper fills do not request, sign, or broadcast real transactions.

Live trading is an explicit opt-in and rejects unsupported or unverifiable transactions. No strategy can guarantee detecting a dump before it happens. Read [FIXES.md](FIXES.md) before considering live operation.

## Install and test

Use Python 3.11 or 3.12 and an isolated virtual environment:

```bash
python -m venv .venv
# Linux/macOS
source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt -r requirements-dev.txt
cp .env.example .env
python -m pytest tests/ -v
```

Run `tests/`, not bare pytest over the repository root. Some legacy root `test_trade*.py` files are manual trading utilities, not unit tests. The unit suite blocks real network calls and uses temporary databases.

## Run in paper mode

The environment template contains:

```env
TRADING_MODE=paper
ENABLE_LIVE_TRADING=false
```

On Linux, macOS, or WSL, run the combined supervised worker and web server:

```bash
python deploy.py
```

Or run only the worker:

```bash
python run.py
```

On native Windows, `deploy.py` is not a supported startup command because Gunicorn requires POSIX. Activate the same virtual environment in two terminals opened in the repository folder. Run the worker in the first:

```powershell
$env:TRADING_MODE = "paper"
$env:ENABLE_LIVE_TRADING = "false"
python run.py
```

Run the local dashboard in the second:

```powershell
$env:TRADING_MODE = "paper"
$env:ENABLE_LIVE_TRADING = "false"
python -m flask --app wsgi:app run --host 127.0.0.1 --port 8080 --no-reload --no-debugger
```

The Flask development server is for local testing only. Press Ctrl+C in each terminal to stop it and the worker. Offline tests can run before startup or in a third activated terminal with `python -m pytest tests/ -q -W error`; they do not use the running worker's database.

The dashboard is available at `http://localhost:8080` when the web server is running. Set `PORT` to change its port. `/health` reports web-process health; it must not be interpreted as proof of a connected feed or a confirmed trade.

`/health/worker` checks whether the supervised worker has a fresh healthy heartbeat. It does not claim feed connectivity or execution readiness. Missing or stale worker state returns HTTP 503.

Paper trading still reads public market data and RPC state. It needs no wallet private key. Brand-new creation events can provide a paper-only virtual-reserve price estimate. Those estimates are not real liquidity, executable quotes, or proof a token is safe. A missing fresh exit price retains the position rather than fabricating a sale.

## Architecture

| Component | Responsibility |
|---|---|
| `bot/scanner.py` | One reconnecting subscription and bounded event processing; no direct purchases. |
| `bot/scheduler.py` | Eligibility, durable buy reservations, confirmation reconciliation, and exits. |
| `bot/storage.py` | SQLite positions, duplicate/exposure limits, and leased webhook events. |
| `bot/trader.py` | One amount/denomination contract, paper fills, and gated live execution. |
| `bot/risk.py` | Chain mint evidence and configured eligibility checks; unavailable evidence fails closed. |
| `bot/price_tracker.py` | SOL-denominated market snapshots with bounded requests and short caching. |
| `bot/runtime.py` | Single-worker supervision and shutdown. |
| `dashboard/app.py` | Dashboard and read-only data endpoints; never starts a trading engine. |
| `webhook/helius_webhook.py` | Authenticated durable ingress; never trades inside a web process. |

## Configuration

`bot/config.py` loads this repository's `.env` and `config.json`. Environment variables override JSON values. Invalid settings fail validation.

Default buy size is `0.01` SOL. `slippage_pct` is expressed in percent; exit thresholds such as `stop_loss_pct` are fractions. The default stop loss is `0.3`, or 30%. The trailing stop is `0.2`, or 20% below the recorded peak. `take_profit_pct=1.0` means a 100% gain.

Set `STATE_DB_PATH` and `WEBHOOK_QUEUE_PATH` to a writable persistent volume for deployment. Positions are separated by mode and mint. Do not delete runtime state while positions or uncertain transactions exist. Legacy `db/trades.db` dashboard snapshots are not imported as real holdings.

Optional Telegram alerts require `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`. Without these values, notifications are disabled. No key or RPC credential is printed by the new trading flow.

## Webhook ingress

Set a strong `WEBHOOK_SECRET` and send it as:

```http
Authorization: Bearer your-secret
```

POST JSON to `/webhook/helius`. Missing configuration disables ingress. Unauthorized requests are rejected. Valid events are normalized and durably queued for the worker; a `202` response means queued, not bought. Caller metadata is not accepted as chain-verification evidence, and caller URIs are never fetched.

## Live-mode restrictions

Live mode requires **both** `TRADING_MODE=live` and `ENABLE_LIVE_TRADING=true`, a valid `PRIVATE_KEY`, and explicitly reviewed `ALLOWED_PROGRAM_IDS`. Do not copy arbitrary program IDs into that allowlist. A live gate is not a recommendation to trade.

The live path validates transaction intent and simulation, records the signature before broadcasting, waits for confirmation, and uses actual transaction metadata for quantities and costs. Uncertain submissions remain unresolved rather than triggering blind repeat purchases.

Eligibility currently supports verified standard SPL mints and indexed SOL-quoted pairs. Token-2022 extensions and routes the local validator cannot inspect are rejected. Newly launched tokens lacking a supported live price/liquidity path are skipped. This conservative scope is intentional; it is not a complete Pump.fun bonding-curve SDK.

The validator currently rejects mutable non-token pool state and account-creation/closure instructions. Many normal live PumpPortal routes consequently remain unsupported. Treat this release as a corrected paper-trading foundation; extend and test protocol-specific validation before funded use.

The first planned PumpSwap adapter route is defined in [PUMPSWAP_ROUTE.md](PUMPSWAP_ROUTE.md): one explicit SOL-quoted pool, ordinary SPL tokens, `buy_exact_quote_in_v2` and `sell_v2`, excluding cashback and Mayhem pools. `bot/pumpswap_route.py` provides a pure metadata-compatibility selector and fixed route constants only. It does not verify chain evidence or build, sign or send swaps, and it is not connected to live execution. Paper defaults and the existing live gates remain unchanged.

`bot/pumpswap_builder.py` now builds canonical unsigned v2 transactions and signs them with an explicitly supplied local key. It includes wallet ATA setup, SOL wrapping, optional WSOL unwrapping, integer input/compute-fee caps and tamper rejection by canonical rebuilding. See [PUMPSWAP_BUILDING.md](PUMPSWAP_BUILDING.md) for the API and offline tests. This separate module has no broadcast API and is not wired into `run.py`; on-chain evidence, quotes, simulation and durable recovery remain required before funded use.

Use a dedicated wallet. Do not manually transfer holdings or change the wallet while the worker is running. Restart checks can mark mismatched holdings as unresolved. A full-balance sell is intended to sell all holdings of that mint in the dedicated wallet.

## Deployment

See [DEPLOYMENT.md](DEPLOYMENT.md) for separate web/worker processes and persistent-volume requirements. Never start a bot in every Gunicorn worker. Keep production debug mode disabled.
