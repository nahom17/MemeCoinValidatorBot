"""Offline v0 construction tests; synthetic metadata is not on-chain proof.

Only fresh, in-memory Keypair() wallets are used. Nothing is funded, submitted,
quoted, simulated, or saved as signed wire bytes.
"""

import builtins
import hashlib
import importlib.util
import json
import os
import socket
import sqlite3
import struct
import sys
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest
import requests
from solders.hash import Hash
from solders.instruction import CompiledInstruction
from solders.keypair import Keypair
from solders.message import MessageV0, to_bytes_versioned
from solders.pubkey import Pubkey
from solders.signature import Signature
from solders.transaction import VersionedTransaction

from bot import pumpswap_builder as builder
from bot import pumpswap_protocol as protocol
from bot.pumpswap_builder import (
    BuildLimits,
    BuiltPumpSwapTransaction,
    PumpSwapBuildError,
    PumpSwapBuildRequest,
    SignedPumpSwapTransaction,
    SwapIntent,
    build_swap_instruction,
    build_unsigned_pumpswap_transaction,
    sign_pumpswap_transaction,
)
from bot.pumpswap_route import PoolRouteMetadata

PROGRAM = Pubkey.from_string("pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA")
TOKEN = Pubkey.from_string("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")
WSOL = Pubkey.from_string("So11111111111111111111111111111111111111112")
SYSTEM = Pubkey.from_string("11111111111111111111111111111111")
ASSOCIATED = Pubkey.from_string("ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL")
COMPUTE = Pubkey.from_string("ComputeBudget111111111111111111111111111111")
U64_MAX = (1 << 64) - 1
SOL_INPUT = 10_000_000
PINNED_COMMIT = "e244b35ba70864c029411e81ed1bbd4dee4d2926"
PINNED_HASH = "b7d8c57a4d9c4dd0109a9ab893052352333252d4eedced10ac091d4d66cab89b"


@pytest.fixture(scope="module")
def idl():
    path = Path(__file__).parent / "fixtures" / "pumpswap_v2_idl.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def wallet():
    return Keypair()


@pytest.fixture
def build_request(wallet):
    # These addresses and flags are only explicit, synthetic test inputs.
    pool = Pubkey.find_program_address([b"offline-test-pool"], PROGRAM)[0]
    mint = Pubkey.new_unique()
    metadata = PoolRouteMetadata(
        pool_address=str(pool),
        owner_program=str(PROGRAM),
        base_mint=str(mint),
        quote_mint=str(WSOL),
        base_token_program=str(TOKEN),
        quote_token_program=str(TOKEN),
        is_cashback_coin=False,
        is_mayhem_mode=False,
    )
    return PumpSwapBuildRequest(
        metadata=metadata,
        user_public_key=str(wallet.pubkey()),
        intent=SwapIntent("buy", str(mint), SOL_INPUT, 42),
        recent_blockhash=str(Hash.new_unique()),
        last_valid_block_height=123_456,
        limits=BuildLimits(20_000_000, 1_000_000_000, 1_000),
    )


def definition(idl, side):
    name = "buy_exact_quote_in_v2" if side == "buy" else "sell_v2"
    return next(item for item in idl["instructions"] if item["name"] == name)


def ata(owner, mint):
    # Independent seed derivation, not the builder's SPL helper.
    return Pubkey.find_program_address(
        [bytes(owner), bytes(TOKEN), bytes(mint)], ASSOCIATED
    )[0]


def expected_addresses(build_request, idl):
    user = Pubkey.from_string(build_request.user_public_key)
    pool = Pubkey.from_string(build_request.metadata.pool_address)
    mint = Pubkey.from_string(build_request.intent.mint)
    addresses = {
        "pool": pool,
        "user": user,
        "global_config": Pubkey.find_program_address([b"global_config"], PROGRAM)[0],
        "base_mint": mint,
        "quote_mint": WSOL,
        "user_base_token_account": ata(user, mint),
        "user_quote_token_account": ata(user, WSOL),
        "pool_base_token_account": ata(pool, mint),
        "pool_quote_token_account": ata(pool, WSOL),
        "base_token_program": TOKEN,
        "quote_token_program": TOKEN,
        "system_program": SYSTEM,
        "buyback_fee_recipient": ata(
            Pubkey.from_string(build_request.buyback_recipient), WSOL
        ),
        "program": PROGRAM,
    }
    # Derive all IDL-described PDAs from the fixture, including fee-program seeds.
    for account in definition(idl, build_request.intent.side)["accounts"]:
        if "pda" not in account:
            continue
        pda = account["pda"]
        seeds = [
            bytes(seed["value"])
            if seed["kind"] == "const"
            else bytes(addresses[seed["path"]])
            for seed in pda["seeds"]
        ]
        program = (
            Pubkey.from_bytes(bytes(pda["program"]["value"]))
            if "program" in pda
            else PROGRAM
        )
        addresses[account["name"]] = Pubkey.find_program_address(seeds, program)[0]
    return addresses


