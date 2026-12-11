"""Trading eligibility checks, not a guarantee against rugs or price crashes."""
import math
import requests
from solders.pubkey import Pubkey

from bot.config import get_settings
from bot.price_tracker import fetch_quote, get_token_metadata
from bot.rpc import rpc_call
from utils.log_print import log_print

TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"


def is_token_safe(token):
    settings = get_settings()
    mint = token.get("mint") or token.get("address")
    try:
        Pubkey.from_string(mint)
        # Never accept caller-supplied metadata as chain evidence.
        info = get_token_metadata(mint)
        if info.get("programOwner") != TOKEN_PROGRAM:
            return False  # Token-2022 extensions require a separate validation path.
        if "mintAuthority" not in info or "freezeAuthority" not in info:
            return False
        if info["mintAuthority"] is not None or info["freezeAuthority"] is not None:
            return False
        if info.get("isInitialized") is not True:
            return False
        raw_supply = int(info["supply"])
        decimals = int(info["decimals"])
        if raw_supply <= 0 or not 0 <= decimals <= 18:
            return False
        supply = raw_supply / 10 ** decimals
        if not math.isfinite(supply) or supply > settings.max_supply:
            return False
        creator = token.get("creator") or token.get("traderPublicKey")
        if creator and creator in settings.blacklisted_creators:
            return False
        quote = fetch_quote(token)
        if quote is None or not quote.fresh():
            return False
        if quote.source == "paper-virtual-reserve-estimate":
            # This is only permission to simulate a fill, not verified liquidity.
            return settings.mode == "paper"
        if quote.liquidity_sol < settings.min_liquidity:
            return False
        if settings.mode == "paper":
            return True
        settings.validate_live()
        # Verify that the indexed pair belongs to an explicitly trusted program.
        pair = rpc_call("getAccountInfo", [quote.pair_address, {"encoding": "base64", "commitment": "confirmed"}]).get("value")
        if not pair or pair.get("owner") not in settings.allowed_program_ids:
            return False
        largest = rpc_call("getTokenLargestAccounts", [mint, {"commitment": "confirmed"}]).get("value")
        if not isinstance(largest, list) or not largest:
            return False
        for account in largest:
            raw = int(account["amount"])
            if raw / raw_supply * 100 <= settings.max_holder_pct:
                continue
            details = rpc_call("getAccountInfo", [account["address"], {"encoding": "jsonParsed", "commitment": "confirmed"}]).get("value")
            holder = details.get("data", {}).get("parsed", {}).get("info", {}).get("owner") if details else None
            if not holder:
                return False
            owner_account = rpc_call("getAccountInfo", [holder, {"encoding": "base64", "commitment": "confirmed"}]).get("value")
            if not owner_account or owner_account.get("owner") not in settings.allowed_program_ids:
                return False  # Only explicitly trusted program vaults are excluded.
        return True
    except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        log_print(f"Eligibility evidence unavailable for {str(mint)[:12]}; skipping")
        return False
