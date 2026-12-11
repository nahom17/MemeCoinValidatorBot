"""Offline PumpSwap v2 builder and explicit local signer; never broadcasts.

Only caller-retained build requests are signable, not arbitrary provider bytes.
Pool/mint metadata, quote bounds, blockhash/expiry and balances must be verified
by later integration. This module does not read settings, environment variables,
private-key strings, RPCs or databases and is not connected to the live worker.
"""
from dataclasses import dataclass, field

from solders.compute_budget import set_compute_unit_limit, set_compute_unit_price
from solders.hash import Hash, ParseHashError
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import MessageV0
from solders.null_signer import NullSigner
from solders.pubkey import Pubkey
from solders.system_program import TransferParams, transfer
from solders.transaction import VersionedTransaction
from spl.token.instructions import (
    CloseAccountParams,
    SyncNativeParams,
    close_account,
    create_idempotent_associated_token_account,
    get_associated_token_address,
    sync_native,
)

from bot.pumpswap_protocol import (
    BUY_DISCRIMINATOR,
    BUYBACK_FEE_RECIPIENTS,
    PUMP_FEE_PROGRAM_ID,
    SELL_DISCRIMINATOR,
    SWAP_ACCOUNT_LAYOUT,
)
from bot.pumpswap_route import (
    PoolRouteMetadata,
    UnsupportedPumpSwapRoute,
    select_pumpswap_route,
)

U64_MAX = (1 << 64) - 1
MAX_COMPUTE_UNITS = 1_400_000
MAX_TRANSACTION_BYTES = 1232
SYSTEM_PROGRAM_ID = "11111111111111111111111111111111"


class PumpSwapBuildError(ValueError):
    """Build inputs or an unsigned signing envelope violate the fixed contract."""


@dataclass(frozen=True)
class SwapIntent:
    """Exact raw input and encoded minimum output; no human-unit floats."""

    side: str
    mint: str
    amount_in: int
    minimum_amount_out: int


@dataclass(frozen=True)
class BuildLimits:
    """Explicit input/compute caps, not a total-wallet-cost or loss guarantee.

    Zero input caps disable the corresponding side. The compute-fee cap excludes
    base transaction fees, token-account rent and program-account rent/top-ups.
    """

    max_buy_lamports: int
    max_sell_raw_amount: int
    max_compute_fee_lamports: int


@dataclass(frozen=True)
class PumpSwapBuildRequest:
    metadata: PoolRouteMetadata
    user_public_key: str
    intent: SwapIntent
    recent_blockhash: str
    last_valid_block_height: int
    limits: BuildLimits
    buyback_recipient: str = BUYBACK_FEE_RECIPIENTS[0]
    compute_unit_limit: int = 400_000
    compute_unit_price_micro_lamports: int = 0
    # Explicit cleanup only of this user's canonical WSOL ATA, back to this user.
    unwrap_sol: bool = False


@dataclass(frozen=True)
class BuiltPumpSwapTransaction:
    request: PumpSwapBuildRequest
    transaction_bytes: bytes = field(repr=False)


@dataclass(frozen=True)
class SignedPumpSwapTransaction:
    request: PumpSwapBuildRequest
    transaction_bytes: bytes = field(repr=False)
    signature: str


def _u64(value, name, *, positive=False):
    if type(value) is not int or not (int(positive) <= value <= U64_MAX):
        qualifier = "positive" if positive else "nonnegative"
        raise PumpSwapBuildError(f"{name} must be a {qualifier} u64 integer")
    return value


def _pubkey(value, name):
    if not isinstance(value, str):
        raise PumpSwapBuildError(f"{name} must be a public-key string")
    try:
        return Pubkey.from_string(value)
    except (ValueError, TypeError):
        raise PumpSwapBuildError(f"Invalid {name}") from None


