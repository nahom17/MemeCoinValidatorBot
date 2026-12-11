# Trading-flow fixes and operating limits

The repaired source defaults to paper trading. It fixes the original wiring, unit, persistence, alert, and web-entrypoint errors without placing a real trade or enabling a funded wallet.

## Corrections

| Original problem | Corrected behavior |
|---|---|
| SOL converted to lamports but labelled as SOL | SOL-denominated amounts stay in SOL; token/percentage amounts use their own explicit denomination. |
| Seller calls nonexistent adapter arguments | Buying and selling use one adapter contract, including `"100%"` token-denominated sells. |
| Scanner buys without registering positions | Creation events reach the scheduler through a bounded queue; the scanner cannot purchase directly. |
| No subscription and wrong event schema | Subscribe to token creation on each connection; normalize flat creation events and legacy nested events. |
| Successful buy lost when price lookup fails | Reserve a position before execution and use execution data to record holdings independently of a post-buy market lookup. |
| Positions vanish on restart | SQLite state is reloaded; submitted signatures are reconciled and live holdings checked. |
| Submission signature printed as completed trade | Separate submission, confirmation, failure, and unresolved execution states. |
| Slow cache and blocking socket processing | Short bounded cache, configurable one-second monitor cadence, bounded HTTP calls, and separate event/position workers. |
| Missing metadata treated as disabled authorities | Read initialized mint state from RPC; missing or unsupported chain evidence is rejected. |
| Trailing and timed exits unused | Apply configured profit, loss, peak/trailing, and maximum-hold rules in the live monitor. |
| Incorrect deployment imports and sequential startup | Separate supervised bot and web processes; no trading engine starts in Gunicorn imports. |
| Missing dashboard endpoints | Serve the existing dashboard and durable `/logs/trades` plus `/logs/mev` JSON routes. |
| Webhook only logs or trusts unauthenticated requests | Validate authentication and shape, normalize a whitelist, then durably enqueue; never execute trades inside web workers. |
| Telegram coroutine never awaited | Use bounded synchronous Telegram HTTP delivery with status/API validation. |
| Config flags imply protections that are not implemented | Central validated settings control the implemented strategy and limits; unsupported MEV claims are removed. |

## Paper fills are estimates

Paper mode never constructs or sends a real trade. It uses a fresh price estimate and configured costs/slippage to model a fill. It cannot reproduce pool depth, actual priority competition, failed fills, sandwiching, transfer hooks, or liquidity withdrawal.

The initial PumpPortal virtual-reserve ratio is accepted only as a paper estimate. Virtual reserves are not verified withdrawable SOL liquidity. Subsequent monitoring requires a fresh provider snapshot; unavailable prices retain holdings and expose an error rather than pretending to execute an exit.

The short cache bounds the bot's local reuse of a response. It does not guarantee the provider updates underlying market data every second. End-to-end latency also includes RPC, request budgets, queueing, simulation, and confirmation.

## Live execution fails closed

Live execution needs both opt-in flags, a valid dedicated signing wallet, and an explicitly reviewed program allowlist. The transaction validator checks the expected signer/mint/programs and simulated economic effects before broadcast. Unsupported lookup-table or token-program features are rejected when they cannot be validated locally.

Live intents require a fresh reference price and minimum economic consideration. Bounds are checked against supported encoded transfer amounts, simulation, and execution metadata. A full-wallet sale must match the recorded position quantity before signing; pre-existing or deposited same-mint holdings cause rejection. Unmonitored writable token accounts over which the signer has owner, delegate, or close-authority control are rejected.

Local checks and simulation reduce risk; they do not prove a DEX is honest or prevent state changes between simulation and execution. Live trading was not funded or end-to-end tested in this repair. Confirm your exact route and current provider behavior before enabling it.

The present live validator also rejects writable non-token program state and account-creation/closure operations. That excludes many ordinary PumpPortal pool and new-associated-account routes. **This release is a corrected paper-trading and execution-state foundation, not a production-ready live Pump.fun trader.** A protocol-specific validator and current SDK integration are still required for those routes; enabling an allowlist does not bypass these restrictions.

The current eligibility path requires standard SPL mint evidence and an indexed SOL-quoted pair for live decisions. It deliberately skips unsupported Token-2022 extensions and brand-new tokens without a verifiable live route. Supporting every fresh Pump.fun bonding curve requires additional platform-specific account decoding and executable quotes; generic metadata flags are not a substitute.

