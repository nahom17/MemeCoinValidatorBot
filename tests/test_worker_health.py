import json
import time
import pytest

from bot.config import get_settings
from dashboard.app import create_app


def heartbeat(**changes):
    data = {"status": "running", "healthy": True, "mode": "paper",
            "updated_at": time.time(), "components": {"scheduler": True, "scanner": True}}
    data.update(changes)
    return data


def test_missing_worker_health_not_false_ready():
    response = create_app(get_settings()).test_client().get("/health/worker")
    assert response.status_code == 503
    assert response.json["alive"] is False


def test_fresh_heartbeat_proves_liveness_not_feed_readiness():
    settings = get_settings()
    settings.state_path.with_suffix(".heartbeat.json").write_text(json.dumps(heartbeat()))
    response = create_app(settings).test_client().get("/health/worker")
    assert response.status_code == 200
    assert response.json["alive"] is True
    assert response.json["feed_status"] == "unknown"
    assert response.json["execution_status"] == "not-assessed"


@pytest.mark.parametrize("changes", [
    {"updated_at": time.time() - 60}, {"updated_at": time.time() + 60},
    {"updated_at": True}, {"updated_at": "bad"}, {"updated_at": float("nan")},
    {"status": "failed"}, {"healthy": False}, {"mode": "live"},
    {"components": {"scheduler": True, "scanner": False}},
])
def test_unhealthy_worker_not_false_ready(changes):
    settings = get_settings()
    settings.state_path.with_suffix(".heartbeat.json").write_text(json.dumps(heartbeat(**changes)))
    assert create_app(settings).test_client().get("/health/worker").status_code == 503


def test_corrupt_heartbeat_is_unknown():
    settings = get_settings()
    settings.state_path.with_suffix(".heartbeat.json").write_text("broken")
    response = create_app(settings).test_client().get("/health/worker")
    assert response.status_code == 503
    assert response.json["status"] == "unknown"
