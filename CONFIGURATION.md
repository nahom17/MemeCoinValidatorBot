# Configuration

Copy `.env.example` to `.env`. The settings loader reads only this repository's `.env`; it does not search unrelated parent directories. Environment variables override `config.json`.

## Paper defaults

```env
TRADING_MODE=paper
ENABLE_LIVE_TRADING=false
RPC_URL=https://api.mainnet-beta.solana.com
STATE_DB_PATH=db/positions.sqlite3
WEBHOOK_QUEUE_PATH=db/webhook_events.sqlite3
PORT=8080
```

Paper mode needs no private key. It still needs network access when observing real chain/market data. Unit tests do not use that network.

## Trading and timing settings

| JSON field | Environment override | Default | Units |
|---|---|---|---|
| `buy_amount_sol` | `BUY_AMOUNT_SOL` | `0.01` | SOL per purchase |
| `max_trade_sol` | `MAX_TRADE_SOL` | `0.02` | SOL trade ceiling |
| `max_total_exposure_sol` | `MAX_TOTAL_EXPOSURE_SOL` | `0.1` | Open cost/reserved exposure in SOL |
| `max_open_positions` | `MAX_OPEN_POSITIONS` | `5` | Positions |
| `max_daily_loss_sol` | `MAX_DAILY_LOSS_SOL` | `0.05` | Realized UTC-day net loss in SOL |
| `slippage_pct` | `SLIPPAGE_PCT` | `1.0` | Percent, not a fraction |
| `priority_fee_sol` | `PRIORITY_FEE_SOL` | `0.00005` | SOL |
| `max_fee_sol` | `MAX_FEE_SOL` | `0.001` | Fee/bounded allowance in SOL |
| `take_profit_pct` | `TAKE_PROFIT_PCT` | `1.0` | Fraction; `1.0` is a 100% gain |
| `stop_loss_pct` | `STOP_LOSS_PCT` | `0.3` | Fraction; `0.3` is a 30% loss |
| `trailing_stop_pct` | `TRAILING_STOP_PCT` | `0.2` | Fraction below peak |
| `max_hold_seconds` | `MAX_HOLD_SECONDS` | `86400` | Seconds |
| `monitor_interval` | `MONITOR_INTERVAL` | `1.0` | Seconds; scheduling cadence, not guaranteed latency |
| `quote_max_age` | `QUOTE_MAX_AGE` | `1.0` | Maximum local observation age in seconds |
| `http_timeout` | `HTTP_TIMEOUT` | `5.0` | Seconds |
| `confirmation_timeout` | `CONFIRMATION_TIMEOUT` | `30.0` | Seconds before unresolved handling |
| `confirmation_poll_interval` | `CONFIRMATION_POLL_INTERVAL` | `0.5` | Seconds |
| `min_liquidity` | `MIN_LIQUIDITY` | `1.0` | Indexed quote-side SOL liquidity |
| `max_holder_pct` | `MAX_HOLDER_PCT` | `20.0` | Maximum non-excluded largest-account percent |
| `max_supply` | `MAX_SUPPLY` | `1000000000` | Human token units |
| `event_max_age` | `EVENT_MAX_AGE` | `30.0` | Event receipt age in seconds |

Non-finite/negative numeric values and invalid ranges are rejected. Position limits are integers. The old `max_slippage` JSON key is accepted as an alias if `slippage_pct` is absent; it is interpreted in percent.

## Optional integrations

`TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` enable synchronous validated alert delivery. Without both, alerts are disabled. Set `WEBHOOK_SECRET` to enable authenticated durable ingress. Send it in `Authorization: Bearer ...` and never commit the real value.

`PUMPPORTAL_WS_URL` overrides the default `wss://pumpportal.fun/api/data` feed. Keep API credentials in environment configuration rather than source. Only token-creation subscriptions are requested by this implementation; it does not automatically enable metered trade streams.

## Live gate

Do not enable a funded wallet merely to check that the program starts. Read [FIXES.md](FIXES.md) and test the exact supported transaction route first.

Live operation requires all of:

```env
TRADING_MODE=live
ENABLE_LIVE_TRADING=true
PRIVATE_KEY=your-base58-private-key
ALLOWED_PROGRAM_IDS=reviewed-program-id,another-reviewed-program-id
```

`PRIVATE_KEY` and allowlisted program IDs must parse correctly. The live adapter additionally validates intent and simulation; enabling the gate does not permit arbitrary returned transactions. Unsupported token-program extensions, lookup-table routes, or unavailable verification evidence fail closed.

Old documentation keys such as `SOLANA_PRIVATE_KEY`, `SOLANA_RPC_URL`, `TRADE_AMOUNT`, and `PUMPFUN_SECRET` are not the new settings contract. Use `PRIVATE_KEY`, `RPC_URL`, and `BUY_AMOUNT_SOL` instead. No automatic sniper/MEV protection is implied by obsolete flags.

## Paths and recovery

Set `STATE_DB_PATH` and `WEBHOOK_QUEUE_PATH` to a persistent writable volume in production. Relative paths resolve from the repository root, not the current working directory. Positions and unresolved signatures must survive restarts. Do not delete them to bypass a guard.

`LOG_PATH` controls the dashboard's log directory. No source-controlled historical database is treated as evidence of current wallet holdings. Changing wallets while open positions exist requires manual reconciliation.