The bot implements eligibility checks, not prediction of future dumps. There is no guarantee of profitability or of selling before liquidity disappears. The old placeholder MEV detector is not advertised as active protection.

## Durable state and unresolved transactions

State is keyed by trading mode and mint. Atomic reservations prevent duplicate purchases and enforce configured open-position and exposure limits. Confirmed trades supply actual quantity/cost data. Daily-loss controls use realized closed-position net P/L in a UTC day.

The initial buy, reconciliation, and sale share per-mint lifecycle ownership. Receipts are conditional and idempotent: a late buy cannot overwrite a pending sale or resurrect an already closed position. Replayed receipts preserve existing price peaks and accounting. A sale larger or smaller than the recorded quantity is marked unresolved instead of reporting misleading profit.

A locally derived signature is recorded before a live broadcast. A timeout or unknown outcome is not a safe reason to buy again. Pending signatures are reconciled on later monitor passes and restart; new exposure is blocked while uncertain execution remains.

An unknown result, partial full-balance sale, or wallet-balance mismatch remains unresolved for operator review. Do not erase its row to force another purchase. A transaction that never appeared in chain history can require manual investigation; the bot does not infer success or failure from elapsed wall-clock time alone.

An expired blockhash and missing signature-history entry do not prove that execution never happened. The adapter also checks transaction metadata, and an uncertain outcome stays pending rather than being classified as a safely retryable failure.

A crash before any signature is stored marks the reserved buy failed on recovery. A completed/failed mint is not automatically re-entered. This is an intentional duplicate-protection policy, not a high-frequency re-entry strategy.

Use a dedicated wallet and do not alter its holdings manually during execution. Changing wallets or transferring tokens externally invalidates the stored execution assumptions. Legacy historical dashboard databases are not enough to recover real funded positions; reconcile them manually before adopting this version.

## Deployment checks

Persist both the positions database and webhook queue on a writable volume. Keep the worker count to one per state database and wallet. The runtime rejects overlapping workers via a process lock where supported. Run web processes separately and keep debug mode off.

A successful web health response proves only that the web process can respond. Check worker supervision/logs and heartbeat state as well. Webhook `202` means the event is durably queued; it does not mean a purchase passed eligibility or executed.

`/health/worker` separately checks fresh worker heartbeat/component liveness. It reports feed and execution readiness as unknown, rather than inferring them from living threads. A stale, failed, malformed, or missing heartbeat returns HTTP 503.

Run `python -m pytest tests/ -v` before packaging or deployment. Those tests use unfunded generated keys, mocked RPC/service responses, isolated databases, and blocked real network connections.

## Verified repair package

The final sandbox run on Python 3.12.3 passed **348 tests with warnings treated as errors**. Fatal-error lint, compilation, dependency checks, and patch whitespace checks also passed. A patched copy of the original commit is checked separately during packaging. CI is configured for Python 3.11 and 3.12; Python 3.11 was not executed locally in this repair.

No service was deployed and no real trade was placed during development. Publishing a review branch does not enable live trading or merge these changes into the deployment branch. The downloadable archive excludes real `.env` files, historical databases/logs, and the unrelated vendored Windows CLI directory. Runtime state must be retained separately if you already have holdings.

## Apply the changes

The patch is based on commit `90a1a5e6c16ed6421f5fb9dad24318f5407cc6bc`. From your matching checkout, save the downloaded patch outside the repository and run:

```bash
git apply --check /path/to/MemeCoinValidatorBot-fixes.patch
git apply /path/to/MemeCoinValidatorBot-fixes.patch
python -m pip install -r requirements.txt -r requirements-dev.txt
python -m pytest tests/ -v -W error
```

If `git apply --check` fails, your working copy differs from the reviewed baseline; do not force the patch over local changes. Alternatively, extract the fixed ZIP into a new folder, keep existing wallet/state files separate, and follow its README in paper mode.

Copy `.env.example` to `.env` only in that new folder and keep `TRADING_MODE=paper` and `ENABLE_LIVE_TRADING=false`. Run `python deploy.py` to start the supervised paper worker and dashboard, or `python run.py` for the worker alone. These startup commands were not used to operate an external service during the repair.
