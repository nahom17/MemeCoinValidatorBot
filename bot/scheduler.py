"""Position lifecycle owned by one supervised worker; never started by Gunicorn."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import logging
import math
import threading
import time

from solders.keypair import Keypair

from bot.config import get_settings
from bot import storage
from bot.alert import send_alert
from bot.buyer import buy_token
from bot.seller import should_sell, sell_token
from bot.risk import is_token_safe
from bot.price_tracker import fetch_quote, calculate_profit
from bot.trader import TradeError, TradePending, reconcile_trade
from bot.rpc import rpc_call

logger = logging.getLogger(__name__)
trades = {}  # Compatibility view only; SQLite is the source of truth.
_lock = threading.RLock()
_heartbeat = 0.0
# A fixed stripe array bounds memory while sharing lifecycle ownership between
# the scanner callback, webhook consumer, monitor and recovery paths.
_lifecycle_locks = tuple(threading.RLock() for _ in range(128))


def _lifecycle_lock(mint):
    index = int.from_bytes(hashlib.sha256(str(mint).encode()).digest()[:4], "little")
    return _lifecycle_locks[index % len(_lifecycle_locks)]


def _wallet():
    settings = get_settings()
    if settings.mode == "paper":
        return "paper"
    settings.validate_live()
    return str(Keypair.from_base58_string(settings.private_key).pubkey())


def _remember(position):
    with _lock:
        if position["status"] in storage.OPEN_STATUSES:
            trades[position["mint"]] = position
        else:
            trades.pop(position["mint"], None)
    return position


def _update(mint, **changes):
    return _remember(storage.update_position(mint, **changes))


def _notify(message):
    try:
        send_alert(message)
    except Exception:
        logger.warning("Notification failed; execution state remains recorded")


def _on_submit(mint, side):
    def persist(signature):
        # If persistence fails, the adapter must not broadcast the transaction.
        current = storage.get_position(mint)
        expected_states = {"reserved", "submitted"} if side == "buy" else {"sell_submitted"}
        if current is None or current["status"] not in expected_states or current.get("pending_side") != side:
            raise ValueError("Submission callback is stale for this position")
        if current.get("signature") and current["signature"] != signature:
            raise ValueError("A different transaction is already recorded for this intent")
        changes = {"status": "submitted" if side == "buy" else "sell_submitted",
                   "signature": signature, "pending_side": side,
                   f"{side}_signature": signature, "error": None}
        _update(mint, **changes)
    return persist


def _apply_result(position, result):
    with _lifecycle_lock(position["mint"]):
        return _apply_result_locked(position, result)


def _apply_result_locked(position, result):
    if result.status != "confirmed" or result.mode != position["mode"] or result.mint != position["mint"]:
        raise ValueError("Unexpected execution result; reconciliation required")
    values = (result.quantity, result.price, result.sol_amount)
    if not all(isinstance(value, (int, float)) and math.isfinite(value) for value in values) or result.quantity <= 0:
        raise ValueError("Execution result has no valid acquired/sold quantity")
    mint = position["mint"]
    current = storage.get_position(mint, position["mode"])
    if current is None:
        raise ValueError("Execution has no durable position reservation")
    if current["status"] == "closed":
        return current  # A delayed receipt can never resurrect sold holdings.
    if result.side == "buy":
        if current["status"] == "active" and current.get("buy_signature") == result.signature:
            return current  # Idempotent receipt: preserve peak, price and accounting.
        if current.get("sell_signature") or current.get("pending_side") == "sell":
            return current
        if current["status"] not in {"reserved", "submitted", "unknown"}:
            raise ValueError("Buy receipt does not match the current lifecycle state")
    elif result.side == "sell" and current["status"] not in {"sell_submitted", "unknown"}:
        raise ValueError("Sell receipt does not match the current lifecycle state")
    if current.get("signature") and current["signature"] != result.signature:
        raise ValueError("Execution signature does not match the current durable intent")
    position = current
    if result.side == "buy":
        if result.price <= 0 or result.sol_amount <= 0:
            raise ValueError("Buy result lacks actual execution cost")
        _update(mint, status="active", signature=result.signature,
                buy_signature=result.signature, quantity=result.quantity,
                cost_sol=result.sol_amount, buy_price=result.price,
                current_price=result.price, peak_price=result.price,
                buy_time=position.get("buy_time", time.time()), pending_side=None,
                error=None, pnl=0)
        _notify(f"{result.mode.upper()} bought {position['symbol']}; execution recorded")
    elif result.side == "sell":
        held = float(position.get("quantity", 0))
        if not math.isclose(result.quantity, held, rel_tol=1e-8, abs_tol=1e-12):
            _update(mint, status="unknown", sell_signature=result.signature,
                    error="Confirmed sale quantity differs from recorded holdings; manual reconciliation required")
            return
        profit_sol = result.sol_amount - float(position.get("cost_sol", 0))
        _update(mint, status="closed", signature=result.signature,
                sell_signature=result.signature, quantity=0,
                current_price=result.price, proceeds_sol=result.sol_amount,
                pnl_sol=profit_sol,
                pnl=profit_sol / position["cost_sol"] * 100 if position.get("cost_sol", 0) > 0 else 0,
                pending_side=None, error=None)
        _notify(f"{result.mode.upper()} sold {position['symbol']}; execution recorded")
    else:
        raise ValueError("Unexpected execution side")


def _execution_error(mint, side, error):
    current = storage.get_position(mint)
    if current is None or current["status"] == "closed":
        return
    if isinstance(error, TradePending):
        signature = getattr(error, "signature", None) or current.get("signature")
        _update(mint, status="submitted" if side == "buy" else "sell_submitted",
                signature=signature, pending_side=side, error=str(error)[:300])
    elif isinstance(error, TradeError):
        _update(mint, status="failed" if side == "buy" else "active",
                pending_side=None, error=str(error)[:300])
    else:
        # Unknown errors after a durable intent cannot justify another purchase.
        _update(mint, status="unknown", pending_side=side, error=type(error).__name__)
    logger.warning("%s execution for %s requires attention (%s)", side, mint[:12], type(error).__name__)


def handle_token_callback(token):
    if not isinstance(token, dict):
        return None
    mint = token.get("mint") or token.get("address")
    if not mint:
        return None
    with _lifecycle_lock(mint):
        return _handle_token_callback_locked(token)


def _handle_token_callback_locked(token):
    settings = get_settings()
    if not isinstance(token, dict):
        return None
    mint = token.get("mint") or token.get("address")
    if not mint:
        return None
    token = dict(token, mint=mint)
    stamp = token.get("received_at")
    if stamp is not None:
        try:
            if not 0 <= time.time() - float(stamp) <= settings.event_max_age:
                return None
        except (ValueError, TypeError):
            return None
    if storage.get_position(mint):
        return None
    if not is_token_safe(token):
        return None
    quote = fetch_quote(token)
    if quote is None or not quote.fresh():
        return None
    token.update(price_sol=quote.price_sol, price_observed_at=quote.observed_at)
    position = storage.reserve_position(token, _wallet())
    if position is None:
        return None
    _remember(position)
    try:
        result = buy_token(token, on_submit=_on_submit(mint, "buy"))
        _apply_result(position, result)
    except Exception as error:
        _execution_error(mint, "buy", error)
    return storage.get_position(mint)


def _reconcile(position):
    with _lifecycle_lock(position["mint"]):
        current = storage.get_position(position["mint"], position["mode"])
        if current is not None:
            return _reconcile_locked(current)


def _reconcile_locked(position):
    signature = position.get("signature")
    side = position.get("pending_side")
    if not signature or side not in {"buy", "sell"}:
        return
    try:
        result = reconcile_trade(signature, position["mint"], side)
        if result is not None:
            _apply_result(position, result)
    except TradePending:
        return
    except TradeError as error:
        _execution_error(position["mint"], side, error)
    except Exception:
        logger.warning("Reconciliation deferred for %s", position["mint"][:12])


def _check_position(position):
    with _lifecycle_lock(position["mint"]):
        current = storage.get_position(position["mint"], position["mode"])
        if current is not None:
            return _check_position_locked(current)


def _check_position_locked(position):
    if position["status"] in {"submitted", "sell_submitted", "unknown"}:
        _reconcile(position)
        return
    if position["status"] != "active":
        return
    settings = get_settings()
    mint = position["mint"]
    token = dict(position["token"], mint=mint, quantity=position["quantity"])
    # Old creation data cannot be recycled into a fresh exit estimate.
    quote = fetch_quote(token, allow_event=False)
    if quote is None or not quote.fresh():
        # A missing market snapshot does not delete holdings or imply zero value.
        _update(mint, error="Fresh price unavailable; position retained for reconciliation")
        if settings.mode == "paper" or time.time() - position["buy_time"] < settings.max_hold_seconds:
            return
        reason = "maximum holding time"
    else:
        token.update(price_sol=quote.price_sol, price_observed_at=quote.observed_at)
        peak = max(float(position.get("peak_price", position["buy_price"])), quote.price_sol)
        position = _update(mint, current_price=quote.price_sol, peak_price=peak,
                           pnl=calculate_profit(position["buy_price"], quote.price_sol), error=None)
        reason = should_sell(token, position["buy_price"], quote.price_sol,
                             peak_price=peak, buy_time=position["buy_time"])
    if not reason:
        return
    # Store sale intent before calling the adapter; pending status excludes overlaps.
    position = _update(mint, status="sell_submitted", pending_side="sell", signature=None, exit_reason=reason)
    try:
        result = sell_token(token, on_submit=_on_submit(mint, "sell"))
        _apply_result(position, result)
    except Exception as error:
        _execution_error(mint, "sell", error)


def restore_positions():
    settings = get_settings()
    wallet = _wallet()
    with _lock:
        trades.clear()
    for position in storage.list_positions(settings.mode):
        if position["status"] not in storage.OPEN_STATUSES:
            continue
        if position.get("wallet") != wallet:
            raise ValueError("Stored open positions belong to a different wallet")
        if position["status"] == "reserved" and not position.get("signature"):
            _update(position["mint"], status="failed", error="Restart before submission; no broadcast occurred")
            continue
        if position["status"] == "sell_submitted" and not position.get("signature"):
            position = _update(position["mint"], status="active", pending_side=None)
        _remember(position)
        if position["status"] in {"submitted", "sell_submitted", "unknown"}:
            _reconcile(position)
        elif settings.mode == "live" and position["status"] == "active":
            try:
                result = rpc_call("getTokenAccountsByOwner", [wallet, {"mint": position["mint"]},
                                  {"encoding": "jsonParsed", "commitment": "confirmed"}])
                quantity = sum(int(row["account"]["data"]["parsed"]["info"]["tokenAmount"]["amount"])
                               / 10 ** int(row["account"]["data"]["parsed"]["info"]["tokenAmount"]["decimals"])
                               for row in result["value"])
                if not math.isclose(quantity, position["quantity"], rel_tol=1e-8, abs_tol=1e-12):
                    _update(position["mint"], status="unknown", pending_side=None,
                            error="Wallet balance differs from stored holdings; manual reconciliation required")
            except Exception:
                _update(position["mint"], status="unknown", pending_side=None,
                        error="Could not verify holdings after restart")


def _drain_webhooks(stop_event):
    settings = get_settings()
    while not stop_event.is_set():
        for event in storage.claim_events(limit=5):
            if stop_event.is_set():
                return  # Lease recovery handles an interrupted batch.
            try:
                if time.time() - event["created_at"] > settings.event_max_age:
                    storage.finish_event(event["id"], "Stale token event")
                    continue
                handle_token_callback(event["token"])
                storage.finish_event(event["id"])
            except Exception as error:
                storage.finish_event(event["id"], type(error).__name__)
        stop_event.wait(0.5)


def worker_health():
    return {"updated_at": _heartbeat, "positions": len(trades), "mode": get_settings().mode}


def start_scheduler(stop_event=None):
    global _heartbeat
    stop_event = stop_event or threading.Event()
    settings = get_settings()
    restore_positions()
    errors = []

    def webhook_runner():
        try:
            _drain_webhooks(stop_event)
        except BaseException as error:
            errors.append(error)
            stop_event.set()

    webhook_thread = threading.Thread(target=webhook_runner, name="webhook-consumer", daemon=True)
    webhook_thread.start()
    futures = {}
    executor = ThreadPoolExecutor(max_workers=settings.max_open_positions, thread_name_prefix="positions")
    try:
        while not stop_event.is_set():
            _heartbeat = time.time()
            for mint, future in list(futures.items()):
                if future.done():
                    try:
                        future.result()
                    except Exception:
                        logger.exception("Position monitor failed for %s", mint[:12])
                    del futures[mint]
            for position in storage.list_positions(settings.mode):
                if position["status"] in storage.OPEN_STATUSES and position["mint"] not in futures:
                    futures[position["mint"]] = executor.submit(_check_position, position)
            stop_event.wait(settings.monitor_interval)
        if errors:
            raise RuntimeError("Webhook consumer failed") from errors[0]
    finally:
        stop_event.set()
        executor.shutdown(wait=True, cancel_futures=True)
        webhook_thread.join(timeout=settings.http_timeout + 1)


def monitor_trades(stop_event=None):
    """Backward-compatible entrypoint; prefer start_scheduler in the worker."""
    start_scheduler(stop_event)
