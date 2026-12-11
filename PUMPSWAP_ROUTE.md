# First PumpSwap route: SOL / ordinary SPL, v2

The first adapter route is `pumpswap-sol-spl-v2`: one explicitly selected PumpSwap pool, with a memecoin as the base asset and wrapped SOL as the quote asset. Both mints must use the ordinary SPL Token program. Cashback and Mayhem pools are excluded from this first implementation.

**Status: route contract and offline building/local signing implemented; live-worker swap execution not integrated.** `bot/pumpswap_route.py` remains a pure metadata-compatibility selector with no network or wallet operations. The separate `bot/pumpswap_builder.py` builds and signs the fixed transaction format without broadcasting; see [PUMPSWAP_BUILDING.md](PUMPSWAP_BUILDING.md). Existing paper defaults and live validation gates are unchanged.

## Route boundaries

| Property | First route |
|---|---|
| Cluster | `mainnet-beta`; this is a declared target, not an RPC cluster attestation |
| Program | `pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA` |
| Quote mint | Wrapped SOL: `So11111111111111111111111111111111111111112` |
| Base and quote token programs | Ordinary SPL: `TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA` |
| Buy | `buy_exact_quote_in_v2(spendable_quote_in, min_base_amount_out)` |
| Sell | `sell_v2(base_amount_in, min_quote_amount_out)` |
| Amount representation | Unsigned 64-bit raw token units; WSOL quote amounts are lamports |
| Swap instruction accounts | The 17 ordered accounts below, without remaining accounts |
| Routing | Exactly one swap through the explicitly selected pool; no auto routing or multi-hop |
| Address lookup tables | Excluded initially; use static account keys |
| Pool flags | Both `is_cashback_coin` and `is_mayhem_mode` must be explicitly `false` |

The v2 buy spends the specified quote amount, including protocol trade fees, with an encoded minimum token output. The v2 sell spends the specified raw token amount, with an encoded minimum quote output after protocol trade fees. Network fees and account rent are separate wallet costs. The builder encodes positive integer bounds and applies caller-retained input caps; verified quote derivation and complete wallet-cost validation remain later work. [1]

## Ordered swap accounts

The official v2 swap uses these accounts in order. The builder derives the account addresses and uses the official privileges; an on-chain decoder and transaction validator still need to verify the actual accounts and state. [1]

1. `pool`
2. `user`
3. `global_config`
4. `base_mint`
5. `quote_mint`
6. `user_base_token_account`
7. `user_quote_token_account`
8. `pool_base_token_account`
9. `pool_quote_token_account`
10. `base_token_program`
11. `quote_token_program`
12. `system_program`
13. `user_volume_accumulator`
14. `fee_config`
15. `buyback_fee_recipient`
16. `event_authority`
17. `program`

The user base and quote token accounts must exist before the swap instruction executes. The full transaction may need setup, wrapping, compute-budget and cleanup instructions. User-volume-account creation or an older pool layout can incur rent costs. [1]

## Selector contract

`PoolRouteMetadata` requires the pool address, owner program, base/quote mints, base/quote token programs and both pool flags. `select_pumpswap_route(metadata, expected_base_mint)` checks public-key formats, declared cluster and compatibility with the fixed route. It returns an immutable `SelectedPumpSwapRoute` bound to the explicit pool and intended base mint. `instruction_for("buy")` and `instruction_for("sell")` return the two approved instruction names.

Missing or unreadable flags are rejected, not converted to `false`. An eventual chain decoder may normalize absent trailing fields only after verifying a supported older account layout under the official schema. Off-chain labels and caller-supplied dictionaries are not chain evidence.

This selector does **not** verify actual pool ownership, account discriminators, PDAs, vault ownership, mint safety, balances, liquidity, fees, freshness or transaction economics. Passing synthetic metadata only demonstrates route compatibility. No import or call changes `TRADING_MODE`, enables live trading or relaxes `bot/trader.py`.

## Explicit exclusions

Token-2022 assets, cashback pools, Mayhem pools, non-SOL quote assets, SOL/SOL pairs, bonding-curve trades, v1 swaps, exact-base-output v2 buys, multi-hop trades, auto routing and address lookup tables are outside this first route. PumpSwap v2 itself supports Mayhem pools; excluding them is this bot's initial scope choice. Cashback pools require a separate supported v1 path. [1]

An eligible route is not a guarantee against a rug or a price crash. Mint-authority, freeze-authority, holder-concentration, liquidity and other strategy checks remain separate requirements. This route does not cover every newly created Pump.fun token.

## Work before a live swap

The exact v2 builder, wallet ATA setup, SOL wrapping, optional WSOL cleanup and explicit local signer are now implemented separately. Next, verify the on-chain pool/mint/accounts, add migration discovery and size-specific quotes, and implement chain-aware instruction validation, simulation, wallet-cost accounting and durable submission recovery. Add a broadcast-disabled mainnet simulation path before a supervised funded trial.

Keep `TRADING_MODE=paper` and `ENABLE_LIVE_TRADING=false` while those components are unfinished. Adding the PumpSwap program to the allowlist alone still cannot pass the existing custom-program validator.

## Offline tests

Run the new route tests from the repository root:

```powershell
python -m pytest tests/test_pumpswap_route.py -q -W error
```

Run the full unit suite, not the legacy root-level manual trading utilities:

```powershell
python -m pytest tests/ -q -W error
```

## References

[1]: https://github.com/pump-fun/pump-public-docs/blob/main/docs/instructions/PUMP_SWAP_TRADE_V2.md "Official PumpSwap Trades V2 account order and instruction semantics"