def decoded(built):
    transaction = VersionedTransaction.from_bytes(built.transaction_bytes)
    return transaction, transaction.message


def instruction_keys(message, instruction):
    return [message.account_keys[index] for index in instruction.accounts]


def program_of(message, instruction):
    return message.account_keys[instruction.program_id_index]


def rejection(build_request, match=None):
    for build in (build_swap_instruction, build_unsigned_pumpswap_transaction):
        with pytest.raises(PumpSwapBuildError, match=match):
            build(build_request)


def test_pinned_idl_provenance_and_both_v2_layouts(idl):
    # This extracted fixture records the full upstream IDL hash; it is not the
    # full source bytes, so hashing this extraction would not verify that hash.
    source = (
        f"https://raw.githubusercontent.com/pump-fun/pump-public-docs/{PINNED_COMMIT}"
    )
    assert idl["source_commit"] == protocol.IDL_SOURCE_COMMIT == PINNED_COMMIT
    assert idl["full_idl_sha256"] == protocol.IDL_SHA256 == PINNED_HASH
    assert idl["source_url"] == protocol.IDL_SOURCE_URL == f"{source}/idl/pump_amm.json"
    assert (
        idl["fee_recipients_source_url"]
        == protocol.FEE_RECIPIENTS_SOURCE_URL
        == f"{source}/docs/FEE_RECIPIENTS.md"
    )
    assert idl["program_id"] == str(PROGRAM)
    assert len(idl["instructions"]) == 2
    assert tuple(idl["buyback_fee_recipients"]) == protocol.BUYBACK_FEE_RECIPIENTS
    assert len(set(idl["buyback_fee_recipients"])) == 8
    for side, args, discriminator in (
        (
            "buy",
            ["spendable_quote_in", "min_base_amount_out"],
            protocol.BUY_DISCRIMINATOR,
        ),
        (
            "sell",
            ["base_amount_in", "min_quote_amount_out"],
            protocol.SELL_DISCRIMINATOR,
        ),
    ):
        item = definition(idl, side)
        assert item["args"] == [{"name": name, "type": "u64"} for name in args]
        assert bytes(item["discriminator"]) == discriminator
        assert (
            hashlib.sha256(f"global:{item['name']}".encode()).digest()[:8]
            == discriminator
        )
        fixture_layout = tuple(
            (
                account["name"],
                account.get("signer", False),
                account.get("writable", False),
            )
            for account in item["accounts"]
        )
        assert len(fixture_layout) == 17
        assert fixture_layout == protocol.SWAP_ACCOUNT_LAYOUT
        fee = next(
            account for account in item["accounts"] if account["name"] == "fee_config"
        )
        assert (
            str(Pubkey.from_bytes(bytes(fee["pda"]["program"]["value"])))
            == protocol.PUMP_FEE_PROGRAM_ID
        )
        assert fee["pda"]["seeds"][1]["value"] == list(bytes(PROGRAM))


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize(
    "amount,minimum",
    [(SOL_INPUT, 42), (0x0102030405060708, 0x1112131415161718), (U64_MAX, U64_MAX)],
)
def test_exact_swap_payload_and_idl_account_roles(
    build_request, idl, side, amount, minimum
):
    build_request = replace(
        build_request,
        intent=replace(
            build_request.intent,
            side=side,
            amount_in=amount,
            minimum_amount_out=minimum,
        ),
        limits=BuildLimits(U64_MAX, U64_MAX, 0),
    )
    instruction = build_swap_instruction(build_request)
    item = definition(idl, side)
    addresses = expected_addresses(build_request, idl)
    assert instruction.program_id == PROGRAM
    assert instruction.data == bytes(item["discriminator"]) + struct.pack(
        "<QQ", amount, minimum
    )
    assert len(instruction.data) == 24
    assert len(instruction.accounts) == len(item["accounts"])
    for actual, account in zip(instruction.accounts, item["accounts"], strict=True):
        assert actual.pubkey == addresses[account["name"]]
        assert actual.is_signer is account.get("signer", False)
        assert actual.is_writable is account.get("writable", False)
    assert (
        str(addresses["global_config"])
        == "ADyA8hdefvWN2dbGGWFotbzWxrAvLW83WG6QCVXvJKqw"
    )
    assert (
        str(addresses["fee_config"]) == "5PHirr8joyTMp9JMm6nW7hNDVyEYdkzDqazxPD7RaTjx"
    )
    assert not addresses["global_config"].is_on_curve()
    assert not addresses["fee_config"].is_on_curve()


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("unwrap", [False, True])
def test_unsigned_v0_payer_wire_setup_swap_and_canonical_cleanup(
    build_request, idl, side, unwrap
):
    build_request = replace(
        build_request,
        intent=replace(build_request.intent, side=side),
        unwrap_sol=unwrap,
    )
    built = build_unsigned_pumpswap_transaction(build_request)
    transaction, message = decoded(built)
    addresses = expected_addresses(build_request, idl)
    user = addresses["user"]
    assert isinstance(built, BuiltPumpSwapTransaction)
    assert built.request == build_request
    assert isinstance(message, MessageV0)
    assert transaction.version() == 0
    transaction.sanitize()
    assert message.header.num_required_signatures == 1
    assert message.header.num_readonly_signed_accounts == 0
    assert message.account_keys[0] == user
    assert [
        key
        for index, key in enumerate(message.account_keys)
        if message.is_signer(index)
    ] == [user]
    assert not message.address_table_lookups
    assert message.recent_blockhash == Hash.from_string(build_request.recent_blockhash)
    assert 0 < len(built.transaction_bytes) <= 1232
    assert transaction.signatures == [Signature.default()]
    assert transaction.verify_with_results() == [False]
    assert built.transaction_bytes[:65] == b"\x01" + bytes(64)
    assert to_bytes_versioned(message)[0] == 0x80
    assert set(message.account_keys) == set(addresses.values()) | {ASSOCIATED, COMPUTE}

    instructions = message.instructions
    assert len(instructions) == (7 if side == "buy" else 5) + int(unwrap)
    assert [program_of(message, item) for item in instructions[:4]] == [
        COMPUTE,
        COMPUTE,
        ASSOCIATED,
        ASSOCIATED,
    ]
    assert instructions[0].data == b"\x02" + struct.pack("<I", 400_000)
    assert instructions[1].data == b"\x03" + struct.pack("<Q", 0)
    assert not instructions[0].accounts and not instructions[1].accounts
    for instruction, mint, account in (
        (instructions[2], addresses["base_mint"], addresses["user_base_token_account"]),
        (instructions[3], WSOL, addresses["user_quote_token_account"]),
    ):
        assert instruction.data == b"\x01"  # CreateIdempotent, not plain Create.
        assert instruction_keys(message, instruction) == [
            user,
            account,
            user,
            mint,
            SYSTEM,
            TOKEN,
        ]

    swaps = [item for item in instructions if program_of(message, item) == PROGRAM]
    assert len(swaps) == 1
    swap = swaps[0]
    item = definition(idl, side)
    assert swap.data == bytes(item["discriminator"]) + struct.pack("<QQ", SOL_INPUT, 42)
    assert instruction_keys(message, swap) == [
        addresses[account["name"]] for account in item["accounts"]
    ]
    for index, account in zip(swap.accounts, item["accounts"], strict=True):
        assert message.is_signer(index) is account.get("signer", False)
        assert message.is_maybe_writable(index) is account.get("writable", False)

    transfers = [item for item in instructions if program_of(message, item) == SYSTEM]
    token_instructions = [
        item for item in instructions if program_of(message, item) == TOKEN
    ]
    if side == "buy":
        assert len(transfers) == 1
        assert instructions[4] == transfers[0]
        assert transfers[0].data == struct.pack("<IQ", 2, SOL_INPUT)
        assert instruction_keys(message, transfers[0]) == [
            user,
            addresses["user_quote_token_account"],
        ]
        assert instructions[5].data == b"\x11"  # SyncNative immediately after transfer.
        assert instruction_keys(message, instructions[5]) == [
            addresses["user_quote_token_account"]
        ]
        assert instructions[6] == swap
        assert [item.data for item in token_instructions] == [b"\x11"] + (
            [b"\x09"] if unwrap else []
        )
    else:
        assert transfers == []
        assert instructions[4] == swap
        assert [item.data for item in token_instructions] == (
            [b"\x09"] if unwrap else []
        )
    if unwrap:
        close = instructions[-1]
        assert program_of(message, close) == TOKEN
        assert close.data == b"\x09"
        assert instruction_keys(message, close) == [
            addresses["user_quote_token_account"],
            user,
            user,
        ]
        assert addresses["user_base_token_account"] not in instruction_keys(
            message, close
        )
    else:
        assert instructions[-1] == swap


