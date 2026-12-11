# PumpSwap v2 transaction building and local signing

`bot/pumpswap_builder.py` now builds canonical unsigned PumpSwap v2 transactions and signs them with an explicitly supplied local `Keypair`. It uses the first SOL/ordinary-SPL route defined in [PUMPSWAP_ROUTE.md](PUMPSWAP_ROUTE.md).

**Status: building and signing implemented and offline-testable; broadcasting and live-worker integration remain disabled.** The new module has no RPC or broadcast API. It reads no environment variables, private-key strings, settings or databases. Tests use generated, unfunded keys in memory; no signed transaction is saved or sent.

## Fixed transaction format

The builder uses the official IDL pinned to commit `e244b35ba70864c029411e81ed1bbd4dee4d2926`. `bot/pumpswap_protocol.py` contains static discriminators, account privileges and buyback recipients. `tests/fixtures/pumpswap_v2_idl.json` preserves the two exact instruction definitions and source provenance for offline comparison. [1] [2]

| Property | Implementation |
|---|---|
| Buy | `buy_exact_quote_in_v2`: exact WSOL input and positive minimum base output |
| Sell | `sell_v2`: exact raw base-token input and positive minimum WSOL output |
| Serialization | Official 8-byte discriminator followed by two little-endian `u64` amounts |
| Accounts | Exact official 17-role sequence and signer/writable privileges |
| Address derivation | User and pool ATAs; global config, user-volume, fee-config and event-authority PDAs |
| Fee destination | WSOL ATA of one of the eight pinned buyback recipient wallets |
| Message | Version 0 with static account keys, one required wallet signer and no lookup tables |
| Wire size | Both unsigned and signed transaction bytes must fit the 1232-byte limit |

The pool vault addresses are derived as pool-owned ATAs. A later on-chain decoder must compare these addresses with the pool's stored vaults and verify the mint/token-account owners. The selected buyback recipient's WSOL account must exist; the builder does not create or fund a third-party recipient account.

## Wallet account setup and SOL handling

Both user token accounts receive idempotent ATA-creation instructions before the swap. Existing valid accounts are reused. A buy then transfers exactly the requested input lamports from the wallet to its canonical WSOL ATA and executes `SyncNative`. A sell does not wrap additional SOL.

`unwrap_sol=False` is the default. Setting it explicitly to `True` adds a close instruction after the swap for the user's canonical WSOL ATA, returning SOL and rent to that same wallet. This unwraps any pre-existing WSOL balance in that account too. It never closes the base-token account, changes an authority or sends cleanup proceeds to another wallet.

The v2 swap can separately create a user-volume account or top up an older pool's rent. Token-account rent, program-account rent and base network fees are not covered by the builder's compute-fee cap. Their full wallet impact must be budgeted and simulated before funded integration. [3]

## Build request and limits

`SwapIntent` contains the side, intended base mint, exact input and minimum output. All amounts must be positive unsigned 64-bit integers. Human-unit floats, percentage strings, booleans and overflow values are rejected.

`BuildLimits` supplies separate maximum buy lamports, maximum raw sell quantity and maximum compute-priority-fee lamports. Zero input caps disable that side. These caps are caller-retained limits, not inferred wallet balances or a guaranteed loss ceiling.

`PumpSwapBuildRequest` includes the route metadata, wallet public key, intent, recent blockhash, last valid block height, limits, buyback recipient, compute-unit settings and optional unwrapping policy. The wallet must be on-curve and distinct from the route pool, mints and program. Unsupported route metadata, recipients and malformed or zero blockhashes are rejected.

The compute fee uses integer ceiling arithmetic:

```text
compute_fee_lamports = ceil(compute_unit_limit * micro_lamports_per_unit / 1_000_000)
```

The builder rejects compute fees above the retained cap. It stores the supplied expiry height but does not query chain height or prove that the blockhash is fresh. Minimum outputs must come from a later verified, size-specific quote path; the builder does not derive them from DexScreener.

## Signing boundary

`build_unsigned_pumpswap_transaction(request)` returns a `BuiltPumpSwapTransaction` containing the immutable request and unsigned bytes. Its sole signature slot is empty.

`sign_pumpswap_transaction(built, keypair, expected_request=request)` independently rebuilds the unsigned transaction from the caller's retained expected request. It compares both the request and exact bytes before signing. The wallet must match the expected fee payer. The signed result includes the request, signature and wire bytes, with the wire excluded from its default representation.

Retain `expected_request` independently of any untrusted transaction or provider response. Deriving it from untrusted envelope data defeats that independent comparison. The signer does not accept arbitrary transaction bytes, append instructions, fetch a private key or broadcast a transaction.

Canonical rebuilding binds the signed transaction to the chosen inputs, derived account roles, compute settings, blockhash and cleanup policy. It does not prove pool existence, token safety, quote quality, account balances or chain freshness. Those checks remain required before production signing. Signed bytes authorize execution if submitted; do not log or share them.

## Test in local Windows VS Code

After merging and pulling the code, activate the repository's virtual environment. Run these offline tests in an available terminal; they do not use the running worker's database or wallet:

```powershell
python -m pytest tests/test_pumpswap_route.py tests/test_pumpswap_builder.py -q -W error
```

Run the full suite with:

```powershell
python -m pytest tests/ -q -W error
```

Keep the worker in paper mode. Starting `python run.py` does not invoke this new builder or signer; worker integration is a later change. Do not switch live flags to test this step.

## Remaining mainnet integration

Implement the verified pool/mint/account decoder, executable quotes and total wallet-cost checks. Add simulation of the exact transaction, a durable intent/signed-byte/blockhash journal, confirmation and safe reconciliation. Only then connect this builder to the worker's existing live gates and add a controlled broadcast path.

## References

[1]: https://github.com/pump-fun/pump-public-docs/blob/e244b35ba70864c029411e81ed1bbd4dee4d2926/idl/pump_amm.json "Pinned official PumpSwap IDL"
[2]: https://github.com/pump-fun/pump-public-docs/blob/e244b35ba70864c029411e81ed1bbd4dee4d2926/docs/FEE_RECIPIENTS.md "Pinned official buyback fee recipients"
[3]: https://github.com/pump-fun/pump-public-docs/blob/e244b35ba70864c029411e81ed1bbd4dee4d2926/docs/instructions/PUMP_SWAP_TRADE_V2.md "PumpSwap v2 account requirements and rent costs"
