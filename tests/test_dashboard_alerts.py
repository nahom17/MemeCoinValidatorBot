"""Offline regression tests: no HTTP calls, RPCs, services, or real wallets."""

import importlib
import json
import socket
import sqlite3
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from solders.keypair import Keypair

from bot.config import Settings
from utils import telegram_alerts

# Import modules, not the app/blueprint symbols with the same names.
dashboard = importlib.import_module("dashboard.app")
webhook = importlib.import_module("webhook.helius_webhook")
validator = importlib.import_module("bot.validate_env")
MINT = "So11111111111111111111111111111111111111112"
SECOND_MINT = "11111111111111111111111111111111"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("Network access is forbidden in offline tests")

    monkeypatch.setattr(requests.sessions.Session, "request", blocked)
    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)


@pytest.fixture
def service(tmp_path, monkeypatch):
    settings = Settings(
        state_path=tmp_path / "positions.sqlite3",
        webhook_queue_path=tmp_path / "webhook_events.sqlite3",
        log_path=tmp_path / "logs",
        webhook_secret="offline-test-secret",
    )
    settings.log_path.mkdir()
    with sqlite3.connect(settings.state_path) as connection:
        connection.execute("CREATE TABLE test_positions (data TEXT NOT NULL)")
    with sqlite3.connect(settings.webhook_queue_path) as connection:
        connection.execute("CREATE TABLE test_events (id INTEGER PRIMARY KEY, data TEXT NOT NULL)")

    def read_positions():
        with sqlite3.connect(settings.state_path) as connection:
            return [json.loads(row[0]) for row in connection.execute("SELECT data FROM test_positions")]

    def store_event(token):
        with sqlite3.connect(settings.webhook_queue_path) as connection:
            cursor = connection.execute("INSERT INTO test_events (data) VALUES (?)", (json.dumps(token),))
            return cursor.lastrowid

    monkeypatch.setattr(dashboard, "get_settings", lambda: settings)
    monkeypatch.setattr(webhook, "get_settings", lambda: settings)
    monkeypatch.setattr(dashboard, "list_positions", read_positions)
    monkeypatch.setattr(webhook, "enqueue_event", store_event)
    app = dashboard.create_app(settings)
    app.config["TESTING"] = True
    return SimpleNamespace(settings=settings, app=app, client=app.test_client())


def queued(service):
    with sqlite3.connect(service.settings.webhook_queue_path) as connection:
        return [json.loads(row[0]) for row in connection.execute("SELECT data FROM test_events")]


def auth(service):
    return {"Authorization": f"Bearer {service.settings.webhook_secret}"}


def telegram_response(status=200, payload=None):
    response = Mock(status_code=status)
    response.json.return_value = {"ok": True, "result": {"message_id": 1}} if payload is None else payload
    return response