def test_exact_point_zero_one_sol_is_ten_million_lamports(build_request):
    assert (
        int(Decimal("0.01") * Decimal(1_000_000_000))
        == build_request.intent.amount_in
        == 10_000_000
    )
    _, message = decoded(build_unsigned_pumpswap_transaction(build_request))
    assert struct.unpack("<IQ", message.instructions[4].data) == (2, 10_000_000)


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_explicit_local_signing_verifies_and_preserves_message(
    build_request, wallet, side
):
    build_request = replace(
        build_request, intent=replace(build_request.intent, side=side), unwrap_sol=True
    )
    retained = replace(
        build_request,
        intent=replace(build_request.intent),
        limits=replace(build_request.limits),
    )
    assert retained == build_request and retained is not build_request
    built = build_unsigned_pumpswap_transaction(build_request)
    unsigned, original = decoded(built)
    signed = sign_pumpswap_transaction(built, wallet, expected_request=retained)
    transaction, message = decoded(signed)
    assert isinstance(signed, SignedPumpSwapTransaction)
    assert signed.request == retained
    assert to_bytes_versioned(message) == to_bytes_versioned(original)
    assert transaction.verify_with_results() == [True]
    assert transaction.signatures[0].verify(
        wallet.pubkey(), to_bytes_versioned(message)
    )
    assert signed.signature == str(transaction.signatures[0])
    assert transaction.signatures[0] != Signature.default()
    assert unsigned.signatures == [Signature.default()]
    assert len(signed.transaction_bytes) == len(built.transaction_bytes) <= 1232
    assert signed.transaction_bytes[65:] == built.transaction_bytes[65:]
    assert sign_pumpswap_transaction(built, wallet, expected_request=retained) == signed


