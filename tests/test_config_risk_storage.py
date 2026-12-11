from dataclasses import replace
import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from solders.keypair import Keypair

from bot.config import Settings, get_settings
from bot import storage, risk, price_tracker
from bot.price_tracker import PriceQuote, SOL_MINT

MINT = str(Keypair().pubkey())
PAIR = str(Keypair().pubkey())


def test_paper_defaults_do_not_require_key():
    settings = get_settings()
    assert settings.mode == "paper"
    assert settings.enable_live_trading is False
    assert settings.private_key == ""


@pytest.mark.parametrize("changes", [
    {"mode": "typo"}, {"buy_amount_sol": float("nan")},
    {"buy_amount_sol": -1}, {"max_trade_sol": 0.001},
    {"priority_fee_sol": 0.01}, {"stop_loss_pct": 1},
    {"slippage_pct": 100}, {"quote_max_age": 0},
])
def test_invalid_settings_rejected(changes):
    with pytest.raises(ValueError):
        replace(Settings(), **changes)


def test_live_requires_both_gates_and_program_allowlist():
    with pytest.raises(ValueError):
        replace(Settings(), mode="live").validate_live()
    with pytest.raises(ValueError):
        replace(Settings(), mode="live", enable_live_trading=True, private_key=str(Keypair())).validate_live()


def test_repository_dotenv_is_explicit(monkeypatch):
    from bot import config
    load = Mock()
    monkeypatch.setattr(config, "load_dotenv", load)
    config.get_settings.cache_clear()
    config.get_settings()
    load.assert_called_once_with(config.ROOT / ".env", override=False)


def test_reservation_prevents_duplicate_buy():
    first = storage.reserve_position({"mint": MINT, "symbol": "TEST"}, "paper")
    assert first["status"] == "reserved"
    assert storage.reserve_position({"mint": MINT}, "paper") is None
    assert len(storage.list_positions()) == 1


def test_capacity_is_transactional(monkeypatch):
    settings = replace(get_settings(), max_open_positions=1)
    monkeypatch.setattr(storage, "get_settings", lambda: settings)
    assert storage.reserve_position({"mint": MINT}, "paper")
    assert storage.reserve_position({"mint": str(Keypair().pubkey())}, "paper") is None


def test_uncertain_submission_blocks_new_exposure():
    storage.reserve_position({"mint": MINT}, "paper")
    storage.update_position(MINT, status="submitted", signature="pending", pending_side="buy")
    assert storage.reserve_position({"mint": str(Keypair().pubkey())}, "paper") is None


def test_stored_position_survives_new_reads():
    storage.reserve_position({"mint": MINT}, "paper")
    storage.update_position(MINT, status="active", quantity=10, cost_sol=0.01)
    assert storage.get_position(MINT)["quantity"] == 10
    assert storage.list_positions("paper")[0]["cost_sol"] == 0.01


def test_daily_realized_loss_blocks_buys(monkeypatch):
    settings = replace(get_settings(), max_daily_loss_sol=0.001)
    monkeypatch.setattr(storage, "get_settings", lambda: settings)
    storage.reserve_position({"mint": MINT}, "paper")
    storage.update_position(MINT, status="closed", pnl_sol=-0.002)
    assert storage.reserve_position({"mint": str(Keypair().pubkey())}, "paper") is None


def test_webhook_queue_claim_finish_and_lease():
    event_id = storage.enqueue_event({"mint": MINT, "received_at": 1})
    events = storage.claim_events()
    assert events[0]["id"] == event_id
    assert events[0]["token"]["received_at"] > 1
    assert storage.claim_events() == []
    storage.finish_event(event_id)
    assert storage.claim_events() == []


def test_expired_webhook_lease_recovers():
    storage.enqueue_event({"mint": MINT})
    first = storage.claim_events(lease_seconds=-1)
    second = storage.claim_events()
    assert first[0]["id"] == second[0]["id"]


def test_nan_event_is_not_persisted():
    with pytest.raises(ValueError):
        storage.enqueue_event({"mint": MINT, "price": float("nan")})


def response(data):
    return SimpleNamespace(raise_for_status=lambda: None, json=lambda: data)


