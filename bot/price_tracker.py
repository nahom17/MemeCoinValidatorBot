"""SOL/token market snapshots. Estimates are never executable quotes."""
from collections import deque
from dataclasses import dataclass
import math
import threading
import time
import requests
from solders.pubkey import Pubkey

from bot.config import get_settings
from bot.rpc import rpc_call

SOL_MINT = "So11111111111111111111111111111111111111112"
CACHE_DURATION = 0.5
price_cache = {}
_lock = threading.RLock()
_request_times = deque()


@dataclass(frozen=True)
class PriceQuote:
    mint: str
    price_sol: float
    observed_at: float
    liquidity_sol: float = 0
    source: str = "dexscreener"
    pair_address: str = ""

    def fresh(self, max_age=None):
        age = time.time() - self.observed_at
        return 0 <= age <= (max_age if max_age is not None else get_settings().quote_max_age)


def _positive(value):
    if isinstance(value, bool):
        return 0
    try:
        value = float(value)
        return value if math.isfinite(value) and value > 0 else 0
    except (ValueError, TypeError):
        return 0


def _provider_budget():
    now = time.monotonic()
    with _lock:
        while _request_times and now - _request_times[0] > 60:
            _request_times.popleft()
        if len(_request_times) >= 280:
            raise ValueError("Market-data request budget exhausted; do not reuse stale prices")
        _request_times.append(now)


def fetch_quote(token, *, allow_event=True):
    settings = get_settings()
    mint = token.get("mint") or token.get("address")
    if not mint:
        return None
    try:
        Pubkey.from_string(mint)
    except (ValueError, TypeError):
        return None
    cache_key = (settings.mode, mint)
    with _lock:
        quote = price_cache.get(cache_key)
        if isinstance(quote, PriceQuote) and quote.fresh(min(CACHE_DURATION, settings.quote_max_age)):
            return quote
    # Fresh launch-feed virtual reserve ratios are allowed for PAPER fills only.
    # Virtual SOL is deliberately NOT labelled as verified real liquidity.
    if settings.mode == "paper" and allow_event:
        stamp = _positive(token.get("received_at"))
        sol = _positive(token.get("vSolInBondingCurve"))
        units = _positive(token.get("vTokensInBondingCurve"))
        if stamp and sol and units and 0 <= time.time() - stamp <= settings.quote_max_age:
            return PriceQuote(mint, sol / units, stamp, source="paper-virtual-reserve-estimate")
    try:
        _provider_budget()
        response = requests.get(f"https://api.dexscreener.com/token-pairs/v1/solana/{mint}",
                                timeout=settings.http_timeout)
        response.raise_for_status()
        pairs = response.json()
        if not isinstance(pairs, list):
            return None
        candidates = []
        for pair in pairs:
            if not isinstance(pair, dict):
                continue
            if pair.get("chainId") != "solana" or pair.get("baseToken", {}).get("address") != mint:
                continue
            if pair.get("quoteToken", {}).get("address") != SOL_MINT:
                continue  # priceNative is in quote-token units, not necessarily SOL.
            price = _positive(pair.get("priceNative"))
            liquidity = _positive((pair.get("liquidity") or {}).get("quote"))
            pair_address = pair.get("pairAddress", "")
            if price and liquidity and pair_address:
                candidates.append((liquidity, price, pair_address))
        if not candidates:
            return None
        liquidity, price, pair_address = max(candidates)
        quote = PriceQuote(mint, price, time.time(), liquidity, pair_address=pair_address)
        with _lock:
            if len(price_cache) >= 1024:
                price_cache.pop(next(iter(price_cache)))
            price_cache[cache_key] = quote
        return quote
    except (requests.RequestException, ValueError, TypeError):
        return None


def fetch_token_price(token):
    quote = fetch_quote(token)
    return quote.price_sol if quote is not None and quote.fresh() else 0


def calculate_profit(buy_price, current_price):
    buy_price, current_price = _positive(buy_price), _positive(current_price)
    return round((current_price / buy_price - 1) * 100, 2) if buy_price and current_price else 0


def get_token_metadata(token_address):
    """Return mint state from the chain, not arbitrary off-chain metadata."""
    try:
        Pubkey.from_string(token_address)
        result = rpc_call("getAccountInfo", [token_address, {"encoding": "jsonParsed", "commitment": "confirmed"}])
        value = result.get("value")
        if not isinstance(value, dict):
            return {}
        parsed = value.get("data", {}).get("parsed", {})
        if parsed.get("type") != "mint":
            return {}
        info = dict(parsed.get("info", {}))
        info["programOwner"] = value.get("owner")
        return info
    except (requests.RequestException, ValueError, TypeError, AttributeError):
        return {}