@pytest.mark.parametrize(
    "units,price,cap",
    [
        (1, 1, 1),
        (400_000, 1, 1),
        (400_000, 3, 2),
        (1_400_000, 1, 2),
        (400_000, 5, 2),
        (400_000, 0, 0),
    ],
)
def test_priority_fee_ceil_accepts_exact_cap_and_rejects_below(
    build_request, units, price, cap
):
    assert (units * price + 999_999) // 1_000_000 == cap
    build_request = replace(
        build_request,
        compute_unit_limit=units,
        compute_unit_price_micro_lamports=price,
        limits=replace(build_request.limits, max_compute_fee_lamports=cap),
    )
    _, message = decoded(build_unsigned_pumpswap_transaction(build_request))
    assert message.instructions[0].data == b"\x02" + struct.pack("<I", units)
    assert message.instructions[1].data == b"\x03" + struct.pack("<Q", price)
    if cap:
        rejection(
            replace(
                build_request,
                limits=replace(build_request.limits, max_compute_fee_lamports=cap - 1),
            ),
            "priority fee",
        )


@pytest.mark.parametrize("field", ["amount_in", "minimum_amount_out"])
@pytest.mark.parametrize("value", [False, True, 1.0, "1", None, -1, 0, U64_MAX + 1])
def test_amounts_reject_non_positive_or_non_u64_values(build_request, field, value):
    rejection(
        replace(build_request, intent=replace(build_request.intent, **{field: value})),
        "u64 integer",
    )


