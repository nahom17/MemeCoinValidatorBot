"""Step-1 contract tests only: synthetic metadata, no pool proof or swaps.

A successful selection proves compatibility of caller-supplied metadata, not
on-chain ownership, pool existence, liquidity, account evidence or execution.
"""
import socket
from dataclasses import FrozenInstanceError, asdict, fields, replace

import pytest
import requests
from solders.pubkey import Pubkey

from bot import pumpswap_route as route

TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
PUBLIC_KEY_FIELDS = (
    "pool_address", "owner_program", "base_mint", "quote_mint",
    "base_token_program", "quote_token_program", "expected_base_mint",
)


@pytest.fixture
def metadata():
    """Unfunded synthetic identifiers, not a real or verified pool fixture."""
    return route.PoolRouteMetadata(
        pool_address=str(Pubkey.new_unique()),
        owner_program="pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA",
        base_mint=str(Pubkey.new_unique()),
        quote_mint="So11111111111111111111111111111111111111112",
        base_token_program="TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
        quote_token_program="TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
        is_cashback_coin=False,
        is_mayhem_mode=False,
    )


def test_supported_metadata_selects_stable_mainnet_route(metadata):
    original = asdict(metadata)
    selected = route.select_pumpswap_route(metadata, metadata.base_mint)

    assert isinstance(selected, route.SelectedPumpSwapRoute)
    assert asdict(selected) == {
        "pool_address": metadata.pool_address,
        "base_mint": metadata.base_mint,
        "route_id": "pumpswap-sol-spl-v2",
        "cluster": "mainnet-beta",
        "program_id": "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA",
        "quote_mint": "So11111111111111111111111111111111111111112",
        "base_token_program": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
        "quote_token_program": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
    }
    assert asdict(metadata) == original
    assert selected == route.select_pumpswap_route(
        metadata, metadata.base_mint, cluster="mainnet-beta"
    )
    assert hash(selected) == hash(route.select_pumpswap_route(metadata, metadata.base_mint))


def test_route_constants_are_fixed():
    assert route.SUPPORTED_CLUSTER == "mainnet-beta"
    assert route.ROUTE_ID == "pumpswap-sol-spl-v2"
    assert route.PUMP_SWAP_PROGRAM_ID == "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
    assert route.WRAPPED_SOL_MINT == "So11111111111111111111111111111111111111112"
    assert route.SPL_TOKEN_PROGRAM_ID == "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"


def test_swap_account_declaration_has_exact_ordered_seventeen_names():
    assert route.SWAP_ACCOUNT_NAMES == (
        "pool", "user", "global_config", "base_mint", "quote_mint",
        "user_base_token_account", "user_quote_token_account",
        "pool_base_token_account", "pool_quote_token_account",
        "base_token_program", "quote_token_program", "system_program",
        "user_volume_accumulator", "fee_config", "buyback_fee_recipient",
        "event_authority", "program",
    )
    assert isinstance(route.SWAP_ACCOUNT_NAMES, tuple)
    assert len(route.SWAP_ACCOUNT_NAMES) == len(set(route.SWAP_ACCOUNT_NAMES)) == 17


def test_fixed_route_policy_declarations_do_not_enable_routing_features():
    # Declarations only; later transaction validation must actually enforce these.
    assert type(route.MAX_SWAPS_PER_TRANSACTION) is int
    assert route.MAX_SWAPS_PER_TRANSACTION == 1
    assert route.ALLOW_AUTO_ROUTING is False
    assert route.ALLOW_ADDRESS_LOOKUP_TABLES is False
    assert route.ALLOW_REMAINING_ACCOUNTS is False


@pytest.mark.parametrize("side,instruction,arguments", [
    ("buy", "buy_exact_quote_in_v2", ("spendable_quote_in", "min_base_amount_out")),
    ("sell", "sell_v2", ("base_amount_in", "min_quote_amount_out")),
])
def test_instruction_and_argument_names_are_exact(metadata, side, instruction, arguments):
    selected = route.select_pumpswap_route(metadata, metadata.base_mint)
    assert route.instruction_for_side(side) == instruction
    assert selected.instruction_for(side) == instruction
    if side == "buy":
        assert route.BUY_INSTRUCTION == instruction
        assert route.BUY_ARGUMENTS == arguments
        assert isinstance(route.BUY_ARGUMENTS, tuple)
    else:
        assert route.SELL_INSTRUCTION == instruction
        assert route.SELL_ARGUMENTS == arguments
        assert isinstance(route.SELL_ARGUMENTS, tuple)


@pytest.mark.parametrize("side", ["swap", "auto", "Buy", "SELL", "", " buy ", None, 0, True, [], {}])
def test_invalid_side_is_rejected_by_both_interfaces(metadata, side):
    selected = route.select_pumpswap_route(metadata, metadata.base_mint)
    for choose in (route.instruction_for_side, selected.instruction_for):
        with pytest.raises(route.UnsupportedPumpSwapRoute, match="Only buy and sell"):
            choose(side)


