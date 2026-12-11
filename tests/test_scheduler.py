from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import threading
import time
from unittest.mock import Mock

import pytest
from solders.keypair import Keypair

from bot import scheduler, storage
from bot.config import get_settings
from bot.price_tracker import PriceQuote
from bot.trader import TradeResult, TradeError, TradePending

MINT = str(Keypair().pubkey())


@pytest.fixture
def workflow(monkeypatch):
    scheduler.trades.clear()
    monkeypatch.setattr(scheduler, "is_token_safe", lambda token: True)
    monkeypatch.setattr(scheduler, "fetch_quote", lambda token, **kw: PriceQuote(token["mint"], 0.001, time.time(), 5))
    monkeypatch.setattr(scheduler, "send_alert", lambda message: None)
    yield
    scheduler.trades.clear()


def result(side="buy", mint=MINT, mode="paper", **changes):
    values = dict(signature="paper-test", status="confirmed", side=side, mint=mint,
                  mode=mode, quantity=10, sol_amount=0.01, price=0.001)
    values.update(changes)
    return TradeResult(**values)


def token(mint=MINT):
    return {"mint": mint, "symbol": "TEST", "received_at": time.time()}


def test_confirmed_buy_persisted_even_without_postbuy_price(workflow, monkeypatch):
    quotes = Mock(return_value=PriceQuote(MINT, 0.001, time.time(), 5))
    monkeypatch.setattr(scheduler, "fetch_quote", quotes)
    monkeypatch.setattr(scheduler, "buy_token", lambda t, **kw: result())
    position = scheduler.handle_token_callback(token())
    assert position["status"] == "active"
    assert position["quantity"] == 10
    assert position["cost_sol"] == 0.01
    # Only the pre-buy quote is needed; execution data supplies the entry price.
    quotes.assert_called_once()


def test_signature_is_persisted_before_broadcast_callback_returns(workflow, monkeypatch):
    def buy(t, on_submit):
        on_submit("durable-signature")
        stored = storage.get_position(MINT)
        assert stored["status"] == "submitted"
        assert stored["signature"] == "durable-signature"
        return result(signature="durable-signature")
    monkeypatch.setattr(scheduler, "buy_token", buy)
    assert scheduler.handle_token_callback(token())["status"] == "active"


def test_duplicate_events_buy_once(workflow, monkeypatch):
    buy = Mock(return_value=result())
    monkeypatch.setattr(scheduler, "buy_token", buy)
    scheduler.handle_token_callback(token())
    scheduler.handle_token_callback(token())
    buy.assert_called_once()


def test_concurrent_events_reserve_one_purchase(workflow, monkeypatch):
    buy = Mock(return_value=result())
    monkeypatch.setattr(scheduler, "buy_token", buy)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: scheduler.handle_token_callback(token()), range(4)))
    buy.assert_called_once()


def test_definite_buy_failure_does_not_create_active_trade(workflow, monkeypatch):
    def buy(*args, **kwargs):
        raise TradeError("preflight rejected")
    monkeypatch.setattr(scheduler, "buy_token", buy)
    position = scheduler.handle_token_callback(token())
    assert position["status"] == "failed"
    assert MINT not in scheduler.trades


def test_unexpected_failure_after_submission_stays_unknown(workflow, monkeypatch):
    def buy(t, on_submit):
        on_submit("persisted")
        raise RuntimeError("unexpected crash")
    monkeypatch.setattr(scheduler, "buy_token", buy)
    position = scheduler.handle_token_callback(token())
    assert position["status"] == "unknown"
    assert position["signature"] == "persisted"
    assert storage.reserve_position(token(str(Keypair().pubkey())), "paper") is None


def test_pending_buy_cannot_be_rebought(workflow, monkeypatch):
    def buy(t, on_submit):
        on_submit("pending")
        raise TradePending("pending", "confirmation delayed")
    monkeypatch.setattr(scheduler, "buy_token", buy)
    position = scheduler.handle_token_callback(token())
    assert position["status"] == "submitted"
    assert scheduler.handle_token_callback(token()) is None