@pytest.mark.parametrize(
    "field", ["max_buy_lamports", "max_sell_raw_amount", "max_compute_fee_lamports"]
)
@pytest.mark.parametrize("value", [False, True, 1.0, "1", None, -1, U64_MAX + 1])
def test_limits_reject_non_u64_values_even_when_side_is_unused(
    build_request, field, value
):
    rejection(
        replace(build_request, limits=replace(build_request.limits, **{field: value})),
        "u64 integer",
    )


@pytest.mark.parametrize(
    "side,cap_field", [("buy", "max_buy_lamports"), ("sell", "max_sell_raw_amount")]
)
def test_side_input_cap_exact_boundary_and_disabled_side(
    build_request, side, cap_field
):
    build_request = replace(
        build_request,
        intent=replace(build_request.intent, side=side),
        limits=replace(build_request.limits, **{cap_field: SOL_INPUT}),
    )
    build_unsigned_pumpswap_transaction(build_request)
    rejection(
        replace(
            build_request, intent=replace(build_request.intent, amount_in=SOL_INPUT + 1)
        ),
        "side-specific cap",
    )
    rejection(
        replace(build_request, limits=replace(build_request.limits, **{cap_field: 0})),
        "side-specific cap",
    )
    other = "max_sell_raw_amount" if side == "buy" else "max_buy_lamports"
    build_unsigned_pumpswap_transaction(
        replace(build_request, limits=replace(build_request.limits, **{other: 0}))
    )


def test_sell_accepts_u64_boundary_and_zero_compute_fee_cap(build_request):
    build_request = replace(
        build_request,
        intent=replace(
            build_request.intent,
            side="sell",
            amount_in=U64_MAX,
            minimum_amount_out=U64_MAX,
        ),
        limits=BuildLimits(0, U64_MAX, 0),
    )
    build_unsigned_pumpswap_transaction(build_request)


@pytest.mark.parametrize(
    "field,value",
    [
        ("compute_unit_limit", 0),
        ("compute_unit_limit", 1_400_001),
        ("compute_unit_limit", True),
        ("compute_unit_limit", 1.0),
        ("compute_unit_limit", -1),
        ("compute_unit_limit", U64_MAX + 1),
        ("compute_unit_price_micro_lamports", False),
        ("compute_unit_price_micro_lamports", 1.0),
        ("compute_unit_price_micro_lamports", -1),
        ("compute_unit_price_micro_lamports", U64_MAX + 1),
        ("last_valid_block_height", 0),
        ("last_valid_block_height", -1),
        ("last_valid_block_height", True),
        ("last_valid_block_height", 1.0),
        ("last_valid_block_height", "123"),
        ("last_valid_block_height", None),
        ("last_valid_block_height", U64_MAX + 1),
        ("unwrap_sol", 0),
        ("unwrap_sol", 1),
        ("unwrap_sol", "false"),
        ("unwrap_sol", None),
    ],
)
def test_invalid_compute_expiry_and_cleanup_policy(build_request, field, value):
    rejection(replace(build_request, **{field: value}))


@pytest.mark.parametrize(
    "blockhash",
    ["", "not-a-blockhash", "0" * 32, str(Hash.default()), None, 1, bytes(32)],
)
def test_invalid_or_zero_recent_blockhash(build_request, blockhash):
    rejection(replace(build_request, recent_blockhash=blockhash), "blockhash")


@pytest.mark.parametrize("side", ["BUY", "Sell", "swap", "", None, True])
def test_unsupported_side(build_request, side):
    rejection(
        replace(build_request, intent=replace(build_request.intent, side=side)),
        "Only buy and sell",
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("owner_program", str(SYSTEM)),
        ("quote_mint", str(SYSTEM)),
        ("base_token_program", "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"),
        ("quote_token_program", "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"),
        ("is_cashback_coin", True),
        ("is_mayhem_mode", True),
        ("is_cashback_coin", None),
        ("is_mayhem_mode", 0),
        ("is_cashback_coin", "false"),
        ("is_mayhem_mode", "false"),
        ("pool_address", "malformed"),
        ("base_mint", None),
        ("owner_program", None),
        ("quote_mint", "malformed"),
        ("base_token_program", 1),
        ("quote_token_program", "malformed"),
    ],
)
def test_unsupported_or_invalid_metadata(build_request, field, value):
    rejection(
        replace(
            build_request, metadata=replace(build_request.metadata, **{field: value})
        )
    )