@pytest.mark.parametrize("field_name", [field.name for field in fields(route.PoolRouteMetadata)])
def test_metadata_is_immutable(metadata, field_name):
    with pytest.raises(FrozenInstanceError):
        setattr(metadata, field_name, None)
    with pytest.raises(FrozenInstanceError):
        delattr(metadata, field_name)


@pytest.mark.parametrize("field_name", [field.name for field in fields(route.SelectedPumpSwapRoute)])
def test_selected_route_is_immutable(metadata, field_name):
    selected = route.select_pumpswap_route(metadata, metadata.base_mint)
    with pytest.raises(FrozenInstanceError):
        setattr(selected, field_name, None)
    with pytest.raises(FrozenInstanceError):
        delattr(selected, field_name)


@pytest.mark.parametrize("field_name", [
    "route_id", "cluster", "program_id", "quote_mint",
    "base_token_program", "quote_token_program",
])
def test_selected_route_constructor_cannot_override_fixed_fields(metadata, field_name):
    with pytest.raises(TypeError):
        route.SelectedPumpSwapRoute(
            metadata.pool_address, metadata.base_mint, **{field_name: "override"}
        )


def test_wrong_pool_owner_program_is_rejected(metadata):
    unsupported = replace(metadata, owner_program=str(Pubkey.new_unique()))
    with pytest.raises(route.UnsupportedPumpSwapRoute, match="Pool owner must be the PumpSwap program"):
        route.select_pumpswap_route(unsupported, metadata.base_mint)


def test_wrong_base_mint_is_rejected(metadata):
    with pytest.raises(route.UnsupportedPumpSwapRoute, match="differs from trade intent"):
        route.select_pumpswap_route(metadata, str(Pubkey.new_unique()))


def test_non_wsol_quote_is_rejected(metadata):
    unsupported = replace(metadata, quote_mint=str(Pubkey.new_unique()))
    with pytest.raises(route.UnsupportedPumpSwapRoute, match="wrapped-SOL-quoted"):
        route.select_pumpswap_route(unsupported, metadata.base_mint)


@pytest.mark.parametrize("field_name", ["base_token_program", "quote_token_program"])
@pytest.mark.parametrize("token_program", [TOKEN_2022_PROGRAM, str(Pubkey.new_unique())])
def test_non_ordinary_spl_token_program_is_rejected(metadata, field_name, token_program):
    unsupported = replace(metadata, **{field_name: token_program})
    with pytest.raises(route.UnsupportedPumpSwapRoute, match="ordinary SPL token programs"):
        route.select_pumpswap_route(unsupported, metadata.base_mint)


@pytest.mark.parametrize("changes,message", [
    ({"is_cashback_coin": True}, "Cashback pools"),
    ({"is_mayhem_mode": True}, "Mayhem pools"),
    ({"is_cashback_coin": True, "is_mayhem_mode": True}, "Cashback pools"),
])
def test_cashback_and_mayhem_pools_are_rejected(metadata, changes, message):
    with pytest.raises(route.UnsupportedPumpSwapRoute, match=message):
        route.select_pumpswap_route(replace(metadata, **changes), metadata.base_mint)


@pytest.mark.parametrize("field_name", ["is_cashback_coin", "is_mayhem_mode"])
@pytest.mark.parametrize("flag", [None, "false", "False", "true", "", 0, 1, -1, 0.0, [], {}])
def test_flags_must_be_explicit_booleans_without_coercion(metadata, field_name, flag):
    unsupported = replace(metadata, **{field_name: flag})
    with pytest.raises(route.UnsupportedPumpSwapRoute, match=f"{field_name} must be an explicit boolean"):
        route.select_pumpswap_route(unsupported, metadata.base_mint)


@pytest.mark.parametrize("field_name", ["is_cashback_coin", "is_mayhem_mode"])
def test_metadata_requires_both_flags_without_defaults(metadata, field_name):
    inputs = asdict(metadata)
    del inputs[field_name]
    with pytest.raises(TypeError, match=field_name):
        route.PoolRouteMetadata(**inputs)


@pytest.mark.parametrize("field_name", PUBLIC_KEY_FIELDS)
@pytest.mark.parametrize("bad_key", [
    pytest.param("", id="empty-string"),
    pytest.param("not-a-public-key", id="malformed-string"),
    pytest.param("0" * 44, id="non-base58-string"),
    pytest.param("1" * 31, id="short-decoded-key"),
    pytest.param("1" * 33, id="long-decoded-key"),
    pytest.param(" So11111111111111111111111111111111111111112 ", id="whitespace"),
    pytest.param(None, id="none"),
    pytest.param(True, id="boolean"),
    pytest.param(123, id="integer"),
    pytest.param(b"So11111111111111111111111111111111111111112", id="bytes"),
    pytest.param(Pubkey.new_unique(), id="pubkey-object-not-string"),
    pytest.param([], id="list"),
    pytest.param({}, id="dict"),
])
def test_invalid_public_key_strings_and_types_fail_closed(metadata, field_name, bad_key):
    expected = metadata.base_mint
    candidate = metadata
    if field_name == "expected_base_mint":
        expected = bad_key
        error_name = "expected base mint"
    else:
        candidate = replace(metadata, **{field_name: bad_key})
        error_name = field_name
    with pytest.raises(route.UnsupportedPumpSwapRoute, match=error_name):
        route.select_pumpswap_route(candidate, expected)


