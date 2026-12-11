"""First PumpSwap route contract; no RPC, signing, building or broadcasting.

This is step 1 of the adapter implementation, not an enabled live adapter.
Metadata must eventually come from a verified on-chain pool/mint decoder. This
module checks route compatibility only; it does not prove account ownership,
liquidity, mint safety, freshness, account order or transaction economics.
"""
from dataclasses import dataclass, field

from solders.pubkey import Pubkey

SUPPORTED_CLUSTER = "mainnet-beta"
ROUTE_ID = "pumpswap-sol-spl-v2"
PUMP_SWAP_PROGRAM_ID = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
WRAPPED_SOL_MINT = "So11111111111111111111111111111111111111112"
SPL_TOKEN_PROGRAM_ID = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
BUY_INSTRUCTION = "buy_exact_quote_in_v2"
SELL_INSTRUCTION = "sell_v2"
# All amounts are u64 raw token units; WSOL quote amounts are lamports.
BUY_ARGUMENTS = ("spendable_quote_in", "min_base_amount_out")
SELL_ARGUMENTS = ("base_amount_in", "min_quote_amount_out")
MAX_SWAPS_PER_TRANSACTION = 1
ALLOW_AUTO_ROUTING = False
ALLOW_ADDRESS_LOOKUP_TABLES = False
ALLOW_REMAINING_ACCOUNTS = False
# Ordered accounts for the swap instruction itself, not the whole transaction.
SWAP_ACCOUNT_NAMES = (
    "pool", "user", "global_config", "base_mint", "quote_mint",
    "user_base_token_account", "user_quote_token_account",
    "pool_base_token_account", "pool_quote_token_account",
    "base_token_program", "quote_token_program", "system_program",
    "user_volume_accumulator", "fee_config", "buyback_fee_recipient",
    "event_authority", "program",
)


class UnsupportedPumpSwapRoute(ValueError):
    """Metadata or action is outside the first route's explicit scope."""


@dataclass(frozen=True)
class PoolRouteMetadata:
    """Explicit metadata input, not an on-chain verification attestation.

    No flags have defaults: a decoder must supply the flags rather than treating
    missing/unreadable evidence as a supported pool. Program IDs are mint account
    owners, not the off-chain indexer's DEX label.
    """

    pool_address: str
    owner_program: str
    base_mint: str
    quote_mint: str
    base_token_program: str
    quote_token_program: str
    is_cashback_coin: bool
    is_mayhem_mode: bool


@dataclass(frozen=True)
class SelectedPumpSwapRoute:
    """One explicitly selected pool/mint; still not an executable transaction."""

    pool_address: str
    base_mint: str
    route_id: str = field(default=ROUTE_ID, init=False)
    cluster: str = field(default=SUPPORTED_CLUSTER, init=False)
    program_id: str = field(default=PUMP_SWAP_PROGRAM_ID, init=False)
    quote_mint: str = field(default=WRAPPED_SOL_MINT, init=False)
    base_token_program: str = field(default=SPL_TOKEN_PROGRAM_ID, init=False)
    quote_token_program: str = field(default=SPL_TOKEN_PROGRAM_ID, init=False)

    def instruction_for(self, side):
        return instruction_for_side(side)


def _public_key(value, name):
    if not isinstance(value, str):
        raise UnsupportedPumpSwapRoute(f"{name} must be a public-key string")
    try:
        Pubkey.from_string(value)
    except (ValueError, TypeError):
        raise UnsupportedPumpSwapRoute(f"Invalid {name}") from None
    return value


def instruction_for_side(side):
    """Choose only the fixed-budget v2 buy or exact-token-input v2 sell."""
    if side == "buy":
        return BUY_INSTRUCTION
    if side == "sell":
        return SELL_INSTRUCTION
    raise UnsupportedPumpSwapRoute("Only buy and sell actions are supported")


def select_pumpswap_route(metadata, expected_base_mint, *, cluster=SUPPORTED_CLUSTER):
    """Fail closed on unsupported metadata; do not load settings or use a wallet.

    The later on-chain decoder must verify the pool discriminator, PDAs, vaults
    and mint owners before calling this helper. The later transaction validator
    must enforce the account sequence, single-swap policy and economic limits.
    """
    if cluster != SUPPORTED_CLUSTER:
        raise UnsupportedPumpSwapRoute("The first route targets mainnet-beta only")
    if not isinstance(metadata, PoolRouteMetadata):
        raise UnsupportedPumpSwapRoute("Explicit pool route metadata is required")
    expected_base_mint = _public_key(expected_base_mint, "expected base mint")
    for name in ("pool_address", "owner_program", "base_mint", "quote_mint",
                 "base_token_program", "quote_token_program"):
        _public_key(getattr(metadata, name), name)
    for name in ("is_cashback_coin", "is_mayhem_mode"):
        if type(getattr(metadata, name)) is not bool:
            raise UnsupportedPumpSwapRoute(f"{name} must be an explicit boolean")
    if metadata.owner_program != PUMP_SWAP_PROGRAM_ID:
        raise UnsupportedPumpSwapRoute("Pool owner must be the PumpSwap program")
    if metadata.base_mint != expected_base_mint:
        raise UnsupportedPumpSwapRoute("Pool base mint differs from trade intent")
    if metadata.quote_mint != WRAPPED_SOL_MINT:
        raise UnsupportedPumpSwapRoute("Only wrapped-SOL-quoted pools are supported")
    if metadata.base_mint == WRAPPED_SOL_MINT:
        raise UnsupportedPumpSwapRoute("A SOL/SOL pool is not a supported memecoin route")
    if metadata.pool_address in (metadata.base_mint, metadata.quote_mint, PUMP_SWAP_PROGRAM_ID):
        raise UnsupportedPumpSwapRoute("Pool address must be distinct from mints and program")
    if (metadata.base_token_program != SPL_TOKEN_PROGRAM_ID
            or metadata.quote_token_program != SPL_TOKEN_PROGRAM_ID):
        raise UnsupportedPumpSwapRoute("Only ordinary SPL token programs are supported")
    if metadata.is_cashback_coin:
        raise UnsupportedPumpSwapRoute("Cashback pools require a separate v1 route")
    if metadata.is_mayhem_mode:
        raise UnsupportedPumpSwapRoute("Mayhem pools are excluded from the first route")
    return SelectedPumpSwapRoute(metadata.pool_address, metadata.base_mint)