def test_mismatched_mint_sol_sol_and_aliased_pool_are_rejected(build_request):
    rejection(
        replace(
            build_request,
            intent=replace(build_request.intent, mint=str(Pubkey.new_unique())),
        ),
        "differs from trade intent",
    )
    rejection(
        replace(build_request, intent=replace(build_request.intent, mint="bad")),
        "base mint",
    )
    rejection(
        replace(
            build_request,
            metadata=replace(build_request.metadata, base_mint=str(WSOL)),
            intent=replace(build_request.intent, mint=str(WSOL)),
        ),
        "SOL/SOL",
    )
    for alias in (build_request.metadata.base_mint, str(WSOL), str(PROGRAM)):
        rejection(
            replace(
                build_request,
                metadata=replace(build_request.metadata, pool_address=alias),
            ),
            "distinct",
        )


@pytest.mark.parametrize("public_key", [None, 0, "", "malformed", "0" * 32])
def test_invalid_wallet_public_key(build_request, public_key):
    rejection(replace(build_request, user_public_key=public_key), "public key")


def test_offcurve_wallet_and_route_account_aliases_are_rejected(build_request, wallet):
    offcurve = Pubkey.find_program_address([b"not-a-wallet"], PROGRAM)[0]
    assert not offcurve.is_on_curve()
    rejection(replace(build_request, user_public_key=str(offcurve)), "on-curve wallet")
    for alias in ("base_mint", "pool_address"):
        metadata = replace(build_request.metadata, **{alias: str(wallet.pubkey())})
        intent = replace(build_request.intent, mint=metadata.base_mint)
        rejection(
            replace(build_request, metadata=metadata, intent=intent), "cannot alias"
        )
    for public_key in (str(PROGRAM), str(WSOL)):
        rejection(replace(build_request, user_public_key=public_key))


@pytest.mark.parametrize("index", range(8))
def test_all_eight_pinned_recipients_use_their_wsol_ata_only(build_request, idl, index):
    recipient = idl["buyback_fee_recipients"][index]
    build_request = replace(build_request, buyback_recipient=recipient)
    instruction = build_swap_instruction(build_request)
    accounts = definition(idl, "buy")["accounts"]
    position = next(
        index
        for index, account in enumerate(accounts)
        if account["name"] == "buyback_fee_recipient"
    )
    expected = ata(Pubkey.from_string(recipient), WSOL)
    assert instruction.accounts[position].pubkey == expected
    assert instruction.accounts[position].is_writable
    assert not instruction.accounts[position].is_signer
    _, message = decoded(build_unsigned_pumpswap_transaction(build_request))
    assert expected in message.account_keys
    assert message.header.num_required_signatures == 1
    assert (
        len(
            [
                item
                for item in message.instructions
                if program_of(message, item) == ASSOCIATED
            ]
        )
        == 2
    )


@pytest.mark.parametrize("recipient", [None, 0, [], "", "malformed", str(SYSTEM)])
def test_unsupported_and_malformed_recipients_fail_closed(build_request, recipient):
    rejection(
        replace(build_request, buyback_recipient=recipient), "pinned recipient set"
    )


def test_unpinned_valid_recipient_is_rejected(build_request, wallet):
    rejection(
        replace(build_request, buyback_recipient=str(wallet.pubkey())),
        "pinned recipient set",
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("metadata", None),
        ("intent", None),
        ("limits", None),
        ("intent", {}),
        ("limits", {}),
    ],
)
def test_explicit_typed_envelope_required(build_request, field, value):
    rejection(replace(build_request, **{field: value}))


@pytest.mark.parametrize("value", [None, {}, b"arbitrary-wire-bytes", "request"])
def test_builder_rejects_non_request_inputs(value):
    rejection(value, "explicit PumpSwapBuildRequest")