def configure_telegram(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "offline-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "offline-chat")


def test_telegram_shared_helper_and_disabled_noop(monkeypatch):
    alert = importlib.import_module("bot.alert")
    post = Mock()
    monkeypatch.setattr(telegram_alerts.requests, "post", post)
    assert alert.send_alert is telegram_alerts.send_alert
    assert alert.send_alert("hello") is False
    post.assert_not_called()


def test_telegram_sends_synchronously_with_checked_status_and_timeout(monkeypatch):
    configure_telegram(monkeypatch)
    response = telegram_response()
    post = Mock(return_value=response)
    monkeypatch.setattr(telegram_alerts.requests, "post", post)
    assert telegram_alerts.send_alert("hello") is True
    post.assert_called_once_with(
        "https://api.telegram.org/botoffline-token/sendMessage",
        data={"chat_id": "offline-chat", "text": "hello"},
        timeout=telegram_alerts.REQUEST_TIMEOUT,
        allow_redirects=False,
    )
    response.raise_for_status.assert_called_once_with()
    assert all(value > 0 for value in telegram_alerts.REQUEST_TIMEOUT)


@pytest.mark.parametrize("payload", [{"ok": False, "description": "private"}, {}, [], {"ok": "true"}])
def test_telegram_rejects_api_errors(monkeypatch, payload):
    configure_telegram(monkeypatch)
    monkeypatch.setattr(telegram_alerts.requests, "post", Mock(return_value=telegram_response(payload=payload)))
    assert telegram_alerts.send_alert("hello") is False


@pytest.mark.parametrize("status", [201, 302, 429, 500])
def test_telegram_rejects_unexpected_http_status(monkeypatch, status):
    configure_telegram(monkeypatch)
    response = telegram_response(status=status)
    if status >= 400:
        response.raise_for_status.side_effect = requests.HTTPError("contains offline-token")
    monkeypatch.setattr(telegram_alerts.requests, "post", Mock(return_value=response))
    assert telegram_alerts.send_alert("hello") is False


@pytest.mark.parametrize("error", [requests.Timeout("offline-token"), requests.ConnectionError("offline-token")])
def test_telegram_failure_logs_no_credentials_or_message(monkeypatch, caplog, error):
    configure_telegram(monkeypatch)
    monkeypatch.setattr(telegram_alerts.requests, "post", Mock(side_effect=error))
    assert telegram_alerts.send_alert("private-message") is False
    assert "offline-token" not in caplog.text
    assert "private-message" not in caplog.text


def test_telegram_rejects_invalid_json(monkeypatch):
    configure_telegram(monkeypatch)
    response = telegram_response()
    response.json.side_effect = ValueError("bad JSON")
    monkeypatch.setattr(telegram_alerts.requests, "post", Mock(return_value=response))
    assert telegram_alerts.send_alert("hello") is False


@pytest.mark.parametrize("message", [None, "", {}, 123])
def test_telegram_rejects_invalid_messages(monkeypatch, message):
    configure_telegram(monkeypatch)
    post = Mock()
    monkeypatch.setattr(telegram_alerts.requests, "post", post)
    assert telegram_alerts.send_alert(message) is False
    post.assert_not_called()


def test_dashboard_renders_existing_template_independent_of_cwd(service, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    response = service.client.get("/")
    assert response.status_code == 200
    assert b"Memecoin Bot Graph Dashboard" in response.data
    assert b"walletChart" in response.data
    assert b"activityChart" in response.data
    assert b"response.ok" in response.data
    assert b".update('none')" in response.data
    assert b"innerHTML" not in response.data


def test_dashboard_positions_use_durable_data(service):
    position = {
        "status": "open", "mint": MINT, "symbol": "OFFLINE", "buy_price": 1.0,
        "current_price": 1.2, "pnl": 0.2, "mode": "paper", "updated_at": 123.0,
    }
    with sqlite3.connect(service.settings.state_path) as connection:
        connection.execute("INSERT INTO test_positions (data) VALUES (?)", (json.dumps(position),))
    response = service.client.get("/logs/trades")
    assert response.status_code == 200
    assert response.get_json() == [position]
    assert response.headers["Cache-Control"] == "no-store"


def test_dashboard_empty_lists(service):
    assert service.client.get("/logs/trades").get_json() == []
    assert service.client.get("/logs/mev").get_json() == []


def test_dashboard_storage_failure_is_not_success(service, monkeypatch):
    monkeypatch.setattr(dashboard, "list_positions", Mock(side_effect=sqlite3.OperationalError("private")))
    response = service.client.get("/logs/trades")
    assert response.status_code == 503
    assert response.get_json() == []


@pytest.mark.parametrize("invalid", [{}, [None], ["private"]])
def test_dashboard_invalid_position_data_is_list_error(service, monkeypatch, invalid):
    monkeypatch.setattr(dashboard, "list_positions", lambda: invalid)
    response = service.client.get("/logs/trades")
    assert response.status_code == 503
    assert response.get_json() == []


def test_dashboard_mev_uses_configured_root_independent_of_cwd(service, tmp_path, monkeypatch):
    flags = [{"wallet": "test", "reason": "MEV"}]
    (service.settings.log_path / "mev_flags.json").write_text(json.dumps(flags))
    monkeypatch.chdir(tmp_path)
    assert service.client.get("/logs/mev").get_json() == flags


def test_dashboard_relative_log_path_resolves_against_repo_root(service, tmp_path, monkeypatch):
    monkeypatch.setattr(dashboard, "REPO_ROOT", tmp_path)
    service.app.config["SETTINGS"] = replace(service.settings, log_path=Path("logs"))
    flags = [{"reason": "test"}]
    (tmp_path / "logs" / "mev_flags.json").write_text(json.dumps(flags))
    other_cwd = tmp_path / "elsewhere"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)
    assert service.client.get("/logs/mev").get_json() == flags


@pytest.mark.parametrize("content", ["not JSON", "{}", "[null]", '["private"]'])
def test_dashboard_corrupt_mev_log_returns_safe_list_error(service, content):
    (service.settings.log_path / "mev_flags.json").write_text(content)
    response = service.client.get("/logs/mev")
    assert response.status_code == 503
    assert response.get_json() == []


def test_health_reports_only_web_health_even_with_heartbeat(service):
    service.settings.state_path.with_suffix(".heartbeat.json").write_text(json.dumps({
        "pid": 1, "mode": "paper", "updated_at": time.time(), "status": "running",
    }))
    response = service.client.get("/health")
    assert response.status_code == 200
    assert response.get_json() == {"status": "ok", "service": "web", "bot_status": "unknown", "mode": "paper"}
    assert service.app.debug is False


def test_webhook_disabled_without_secret(service):
    service.app.config["SETTINGS"] = replace(service.settings, webhook_secret="")
    response = service.client.post("/webhook/helius", json={"mint": MINT}, headers=auth(service))
    assert response.status_code == 503
    assert queued(service) == []


@pytest.mark.parametrize("authorization", [None, "", "Basic offline-test-secret", "Bearer wrong", "Bearer", "Bearer  offline-test-secret", "Bearer non-ascii-å"])
def test_webhook_requires_bearer_auth_before_accepting_payload(service, authorization):
    headers = {} if authorization is None else {"Authorization": authorization}
    response = service.client.post("/webhook/helius", json={"mint": MINT}, headers=headers)
    assert response.status_code == 401
    assert queued(service) == []


@pytest.mark.parametrize("payload", [
    {"mint": MINT, "symbol": "TEST"},
    [{"mint": MINT}, {"tokenMint": SECOND_MINT}],
    {"transactions": [{"tokenMint": MINT, "metadata": {"symbol": "TEST", "name": "Offline"}}]},
    {"events": [{"mint": MINT}]},
    {"tokens": [{"address": MINT}]},
    {"data": [{"mint": MINT}]},
    {"token": {"mint": MINT}},
    [{"token": {"mint": MINT}}],
    [{"type": "TRANSFER", "tokenTransfers": [{"mint": MINT, "tokenAmount": 1.0}]}],
])
def test_webhook_known_schemas_are_durably_queued(service, payload):
    response = service.client.post("/webhook/helius", json=payload, headers=auth(service))
    assert response.status_code == 202
    stored = queued(service)
    assert response.get_json() == {"status": "queued", "queued": len(stored)}
    assert stored and stored[0]["mint"] == MINT
    assert stored[0]["source"] == "helius"
    assert stored[0]["timestamp"] == stored[0]["received_at"]


def test_webhook_drops_untrusted_verification_uri_and_timestamp(service):
    started = time.time()
    payload = {
        "mint": MINT, "symbol": "TEST", "timestamp": 1, "received_at": 1,
        "_verified": True, "_verified_onchain": True, "source": "onchain",
        "uri": "http://169.254.169.254/latest/meta-data", "price": 1.0,
        "metadata": {"name": "Offline", "_verified": True, "uri": "http://127.0.0.1"},
    }
    response = service.client.post("/webhook/helius", json=payload, headers=auth(service))
    assert response.status_code == 202
    event = queued(service)[0]
    assert set(event) == {"mint", "symbol", "name", "price", "timestamp", "received_at", "source"}
    assert event["timestamp"] >= started
    assert event["source"] == "helius"


@pytest.mark.parametrize("payload", [
    None, [], {}, "invalid", 1, [None], {"unknown": "event"},
    {"mint": "not-a-pubkey"}, {"mint": 123}, {"mint": "0" * 44},
    {"mint": MINT, "address": SECOND_MINT},
    {"transactions": "wrong"}, {"transactions": []},
    {"transactions": [{"mint": MINT}], "events": [{"mint": MINT}]},
    {"tokenTransfers": []}, {"tokenTransfers": [None]},
    {"mint": MINT, "metadata": "wrong"}, {"mint": MINT, "symbol": []},
    {"mint": MINT, "symbol": "bad\nlog"}, {"mint": MINT, "symbol": "x" * 33},
    {"mint": MINT, "price": "1.0"}, {"mint": MINT, "price": True},
    {"mint": MINT, "price": -1}, {"mint": MINT, "price": float("nan")},
    {"mint": MINT, "liquidity": float("inf")},
    {"mint": MINT, "decimals": True}, {"mint": MINT, "decimals": 19},
])
def test_webhook_malformed_schema_is_rejected_without_writes(service, payload):
    response = service.client.post("/webhook/helius", data=json.dumps(payload), content_type="application/json", headers=auth(service))
    assert response.status_code == 400
    assert queued(service) == []


@pytest.mark.parametrize("body,content_type", [("{invalid", "application/json"), ('{"mint":"x"}', "text/plain")])
def test_webhook_bad_json_or_content_type(service, body, content_type):
    response = service.client.post("/webhook/helius", data=body, content_type=content_type, headers=auth(service))
    assert response.status_code == 400
    assert queued(service) == []


def test_webhook_validates_whole_batch_before_enqueue(service):
    response = service.client.post("/webhook/helius", json=[{"mint": MINT}, {"mint": "bad"}], headers=auth(service))
    assert response.status_code == 400
    assert queued(service) == []


def test_webhook_payload_size_limit(service):
    payload = {"mint": MINT, "ignored": "x" * (64 * 1024)}
    response = service.client.post("/webhook/helius", json=payload, headers=auth(service))
    assert response.status_code == 413
    assert queued(service) == []


@pytest.mark.parametrize("payload", [
    [{"mint": MINT}] * 101,
    {"transactions": [{"tokenTransfers": [{"mint": MINT}] * 101}]},
])
def test_webhook_limits_token_count(service, payload):
    response = service.client.post("/webhook/helius", json=payload, headers=auth(service))
    assert response.status_code == 400
    assert queued(service) == []


def test_webhook_exactly_100_tokens_allowed(service):
    response = service.client.post("/webhook/helius", json=[{"mint": MINT}] * 100, headers=auth(service))
    assert response.status_code == 202
    assert len(queued(service)) == 100


def test_webhook_queue_error_is_not_accepted_and_logs_no_payload(service, monkeypatch, caplog):
    monkeypatch.setattr(webhook, "enqueue_event", Mock(side_effect=sqlite3.OperationalError("private-input")))
    response = service.client.post("/webhook/helius", json={"mint": MINT, "symbol": "private-input"}, headers=auth(service))
    assert response.status_code == 503
    assert "private-input" not in caplog.text
    assert MINT not in caplog.text
    assert service.settings.webhook_secret not in caplog.text


def test_webhook_requires_persistence_acknowledgement(service, monkeypatch):
    monkeypatch.setattr(webhook, "enqueue_event", lambda token: None)
    response = service.client.post("/webhook/helius", json={"mint": MINT}, headers=auth(service))
    assert response.status_code == 503


def test_listener_is_the_same_app_and_imports_no_scanner():
    listener = importlib.import_module("helius_listener")
    assert listener.app is dashboard.app
    source = Path(listener.__file__).read_text()
    assert "bot.scanner" not in source
    assert "debug=True" not in source
    assert "WEBHOOK_PORT" in source and "PORT" in source


def test_shared_storage_integration_uses_configured_temporary_databases(service, monkeypatch):
    storage = importlib.import_module("bot.storage")
    monkeypatch.setattr(storage, "get_settings", lambda: service.settings)
    # Remove the fixture's storage stand-ins and exercise the actual adapters.
    monkeypatch.setattr(dashboard, "list_positions", lambda: storage.list_positions())
    monkeypatch.setattr(webhook, "enqueue_event", lambda token: storage.enqueue_event(token))
    position = storage.reserve_position({"mint": MINT, "symbol": "TEST"}, "offline-wallet")
    assert position is not None
    positions_response = service.client.get("/logs/trades")
    assert positions_response.status_code == 200
    assert positions_response.get_json()[0]["mint"] == MINT
    assert positions_response.get_json()[0]["mode"] == "paper"

    response = service.client.post("/webhook/helius", json={"mint": MINT, "_verified": True}, headers=auth(service))
    assert response.status_code == 202
    # Open a separate connection to prove the response follows a committed write.
    with sqlite3.connect(service.settings.webhook_queue_path) as connection:
        rows = connection.execute("SELECT payload, status FROM events").fetchall()
    assert len(rows) == 1 and rows[0][1] == "pending"
    payload = json.loads(rows[0][0])
    assert payload["mint"] == MINT and payload["source"] == "helius"
    assert "_verified" not in payload


def test_validate_env_import_is_silent(capsys):
    importlib.reload(validator)
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""


def test_validate_env_paper_needs_no_private_key_or_telegram():
    assert validator.validate_env(Settings(private_key="")) is True


def test_validate_env_live_requires_explicit_enable_and_key():
    assert validator.validate_env(Settings(mode="live")) is False


def test_validate_env_live_validates_settings_and_wallet():
    # This deterministic fixture wallet has no funds and is never sent anywhere.
    settings = Settings(
        mode="live", enable_live_trading=True,
        private_key=str(Keypair.from_seed(bytes(range(32)))),
        allowed_program_ids=(SECOND_MINT,),
    )
    assert validator.validate_env(settings) is True


def test_validate_env_invalid_live_wallet_logs_no_values(caplog):
    assert validator.validate_env(Settings(
        mode="live", enable_live_trading=True,
        private_key="private-invalid-wallet", allowed_program_ids=(SECOND_MINT,),
    )) is False
    assert "private-invalid-wallet" not in caplog.text


def test_validate_env_configuration_error_is_redacted(monkeypatch, caplog):
    monkeypatch.setattr(validator, "get_settings", Mock(side_effect=ValueError("private-setting")))
    assert validator.validate_env() is False
    assert "private-setting" not in caplog.text