def _validate_request(request):
    if not isinstance(request, PumpSwapBuildRequest):
        raise PumpSwapBuildError("An explicit PumpSwapBuildRequest is required")
    if not isinstance(request.intent, SwapIntent) or not isinstance(request.limits, BuildLimits):
        raise PumpSwapBuildError("Explicit SwapIntent and BuildLimits are required")
    try:
        selected = select_pumpswap_route(request.metadata, request.intent.mint)
        selected.instruction_for(request.intent.side)
    except UnsupportedPumpSwapRoute as exc:
        raise PumpSwapBuildError(str(exc)) from None
    user = _pubkey(request.user_public_key, "user public key")
    if not user.is_on_curve():
        raise PumpSwapBuildError("User must be an on-curve wallet public key")
    if request.user_public_key in (selected.pool_address, selected.base_mint,
                                   selected.quote_mint, selected.program_id):
        raise PumpSwapBuildError("User cannot alias a route pool, mint or program")
    if request.buyback_recipient not in BUYBACK_FEE_RECIPIENTS:
        raise PumpSwapBuildError("Buyback recipient is outside the pinned recipient set")
    if not isinstance(request.recent_blockhash, str):
        raise PumpSwapBuildError("Recent blockhash must be a string")
    try:
        blockhash = Hash.from_string(request.recent_blockhash)
    except (ParseHashError, ValueError, TypeError):
        raise PumpSwapBuildError("Invalid recent blockhash") from None
    if blockhash == Hash.default():
        raise PumpSwapBuildError("Default/zero blockhash is not supported")
    _u64(request.last_valid_block_height, "last valid block height", positive=True)
    _u64(request.intent.amount_in, "input amount", positive=True)
    _u64(request.intent.minimum_amount_out, "minimum output", positive=True)
    for name in ("max_buy_lamports", "max_sell_raw_amount", "max_compute_fee_lamports"):
        _u64(getattr(request.limits, name), name)
    cap = (request.limits.max_buy_lamports if request.intent.side == "buy"
           else request.limits.max_sell_raw_amount)
    if request.intent.amount_in > cap:
        raise PumpSwapBuildError("Input amount exceeds the explicit side-specific cap")
    _u64(request.compute_unit_limit, "compute unit limit", positive=True)
    if request.compute_unit_limit > MAX_COMPUTE_UNITS:
        raise PumpSwapBuildError("Compute unit limit exceeds the Solana maximum")
    _u64(request.compute_unit_price_micro_lamports, "compute unit price")
    compute_fee = (request.compute_unit_limit * request.compute_unit_price_micro_lamports
                   + 999_999) // 1_000_000
    if compute_fee > request.limits.max_compute_fee_lamports:
        raise PumpSwapBuildError("Compute priority fee exceeds the explicit cap")
    if type(request.unwrap_sol) is not bool:
        raise PumpSwapBuildError("unwrap_sol must be an explicit boolean")
    return selected, user, blockhash


def _addresses(selected, user, buyback_recipient):
    program = Pubkey.from_string(selected.program_id)
    token_program = Pubkey.from_string(selected.base_token_program)
    base_mint = Pubkey.from_string(selected.base_mint)
    quote_mint = Pubkey.from_string(selected.quote_mint)
    pool = Pubkey.from_string(selected.pool_address)
    fee_program = Pubkey.from_string(PUMP_FEE_PROGRAM_ID)
    return {
        "pool": pool,
        "user": user,
        "global_config": Pubkey.find_program_address([b"global_config"], program)[0],
        "base_mint": base_mint,
        "quote_mint": quote_mint,
        "user_base_token_account": get_associated_token_address(user, base_mint, token_program),
        "user_quote_token_account": get_associated_token_address(user, quote_mint, token_program),
        "pool_base_token_account": get_associated_token_address(pool, base_mint, token_program),
        "pool_quote_token_account": get_associated_token_address(pool, quote_mint, token_program),
        "base_token_program": token_program,
        "quote_token_program": token_program,
        "system_program": Pubkey.from_string(SYSTEM_PROGRAM_ID),
        "user_volume_accumulator": Pubkey.find_program_address(
            [b"user_volume_accumulator", bytes(user)], program)[0],
        "fee_config": Pubkey.find_program_address(
            [b"fee_config", bytes(program)], fee_program)[0],
        "buyback_fee_recipient": get_associated_token_address(
            Pubkey.from_string(buyback_recipient), quote_mint, token_program),
        "event_authority": Pubkey.find_program_address([b"__event_authority"], program)[0],
        "program": program,
    }


def _swap_instruction(request, addresses):
    discriminator = BUY_DISCRIMINATOR if request.intent.side == "buy" else SELL_DISCRIMINATOR
    data = (discriminator + request.intent.amount_in.to_bytes(8, "little")
            + request.intent.minimum_amount_out.to_bytes(8, "little"))
    accounts = [AccountMeta(addresses[name], signer, writable)
                for name, signer, writable in SWAP_ACCOUNT_LAYOUT]
    return Instruction(addresses["program"], data, accounts)


