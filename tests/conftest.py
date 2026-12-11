"""Unit tests must never use an inherited wallet, production DB, or network."""
import socket
import pytest
import requests


@pytest.fixture(autouse=True)
def offline_environment(monkeypatch, tmp_path):
    for name in ("PRIVATE_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "WEBHOOK_SECRET", "ALLOWED_PROGRAM_IDS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TRADING_MODE", "paper")
    monkeypatch.setenv("ENABLE_LIVE_TRADING", "false")
    monkeypatch.setenv("STATE_DB_PATH", str(tmp_path / "positions.sqlite3"))
    monkeypatch.setenv("WEBHOOK_QUEUE_PATH", str(tmp_path / "events.sqlite3"))
    monkeypatch.setenv("LOG_PATH", str(tmp_path / "logs"))

    def forbidden(*args, **kwargs):
        raise AssertionError("Real network access is prohibited in this test suite")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(requests.sessions.Session, "request", forbidden)
    from bot import config
    monkeypatch.setattr(config, "load_dotenv", lambda *args, **kwargs: None)
    from bot.config import get_settings
    get_settings.cache_clear()
    from bot.price_tracker import price_cache, _request_times
    price_cache.clear()
    _request_times.clear()
    yield
    get_settings.cache_clear()
