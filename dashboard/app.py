"""Read-only dashboard and authenticated webhook ingress, never a bot runner."""

import json
import logging
import os
from pathlib import Path
import time

from flask import Flask, current_app, jsonify, render_template

from webhook.helius_webhook import helius_webhook

REPO_ROOT = Path(__file__).resolve().parents[1]
logger = logging.getLogger(__name__)


def get_settings():
    """Load shared configuration lazily, without starting bot infrastructure."""
    from bot.config import get_settings as load_settings

    return load_settings()


def list_positions():
    """Read positions from the bot's configured durable storage."""
    from bot.storage import list_positions as read_positions

    return read_positions()


def _settings():
    configured = current_app.config.get("SETTINGS")
    return configured if configured is not None else get_settings()


def _log_directory():
    path = Path(_settings().log_path)
    return path if path.is_absolute() else REPO_ROOT / path


def create_app(settings=None):
    application = Flask(__name__, template_folder=str(REPO_ROOT / "dashboard"))
    application.config.update(DEBUG=False, MAX_CONTENT_LENGTH=64 * 1024)
    if settings is not None:
        application.config["SETTINGS"] = settings
    application.register_blueprint(helius_webhook)

    @application.get("/")
    def index():
        return render_template("index.html")

    @application.get("/logs/trades")
    def trades():
        try:
            positions = list_positions()
            if not isinstance(positions, list) or not all(
                isinstance(position, dict) for position in positions
            ):
                raise ValueError("Invalid position data")
            return jsonify(positions)
        except Exception:  # noqa: BLE001 - web boundary must redact storage failures
            # A list-shaped error keeps clients safe, but the status must not
            # misrepresent unavailable storage as a successfully empty account.
            logger.error("Dashboard position storage unavailable")
            return jsonify([]), 503

    @application.get("/logs/mev")
    def mev():
        try:
            path = _log_directory() / "mev_flags.json"
            if not path.exists():
                return jsonify([])
            flags = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(flags, list) or not all(
                isinstance(flag, dict) for flag in flags
            ):
                raise ValueError("Invalid MEV log data")
            return jsonify(flags)
        except (OSError, ValueError, TypeError):
            logger.error("Dashboard MEV log unavailable")
            return jsonify([]), 503

    @application.get("/health")
    def health():
        # A gunicorn worker responding says nothing about the trading process.
        return jsonify(
            status="ok", service="web", bot_status="unknown", mode=_settings().mode
        )

    @application.get("/health/worker")
    def worker_health():
        settings = _settings()
        try:
            path = Path(settings.state_path).with_suffix(".heartbeat.json")
            if path.stat().st_size > 8192:
                raise ValueError("Oversized heartbeat")
            heartbeat = json.loads(path.read_text(encoding="utf-8"))
            stamp = heartbeat["updated_at"]
            if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
                raise ValueError("Invalid heartbeat timestamp")
            age = time.time() - stamp
            components = heartbeat["components"]
            healthy = (heartbeat.get("status") == "running" and heartbeat.get("healthy") is True
                       and heartbeat.get("mode") == settings.mode and 0 <= age <= 3
                       and isinstance(components, dict)
                       and components.get("scheduler") is True and components.get("scanner") is True)
            return jsonify(status="running" if healthy else "unhealthy", service="worker",
                           mode=settings.mode, alive=healthy, feed_status="unknown",
                           execution_status="not-assessed"), 200 if healthy else 503
        except (OSError, ValueError, TypeError, KeyError):
            return jsonify(status="unknown", service="worker", mode=settings.mode,
                           alive=False, feed_status="unknown", execution_status="not-assessed"), 503

    @application.after_request
    def prevent_stale_data(response):
        if response.is_json:
            response.headers["Cache-Control"] = "no-store"
        return response

    return application


app = create_app()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "8080")), debug=False)