def test_alert_failure_does_not_lose_position(workflow, monkeypatch):
    monkeypatch.setattr(scheduler, "buy_token", lambda t, **kw: result())
    monkeypatch.setattr(scheduler, "send_alert", Mock(side_effect=RuntimeError("telegram offline")))
    assert scheduler.handle_token_callback(token())["status"] == "active"


def open_position(monkeypatch):
    monkeypatch.setattr(scheduler, "buy_token", lambda t, **kw: result())
    return scheduler.handle_token_callback(token())


def test_take_profit_sale_closes_only_after_confirmed_result(workflow, monkeypatch):
    position = open_position(monkeypatch)
    monkeypatch.setattr(scheduler, "fetch_quote", lambda t, **kw: PriceQuote(MINT, 0.003, time.time(), 5))
    monkeypatch.setattr(scheduler, "sell_token", lambda t, **kw: result("sell", price=0.003, sol_amount=0.029))
    scheduler._check_position(position)
    stored = storage.get_position(MINT)
    assert stored["status"] == "closed"
    assert stored["quantity"] == 0
    assert stored["pnl_sol"] == pytest.approx(0.029 - 0.01)


def test_failed_sale_keeps_holdings(workflow, monkeypatch):
    position = open_position(monkeypatch)
    monkeypatch.setattr(scheduler, "fetch_quote", lambda t, **kw: PriceQuote(MINT, 0.003, time.time(), 5))
    monkeypatch.setattr(scheduler, "sell_token", Mock(side_effect=TradeError("route unavailable")))
    scheduler._check_position(position)
    assert storage.get_position(MINT)["status"] == "active"
    assert storage.get_position(MINT)["quantity"] == 10


def test_partial_sale_needs_reconciliation_not_false_close(workflow, monkeypatch):
    position = open_position(monkeypatch)
    monkeypatch.setattr(scheduler, "fetch_quote", lambda t, **kw: PriceQuote(MINT, 0.003, time.time(), 5))
    monkeypatch.setattr(scheduler, "sell_token", lambda t, **kw: result("sell", quantity=5, price=0.003))
    scheduler._check_position(position)
    assert storage.get_position(MINT)["status"] == "unknown"
    assert storage.get_position(MINT)["quantity"] == 10


def test_price_outage_retains_position_without_reusing_launch_data(workflow, monkeypatch):
    position = open_position(monkeypatch)
    quotes = Mock(return_value=None)
    sell = Mock()
    monkeypatch.setattr(scheduler, "fetch_quote", quotes)
    monkeypatch.setattr(scheduler, "sell_token", sell)
    scheduler._check_position(position)
    quotes.assert_called_once()
    assert quotes.call_args.kwargs["allow_event"] is False
    sell.assert_not_called()
    assert storage.get_position(MINT)["status"] == "active"


def test_restart_restores_paper_holdings(workflow, monkeypatch):
    open_position(monkeypatch)
    scheduler.trades.clear()
    scheduler.restore_positions()
    assert scheduler.trades[MINT]["quantity"] == 10


def test_restart_reconciles_pending_signature(workflow, monkeypatch):
    storage.reserve_position(token(), "paper")
    storage.update_position(MINT, status="submitted", signature="pending", pending_side="buy")
    monkeypatch.setattr(scheduler, "reconcile_trade", lambda *a: result(signature="pending"))
    scheduler.restore_positions()
    assert storage.get_position(MINT)["status"] == "active"


def test_restart_before_submission_does_not_rebuy(workflow):
    storage.reserve_position(token(), "paper")
    scheduler.restore_positions()
    assert storage.get_position(MINT)["status"] == "failed"
    assert storage.reserve_position(token(), "paper") is None


def test_restart_different_wallet_fails(workflow):
    storage.reserve_position(token(), "other-wallet")
    with pytest.raises(ValueError, match="different wallet"):
        scheduler.restore_positions()