def test_signer_requires_matching_local_keypair_and_explicit_expected_request(
    build_request, wallet
):
    built = build_unsigned_pumpswap_transaction(build_request)
    with pytest.raises(PumpSwapBuildError, match="Signing wallet differs"):
        sign_pumpswap_transaction(built, Keypair(), expected_request=build_request)
    for non_keypair in (
        None,
        wallet.pubkey(),
        b"not-a-private-key",
        "not-a-private-key",
    ):
        with pytest.raises(PumpSwapBuildError, match="explicit local Keypair"):
            sign_pumpswap_transaction(
                built, non_keypair, expected_request=build_request
            )
    with pytest.raises(TypeError, match="expected_request"):
        sign_pumpswap_transaction(built, wallet)
    with pytest.raises(PumpSwapBuildError, match="explicit PumpSwapBuildRequest"):
        sign_pumpswap_transaction(built, wallet, expected_request=None)
    for raw in (built.transaction_bytes, b"garbage", None, {}):
        with pytest.raises(PumpSwapBuildError, match="Only a built PumpSwap"):
            sign_pumpswap_transaction(raw, wallet, expected_request=build_request)


@pytest.mark.parametrize(
    "change",
    [
        "input",
        "output",
        "account",
        "cleanup",
        "blockhash",
        "expiry",
        "compute_limit",
        "compute_price",
        "limits",
        "recipient",
        "side",
    ],
)
def test_changed_build_request_or_wire_rejected_against_independent_retained_intent(
    build_request, wallet, change
):
    retained = replace(
        build_request,
        intent=replace(build_request.intent),
        metadata=replace(build_request.metadata),
        limits=replace(build_request.limits),
    )
    built = build_unsigned_pumpswap_transaction(build_request)
    changes = {
        "input": {"intent": replace(build_request.intent, amount_in=SOL_INPUT + 1)},
        "output": {"intent": replace(build_request.intent, minimum_amount_out=43)},
        "account": {
            "metadata": replace(
                build_request.metadata, pool_address=str(Pubkey.new_unique())
            )
        },
        "cleanup": {"unwrap_sol": True},
        "blockhash": {"recent_blockhash": str(Hash.new_unique())},
        "expiry": {
            "last_valid_block_height": build_request.last_valid_block_height + 1
        },
        "compute_limit": {"compute_unit_limit": 400_001},
        "compute_price": {"compute_unit_price_micro_lamports": 1},
        "limits": {
            "limits": replace(build_request.limits, max_buy_lamports=30_000_000)
        },
        "recipient": {"buyback_recipient": protocol.BUYBACK_FEE_RECIPIENTS[1]},
        "side": {"intent": replace(build_request.intent, side="sell")},
    }
    changed = replace(build_request, **changes[change])
    other = build_unsigned_pumpswap_transaction(changed)
    # Even changed policy fields with identical wire (expiry/limits) must fail.
    for tampered in (
        replace(built, request=changed),
        replace(built, transaction_bytes=other.transaction_bytes),
        other,
    ):
        if tampered == built:
            continue  # No wire change is possible for off-wire expiry/caps.
        with pytest.raises(PumpSwapBuildError, match="retained expected request"):
            sign_pumpswap_transaction(tampered, wallet, expected_request=retained)
    with pytest.raises(PumpSwapBuildError, match="retained expected request"):
        sign_pumpswap_transaction(built, wallet, expected_request=changed)


@pytest.mark.parametrize(
    "mutation",
    [
        "truncate",
        "garbage",
        "signature",
        "swap_account",
        "input",
        "output",
        "extra_swap",
        "close_base",
        "blockhash",
        "compute_price",
    ],
)
def test_raw_wire_tampering_is_rejected_before_signing(build_request, wallet, mutation):
    build_request = replace(build_request, unwrap_sol=True)
    built = build_unsigned_pumpswap_transaction(build_request)
    transaction, message = decoded(built)
    instructions = list(message.instructions)
    keys = list(message.account_keys)
    blockhash = message.recent_blockhash
    if mutation == "truncate":
        wire = built.transaction_bytes[:-1]
    elif mutation == "garbage":
        wire = b"arbitrary provider bytes"
    elif mutation == "signature":
        wire = built.transaction_bytes[:1] + b"\x01" + built.transaction_bytes[2:]
    else:
        swap_index = next(
            index
            for index, item in enumerate(instructions)
            if program_of(message, item) == PROGRAM
        )
        swap = instructions[swap_index]
        if mutation == "swap_account":
            accounts = bytearray(swap.accounts)
            accounts[0] = accounts[3]
            instructions[swap_index] = CompiledInstruction(
                swap.program_id_index, swap.data, bytes(accounts)
            )
        elif mutation in ("input", "output"):
            offset = 8 if mutation == "input" else 16
            data = bytearray(swap.data)
            data[offset] ^= 1
            instructions[swap_index] = CompiledInstruction(
                swap.program_id_index, bytes(data), swap.accounts
            )
        elif mutation == "extra_swap":
            instructions.insert(swap_index + 1, swap)
        elif mutation == "close_base":
            close = instructions[-1]
            accounts = bytearray(close.accounts)
            accounts[0] = instructions[2].accounts[1]
            instructions[-1] = CompiledInstruction(
                close.program_id_index, close.data, bytes(accounts)
            )
        elif mutation == "blockhash":
            blockhash = Hash.new_unique()
        elif mutation == "compute_price":
            original = instructions[1]
            instructions[1] = CompiledInstruction(
                original.program_id_index,
                b"\x03" + struct.pack("<Q", 1),
                original.accounts,
            )
        altered = MessageV0(
            message.header, keys, blockhash, instructions, message.address_table_lookups
        )
        wire = bytes(VersionedTransaction.populate(altered, transaction.signatures))
    assert wire != built.transaction_bytes
    with pytest.raises(PumpSwapBuildError, match="retained expected request"):
        sign_pumpswap_transaction(
            replace(built, transaction_bytes=wire),
            wallet,
            expected_request=build_request,
        )