@pytest.mark.parametrize("invalid_metadata", [None, {}, [], "pool", 1, True, object()])
def test_metadata_must_have_the_explicit_dataclass_type(metadata, invalid_metadata):
    with pytest.raises(route.UnsupportedPumpSwapRoute, match="Explicit pool route metadata"):
        route.select_pumpswap_route(invalid_metadata, metadata.base_mint)


def test_dictionary_with_all_metadata_fields_is_not_accepted(metadata):
    with pytest.raises(route.UnsupportedPumpSwapRoute, match="Explicit pool route metadata"):
        route.select_pumpswap_route(asdict(metadata), metadata.base_mint)


@pytest.mark.parametrize("cluster", ["devnet", "testnet", "mainnet", "MAINNET-BETA", "", None, 1, True, [], {}])
def test_other_clusters_and_cluster_types_are_rejected(metadata, cluster):
    with pytest.raises(route.UnsupportedPumpSwapRoute, match="mainnet-beta only"):
        route.select_pumpswap_route(metadata, metadata.base_mint, cluster=cluster)


def test_sol_sol_pool_is_not_a_memecoin_route(metadata):
    unsupported = replace(metadata, base_mint=route.WRAPPED_SOL_MINT)
    with pytest.raises(route.UnsupportedPumpSwapRoute, match="SOL/SOL pool"):
        route.select_pumpswap_route(unsupported, route.WRAPPED_SOL_MINT)


@pytest.mark.parametrize("alias_field", ["base_mint", "quote_mint", "owner_program"])
def test_pool_address_cannot_alias_a_mint_or_pumpswap_program(metadata, alias_field):
    unsupported = replace(metadata, pool_address=getattr(metadata, alias_field))
    with pytest.raises(route.UnsupportedPumpSwapRoute, match="distinct from mints and program"):
        route.select_pumpswap_route(unsupported, metadata.base_mint)


def test_selection_is_independent_of_runtime_settings_wallet_and_network(metadata, monkeypatch):
    import solders.keypair

    from bot import config, trader

    def forbidden(*args, **kwargs):
        raise AssertionError("Pure route selection must not access settings, wallets or network")

    # Invalid runtime configuration must not matter to this pure helper.
    monkeypatch.setenv("TRADING_MODE", "not-a-valid-mode")
    monkeypatch.setenv("ENABLE_LIVE_TRADING", "not-a-boolean")
    monkeypatch.setenv("PRIVATE_KEY", "not-a-wallet")
    monkeypatch.setenv("ALLOWED_PROGRAM_IDS", "not-a-public-key")
    monkeypatch.setattr(config, "Settings", forbidden)
    monkeypatch.setattr(config, "get_settings", forbidden)
    monkeypatch.setattr(config, "load_dotenv", forbidden)
    monkeypatch.setattr(trader, "get_settings", forbidden)
    monkeypatch.setattr(trader, "_live_settings", forbidden)
    monkeypatch.setattr(trader, "_rpc", forbidden)
    monkeypatch.setattr(solders.keypair, "Keypair", forbidden)
    monkeypatch.setattr(trader, "Keypair", forbidden)
    # Also guard imported aliases if a future edit introduces them here.
    for name in ("Settings", "get_settings", "Keypair", "_rpc", "_live_settings"):
        monkeypatch.setattr(route, name, forbidden, raising=False)
    monkeypatch.setattr(requests, "get", forbidden)
    monkeypatch.setattr(requests, "post", forbidden)
    monkeypatch.setattr(requests.sessions.Session, "request", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)

    selected = route.select_pumpswap_route(metadata, metadata.base_mint)
    assert selected.pool_address == metadata.pool_address
    assert selected.base_mint == metadata.base_mint
    assert selected.cluster == "mainnet-beta"
    assert selected.instruction_for("buy") == "buy_exact_quote_in_v2"
    assert selected.instruction_for("sell") == "sell_v2"


@pytest.mark.parametrize("data", [b"", b"\x01", b"synthetic-not-a-swap"])
def test_allowlisting_pumpswap_does_not_enable_live_custom_program_swaps(metadata, data):
    from bot import trader

    selected = route.select_pumpswap_route(metadata, metadata.base_mint)
    allowed = {trader.TOKEN_PROGRAM, trader.SYSTEM_PROGRAM}
    with pytest.raises(trader.TradeError, match="outside the explicit allowlist"):
        trader._check_instruction(selected.program_id, data, allowed)

    allowed.add(selected.program_id)
    # No executable instruction or transaction is built. Even trusted custom
    # program IDs still lack the trader's required economic decoder in step 1.
    with pytest.raises(trader.TradeError, match="custom program has no economic decoder"):
        trader._check_instruction(selected.program_id, data, allowed)