def build_swap_instruction(request):
    """Build just the verified-format v2 instruction, with derived account roles.

    Derived pool vaults must later be compared with the decoded on-chain pool.
    The recipient token account must already exist; this builder does not fund it.
    """
    selected, user, _ = _validate_request(request)
    return _swap_instruction(request, _addresses(selected, user, request.buyback_recipient))


def build_unsigned_pumpswap_transaction(request):
    """Build a canonical unsigned v0 transaction with one wallet signer, no ALTs.

    Idempotent ATA creation is included for the wallet's base and quote accounts.
    Buys wrap exactly the input SOL and sync WSOL before swapping. Sells transfer
    no SOL into WSOL. Optional unwrapping closes only the user's WSOL ATA to the
    same user; existing WSOL is unwrapped too. The base ATA is never closed.
    """
    selected, user, blockhash = _validate_request(request)
    addresses = _addresses(selected, user, request.buyback_recipient)
    token_program = addresses["base_token_program"]
    instructions = [
        set_compute_unit_limit(request.compute_unit_limit),
        set_compute_unit_price(request.compute_unit_price_micro_lamports),
        create_idempotent_associated_token_account(user, user, addresses["base_mint"], token_program),
        create_idempotent_associated_token_account(user, user, addresses["quote_mint"], token_program),
    ]
    if request.intent.side == "buy":
        instructions.extend([
            transfer(TransferParams(from_pubkey=user,
                                    to_pubkey=addresses["user_quote_token_account"],
                                    lamports=request.intent.amount_in)),
            sync_native(SyncNativeParams(program_id=token_program,
                                         account=addresses["user_quote_token_account"])),
        ])
    instructions.append(_swap_instruction(request, addresses))
    if request.unwrap_sol:
        instructions.append(close_account(CloseAccountParams(
            program_id=token_program, account=addresses["user_quote_token_account"],
            dest=user, owner=user, signers=[])))
    message = MessageV0.try_compile(user, instructions, [], blockhash)
    unsigned = VersionedTransaction(message, [NullSigner(user)])
    unsigned.sanitize()
    if message.header.num_required_signatures != 1 or message.account_keys[0] != user:
        raise PumpSwapBuildError("Builder produced an unsupported signer/fee payer")
    wire = bytes(unsigned)
    if len(wire) > MAX_TRANSACTION_BYTES:
        raise PumpSwapBuildError("Transaction exceeds the Solana wire-size limit")
    return BuiltPumpSwapTransaction(request, wire)


def sign_pumpswap_transaction(built, keypair, *, expected_request):
    """Rebuild from an independently retained expected request, then sign locally.

    Do not derive expected_request from untrusted built/provider data. This check
    binds the signature to the retained intent, account derivations, blockhash,
    compute caps and cleanup policy, but not to verified chain/quote evidence.
    Returns bytes/signature only; it never broadcasts or persists signed bytes.
    """
    if not isinstance(built, BuiltPumpSwapTransaction):
        raise PumpSwapBuildError("Only a built PumpSwap transaction is signable")
    canonical = build_unsigned_pumpswap_transaction(expected_request)
    if built.request != expected_request or built.transaction_bytes != canonical.transaction_bytes:
        raise PumpSwapBuildError("Built transaction differs from the retained expected request")
    if not isinstance(keypair, Keypair):
        raise PumpSwapBuildError("An explicit local Keypair is required")
    if str(keypair.pubkey()) != expected_request.user_public_key:
        raise PumpSwapBuildError("Signing wallet differs from the expected fee payer")
    transaction = VersionedTransaction.from_bytes(canonical.transaction_bytes)
    signed = VersionedTransaction(transaction.message, [keypair])
    signed.sanitize()
    if not all(signed.verify_with_results()):
        raise PumpSwapBuildError("Local signature verification failed")
    wire = bytes(signed)
    if len(wire) > MAX_TRANSACTION_BYTES:
        raise PumpSwapBuildError("Signed transaction exceeds the Solana wire-size limit")
    return SignedPumpSwapTransaction(expected_request, wire, str(signed.signatures[0]))
