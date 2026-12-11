"""Sell and exit policy; exceptions, including pending submissions, propagate."""
import math
import time
from numbers import Real

from bot.config import get_settings
from bot.trader import TradeError, TradeResult, trade_local


def _positive(value, name):
    if isinstance(value, bool) or not isinstance(value, Real) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be positive and finite")
    return float(value)


def should_sell(token, buy_price, current_price, *, peak_price=None, buy_time=None, now=None):
    """Return an exit reason or None; the original three-argument call still works.

    Prices must be positive, in the same denomination. Exit settings are fractions
    (.30 means 30%). Time/trailing inputs are optional; missing
    history does not manufacture a trailing/time exit.
    """
    entry = _positive(buy_price, "buy price")
    current = _positive(current_price, "current price")
    cfg = get_settings()
    profit_pct = current / entry - 1
    if peak_price is not None:
        peak = _positive(peak_price, "peak price")
        if peak < max(entry, current):
            raise ValueError("peak price must be at least the entry and current price")
    else:
        peak = None
    clock = time.time() if now is None else _positive(now, "current timestamp")
    if buy_time is not None:
        bought = _positive(buy_time, "buy timestamp")
        if bought > clock:
            raise ValueError("buy timestamp cannot be in the future")
    else:
        bought = None
    if profit_pct >= cfg.take_profit_pct:
        return "take_profit"
    if profit_pct <= -cfg.stop_loss_pct:
        return "stop_loss"
    trailing = getattr(cfg, "trailing_stop_pct", 0)
    if peak is not None and trailing > 0 and (peak - current) / peak >= trailing:
        return "trailing_stop"
    max_hold = getattr(cfg, "max_hold_seconds", 0)
    if bought is not None and max_hold > 0 and clock - bought >= max_hold:
        return "time_exit"
    return None


def sell_token(token, *, on_submit=None) -> TradeResult:
    if not isinstance(token, dict):
        raise TradeError("Sell requires token metadata")
    mint = token.get("address") or token.get("mint")
    if not mint:
        raise TradeError("Sell requires a token mint address")
    return trade_local(
        token_mint=mint, side="sell", amount="100%", denominated_in_sol=False,
        token=token, on_submit=on_submit,
    )