def pair(price="0.001", quote_mint=SOL_MINT):
    return {"chainId": "solana", "baseToken": {"address": MINT},
            "quoteToken": {"address": quote_mint}, "priceNative": price,
            "liquidity": {"quote": 5}, "pairAddress": PAIR}


def test_market_quote_is_sol_not_usdc(monkeypatch):
    monkeypatch.setattr(price_tracker.requests, "get", lambda *a, **k: response([pair(quote_mint=str(Keypair().pubkey())), pair()]))
    quote = price_tracker.fetch_quote({"mint": MINT}, allow_event=False)
    assert quote.price_sol == pytest.approx(0.001)
    assert quote.liquidity_sol == 5
    assert quote.source == "dexscreener"


def test_usdc_only_pair_is_rejected(monkeypatch):
    monkeypatch.setattr(price_tracker.requests, "get", lambda *a, **k: response([pair(quote_mint=str(Keypair().pubkey()))]))
    assert price_tracker.fetch_quote({"mint": MINT}, allow_event=False) is None


def test_launch_reserves_are_paper_only(monkeypatch):
    token = {"mint": MINT, "vSolInBondingCurve": 30, "vTokensInBondingCurve": 1000,
             "received_at": time.time()}
    quote = price_tracker.fetch_quote(token)
    assert quote.source == "paper-virtual-reserve-estimate"
    assert quote.liquidity_sol == 0
    settings = replace(get_settings(), mode="live")
    monkeypatch.setattr(price_tracker, "get_settings", lambda: settings)
    monkeypatch.setattr(price_tracker.requests, "get", lambda *a, **k: response([]))
    assert price_tracker.fetch_quote(token) is None


def test_stale_launch_estimate_not_reused(monkeypatch):
    monkeypatch.setattr(price_tracker.requests, "get", lambda *a, **k: response([]))
    assert price_tracker.fetch_quote({"mint": MINT, "vSolInBondingCurve": 30,
                                    "vTokensInBondingCurve": 1000,
                                    "received_at": time.time() - 60}) is None


def test_quote_checks_future_and_stale_timestamp():
    assert not PriceQuote(MINT, 1, time.time() + 60).fresh()
    assert not PriceQuote(MINT, 1, time.time() - 60).fresh()


def mint_info(**changes):
    info = {"programOwner": risk.TOKEN_PROGRAM, "mintAuthority": None,
            "freezeAuthority": None, "isInitialized": True, "supply": "1000000000", "decimals": 6}
    info.update(changes)
    return info


def test_untrusted_metadata_not_used_as_chain_proof(monkeypatch):
    monkeypatch.setattr(risk, "get_token_metadata", lambda mint: {})
    assert not risk.is_token_safe({"mint": MINT, "metadata": {"burned": True}, "sol_raised": 2})


@pytest.mark.parametrize("change", [
    {"mintAuthority": MINT}, {"freezeAuthority": MINT},
    {"programOwner": MINT}, {"isInitialized": False}, {"supply": "0"},
])
def test_bad_mint_evidence_is_rejected(monkeypatch, change):
    monkeypatch.setattr(risk, "get_token_metadata", lambda mint: mint_info(**change))
    assert not risk.is_token_safe({"mint": MINT})


def test_missing_authority_fields_fail_closed(monkeypatch):
    info = mint_info()
    del info["freezeAuthority"]
    monkeypatch.setattr(risk, "get_token_metadata", lambda mint: info)
    assert not risk.is_token_safe({"mint": MINT})


def test_paper_estimate_never_claims_verified_liquidity(monkeypatch):
    monkeypatch.setattr(risk, "get_token_metadata", lambda mint: mint_info())
    monkeypatch.setattr(risk, "fetch_quote", lambda token: PriceQuote(MINT, 1, time.time(), source="paper-virtual-reserve-estimate"))
    assert risk.is_token_safe({"mint": MINT})


def test_blacklisted_creator_skipped(monkeypatch):
    settings = replace(get_settings(), blacklisted_creators=("bad",))
    monkeypatch.setattr(risk, "get_settings", lambda: settings)
    monkeypatch.setattr(risk, "get_token_metadata", lambda mint: mint_info())
    assert not risk.is_token_safe({"mint": MINT, "creator": "bad"})
