"""Small HTTP RPC client; no implicit transaction submission."""
import requests
from bot.config import get_settings


def rpc_call(method, params, *, rpc_url=None):
    settings = get_settings()
    response = requests.post(rpc_url or settings.rpc_url,
                             json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                             timeout=settings.http_timeout)
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict) or data.get("error") is not None or "result" not in data:
        raise ValueError(f"RPC {method} did not return a valid result")
    return data["result"]
