"""Buy wrapper: never convert an uncertain submission into False."""
from bot.config import get_settings
from bot.trader import TradeError, TradeResult, trade_local


def buy_token(token, *, on_submit=None, amount_sol=None) -> TradeResult:
    if not isinstance(token, dict):
        raise TradeError("Buy requires token metadata")
    mint = token.get("address") or token.get("mint")
    if not mint:
        raise TradeError("Buy requires a token mint address")
    cfg = get_settings()
    return trade_local(
        token_mint=mint, side="buy",
        amount_sol=cfg.buy_amount_sol if amount_sol is None else amount_sol,
        token=token, on_submit=on_submit,
    )