def test_stale_event_is_rejected_before_buy(workflow, monkeypatch):
    buy = Mock()
    monkeypatch.setattr(scheduler, "buy_token", buy)
    scheduler.handle_token_callback(dict(token(), received_at=time.time() - 60))
    buy.assert_not_called()


def test_stopped_scheduler_does_not_start_trades(workflow, monkeypatch):
    stop = threading.Event()
    stop.set()
    monkeypatch.setattr(scheduler, "restore_positions", lambda: None)
    scheduler.start_scheduler(stop)
    assert storage.list_positions() == []


def test_delayed_buy_and_monitor_cannot_resurrect_closed_holdings(workflow, monkeypatch):
    from concurrent.futures import TimeoutError
    journaled = threading.Event()
    release_buy = threading.Event()
    submitted_position = {}

    def delayed_buy(t, on_submit):
        on_submit("buy-signature")
        submitted_position.update(storage.get_position(MINT))
        journaled.set()
        assert release_buy.wait(2)
        return result(signature="buy-signature")

    monkeypatch.setattr(scheduler, "buy_token", delayed_buy)
    monkeypatch.setattr(scheduler, "fetch_quote", lambda t, **kw: PriceQuote(MINT, 0.003, time.time(), 5))
    monkeypatch.setattr(scheduler, "sell_token", lambda t, **kw: result("sell", signature="sell-signature", price=0.003, sol_amount=0.029))
    with ThreadPoolExecutor(max_workers=2) as pool:
        initial = pool.submit(scheduler.handle_token_callback, token())
        assert journaled.wait(2)
        monitor = pool.submit(scheduler._check_position, dict(submitted_position))
        try:
            # The monitor must share ownership with the initial buy.
            with pytest.raises(TimeoutError):
                monitor.result(timeout=0.03)
        finally:
            release_buy.set()
        initial.result(timeout=2)
        monitor.result(timeout=2)
    assert storage.get_position(MINT)["status"] == "closed"
    # Even an explicitly replayed old receipt cannot reset closed quantity.
    scheduler._apply_result(dict(submitted_position), result(signature="buy-signature"))
    stored = storage.get_position(MINT)
    assert stored["status"] == "closed"
    assert stored["quantity"] == 0
    assert stored["sell_signature"] == "sell-signature"


def test_repeated_buy_receipt_preserves_peak_and_price(workflow, monkeypatch):
    position = open_position(monkeypatch)
    storage.update_position(MINT, peak_price=0.002, current_price=0.0015)
    scheduler._apply_result(position, result())
    stored = storage.get_position(MINT)
    assert stored["peak_price"] == 0.002
    assert stored["current_price"] == 0.0015


def test_oversized_sale_is_not_reported_as_normal_profit(workflow, monkeypatch):
    position = open_position(monkeypatch)
    monkeypatch.setattr(scheduler, "fetch_quote", lambda t, **kw: PriceQuote(MINT, 0.003, time.time(), 5))
    monkeypatch.setattr(scheduler, "sell_token", lambda t, **kw: result("sell", quantity=20, price=0.003, sol_amount=0.02))
    scheduler._check_position(position)
    stored = storage.get_position(MINT)
    assert stored["status"] == "unknown"
    assert stored["quantity"] == 10
    assert "pnl_sol" not in stored


def test_stale_submission_callback_cannot_reopen_closed_position(workflow, monkeypatch):
    open_position(monkeypatch)
    storage.update_position(MINT, status="closed", quantity=0)
    with pytest.raises(ValueError, match="stale"):
        scheduler._on_submit(MINT, "buy")("late-signature")
    assert storage.get_position(MINT)["status"] == "closed"


def test_stale_failure_does_not_overwrite_closed_position(workflow, monkeypatch):
    open_position(monkeypatch)
    storage.update_position(MINT, status="closed", quantity=0)
    scheduler._execution_error(MINT, "buy", TradeError("late error"))
    assert storage.get_position(MINT)["status"] == "closed"