def test_unsigned_and_signed_repr_hide_transaction_wire(build_request, wallet):
    built = build_unsigned_pumpswap_transaction(build_request)
    signed = sign_pumpswap_transaction(built, wallet, expected_request=build_request)
    for envelope in (built, signed):
        representation = repr(envelope)
        assert "transaction_bytes" not in representation
        assert repr(envelope.transaction_bytes) not in representation
        assert "request=" in representation
    assert signed.signature in repr(signed)


def test_import_build_and_sign_are_independent_of_settings_env_rpc_and_database(
    build_request, wallet, monkeypatch
):
    # Prepare dependencies before guarding imports. No inherited keys or settings
    # are inspected, and these guards cover both a fresh import and execution.
    from solana.rpc.api import Client

    from bot import config

    module_name = "_offline_pumpswap_builder_test"
    spec = importlib.util.spec_from_file_location(module_name, builder.__file__)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, module_name, module)
    original_import = builtins.__import__

    def forbidden(*args, **kwargs):
        raise AssertionError(
            "Builder must not read keys/settings/files or use RPC/network/database"
        )

    def guarded_import(name, *args, **kwargs):
        if name.startswith(
            (
                "bot.config",
                "bot.storage",
                "bot.trader",
                "bot.db",
                "requests",
                "solana.rpc",
                "sqlite3",
            )
        ):
            forbidden()
        return original_import(name, *args, **kwargs)

    class ForbiddenEnvironment(dict):
        __getitem__ = get = __iter__ = __contains__ = forbidden

    # Restore process-global guards before pytest's verbose/colored reporter runs.
    # A fixture-wide replacement of os.environ also blocks pytest's own reads.
    with monkeypatch.context() as guard:
        guard.setattr(config, "get_settings", forbidden)
        guard.setattr(os, "getenv", forbidden)
        guard.setattr(os, "environ", ForbiddenEnvironment())
        guard.setattr(sqlite3, "connect", forbidden)
        guard.setattr(requests.sessions.Session, "request", forbidden)
        guard.setattr(socket.socket, "connect", forbidden)
        guard.setattr(socket.socket, "connect_ex", forbidden)
        guard.setattr(Client, "__init__", forbidden)
        guard.setattr(builtins, "open", forbidden)
        guard.setattr(builtins, "__import__", guarded_import)
        spec.loader.exec_module(module)
        local_request = module.PumpSwapBuildRequest(
            metadata=build_request.metadata,
            user_public_key=build_request.user_public_key,
            intent=module.SwapIntent("buy", build_request.intent.mint, SOL_INPUT, 42),
            recent_blockhash=build_request.recent_blockhash,
            last_valid_block_height=build_request.last_valid_block_height,
            limits=module.BuildLimits(20_000_000, 1_000_000_000, 0),
        )
        module.build_swap_instruction(local_request)
        built = module.build_unsigned_pumpswap_transaction(local_request)
        signed = module.sign_pumpswap_transaction(
            built, wallet, expected_request=replace(local_request)
        )
    assert VersionedTransaction.from_bytes(
        signed.transaction_bytes
    ).verify_with_results() == [True]
