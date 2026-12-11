"""Synchronous Telegram delivery for the bot's synchronous callers.

python-telegram-bot 20.x is asynchronous. Using Telegram's HTTP API here avoids
silently creating an unawaited coroutine or managing an event loop per alert.
"""

import logging
import os

import requests

logger = logging.getLogger(__name__)
REQUEST_TIMEOUT = (3.05, 10)


def send_alert(message):
    """Deliver an alert, returning False when disabled or delivery fails.

    Credentials are read at call time. Never include the request URL, message,
    response body, or exception text in logs: those may contain credentials or
    private trading information. Alert failure must not interrupt trading.
    """
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return False
    if not isinstance(message, str) or not message:
        logger.warning("Telegram alert rejected: message must be nonempty text")
        return False

    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat_id, "text": message},
            timeout=REQUEST_TIMEOUT,
            allow_redirects=False,
        )
        response.raise_for_status()
        if response.status_code != 200:
            logger.warning("Telegram alert failed: unexpected HTTP status")
            return False
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            logger.warning("Telegram alert failed: API rejected request")
            return False
    except (requests.RequestException, ValueError):
        logger.warning("Telegram alert failed: request or response error")
        return False
    return True
