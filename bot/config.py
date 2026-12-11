"""Validated settings. Loading this module never loads a key or starts a service."""
from dataclasses import dataclass, field
from functools import lru_cache
import json
import math
import os
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


def _boolean(value):
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"true", "1", "yes"}:
        return True
    if text in {"false", "0", "no", ""}:
        return False
    raise ValueError("Boolean settings must be true or false")


@dataclass(frozen=True)
class Settings:
    mode: str = "paper"
    enable_live_trading: bool = False
    private_key: str = field(default="", repr=False)
    rpc_url: str = field(default="https://api.mainnet-beta.solana.com", repr=False)
    buy_amount_sol: float = 0.01
    max_trade_sol: float = 0.02
    max_total_exposure_sol: float = 0.1
    max_open_positions: int = 5
    max_daily_loss_sol: float = 0.05
    slippage_pct: float = 1.0
    priority_fee_sol: float = 0.00005
    max_fee_sol: float = 0.001
    http_timeout: float = 5.0
    confirmation_timeout: float = 30.0
    confirmation_poll_interval: float = 0.5
    monitor_interval: float = 1.0
    quote_max_age: float = 1.0
    trailing_stop_pct: float = 0.2
    take_profit_pct: float = 1.0
    stop_loss_pct: float = 0.3
    max_hold_seconds: float = 86400.0
    min_liquidity: float = 1.0
    max_supply: float = 1_000_000_000.0
    max_holder_pct: float = 20.0
    state_path: Path = ROOT / "db" / "positions.sqlite3"
    webhook_queue_path: Path = ROOT / "db" / "webhook_events.sqlite3"
    log_path: Path = ROOT / "logs"
    webhook_secret: str = field(default="", repr=False)
    allowed_program_ids: tuple = ()
    blacklisted_creators: tuple = ()
    websocket_url: str = field(default="wss://pumpportal.fun/api/data", repr=False)
    event_max_age: float = 30.0

    def __post_init__(self):
        if self.mode not in {"paper", "live"}:
            raise ValueError("TRADING_MODE must be paper or live")
        positive = ("buy_amount_sol", "max_trade_sol", "max_total_exposure_sol",
                    "max_daily_loss_sol", "max_fee_sol", "http_timeout",
                    "confirmation_timeout", "confirmation_poll_interval",
                    "monitor_interval", "quote_max_age", "max_hold_seconds",
                    "max_supply", "event_max_age")
        for name in positive:
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be a finite positive number")
        if isinstance(self.max_open_positions, bool) or not isinstance(self.max_open_positions, int) or self.max_open_positions < 1:
            raise ValueError("max_open_positions must be positive")
        if not 0 <= self.priority_fee_sol <= self.max_fee_sol:
            raise ValueError("priority_fee_sol exceeds max_fee_sol")
        if not 0 < self.slippage_pct <= 10:
            raise ValueError("slippage_pct must be between 0 and 10 percent")
        for name in ("trailing_stop_pct", "stop_loss_pct"):
            if not 0 < getattr(self, name) < 1:
                raise ValueError(f"{name} must be between 0 and 1")
        if not math.isfinite(self.take_profit_pct) or self.take_profit_pct <= 0:
            raise ValueError("take_profit_pct must be positive")
        if not math.isfinite(self.min_liquidity) or self.min_liquidity < 0:
            raise ValueError("min_liquidity must be nonnegative")
        if not 0 < self.max_holder_pct <= 100:
            raise ValueError("max_holder_pct must be between 0 and 100")
        if self.buy_amount_sol > self.max_trade_sol or self.max_trade_sol > self.max_total_exposure_sol:
            raise ValueError("buy amount must fit trade and total exposure limits")
        if urlparse(self.rpc_url).scheme not in {"http", "https"}:
            raise ValueError("RPC_URL must be an HTTP(S) URL")
        if urlparse(self.websocket_url).scheme != "wss":
            raise ValueError("PUMPPORTAL_WS_URL must use wss")

    def validate_live(self):
        if self.mode != "live" or not self.enable_live_trading:
            raise ValueError("Live trading requires TRADING_MODE=live and ENABLE_LIVE_TRADING=true")
        if not self.private_key or not self.allowed_program_ids:
            raise ValueError("Live trading requires PRIVATE_KEY and explicit ALLOWED_PROGRAM_IDS")
        from solders.keypair import Keypair
        from solders.pubkey import Pubkey
        try:
            Keypair.from_base58_string(self.private_key)
            for program in self.allowed_program_ids:
                Pubkey.from_string(program)
        except ValueError as exc:
            raise ValueError("Invalid private key or allowed program ID") from exc


@lru_cache(maxsize=1)
def get_settings():
    # Only this repository's .env, never an unrelated parent-directory .env.
    load_dotenv(ROOT / ".env", override=False)
    config_path = Path(os.getenv("BOT_CONFIG_PATH", str(ROOT / "config.json")))
    data = json.loads(config_path.read_text()) if config_path.exists() else {}
    if not isinstance(data, dict):
        raise ValueError("config.json must contain an object")
    aliases = {"slippage_pct": "max_slippage"}
    env_names = {"mode": "TRADING_MODE", "state_path": "STATE_DB_PATH",
                 "webhook_queue_path": "WEBHOOK_QUEUE_PATH", "websocket_url": "PUMPPORTAL_WS_URL"}
    defaults = Settings()
    values = {}
    for name in defaults.__dataclass_fields__:
        default = getattr(defaults, name)
        value = os.getenv(env_names.get(name, name.upper()), data.get(name, data.get(aliases.get(name, ""), default)))
        if isinstance(default, bool):
            value = _boolean(value)
        elif isinstance(default, Path):
            value = Path(value).expanduser()
            if not value.is_absolute():
                value = ROOT / value
        elif isinstance(default, tuple):
            value = tuple(part.strip() for part in value.split(",") if part.strip()) if isinstance(value, str) else tuple(value)
        elif isinstance(default, int):
            if isinstance(value, bool) or isinstance(value, float) and not value.is_integer():
                raise ValueError(f"{name} must be an integer")
            value = int(value)
        elif isinstance(default, float):
            if isinstance(value, bool):
                raise ValueError(f"{name} must be numeric, not boolean")
            value = float(value)
        values[name] = value
    return Settings(**values)
