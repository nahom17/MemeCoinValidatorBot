"""Authenticated Helius ingress. Web workers only validate and durably enqueue.

No trading, caller-URI fetching, or on-chain verification runs in this module.
Webhook-provided price/metadata remain untrusted inputs for the bot's RPC checks.
"""

import hmac
import logging
import math
import time

from flask import Blueprint, current_app, jsonify, request
from solders.pubkey import Pubkey
from werkzeug.exceptions import RequestEntityTooLarge

logger = logging.getLogger(__name__)
MAX_BODY_BYTES = 64 * 1024
MAX_TOKENS = 100
helius_webhook = Blueprint("helius_webhook", __name__)


def get_settings():
    from bot.config import get_settings as load_settings

    return load_settings()


def enqueue_event(token):
    from bot.storage import enqueue_event as store_event

    return store_event(token)


def _text(value, field, maximum):
    if not isinstance(value, str) or len(value) > maximum or any(
        ord(character) < 32 or ord(character) == 127 for character in value
    ):
        raise ValueError(f"Invalid {field}")
    return value


def _normalize_token(raw, received_at):
    if not isinstance(raw, dict):
        raise TypeError("Token must be an object")
    aliases = [raw[key] for key in ("mint", "tokenMint", "address") if key in raw]
    if not aliases or any(value != aliases[0] for value in aliases):
        raise ValueError("Missing or conflicting mint")
    mint = aliases[0]
    if not isinstance(mint, str) or not 32 <= len(mint) <= 44:
        raise ValueError("Invalid mint")
    try:
        if str(Pubkey.from_string(mint)) != mint:
            raise ValueError("Invalid mint")
    except ValueError:
        raise ValueError("Invalid mint") from None

    # Construct a whitelist rather than copying the input. In particular, drop
    # _verified*, URI/image links, authority claims, and source timestamps.
    token = {
        "mint": mint,
        "source": "helius",
        "timestamp": received_at,
        "received_at": received_at,
    }
    metadata = raw.get("metadata", {})
    if not isinstance(metadata, dict):
        raise TypeError("Metadata must be an object")
    for field, maximum in (("symbol", 32), ("name", 128)):
        value = raw.get(field, metadata.get(field))
        if value is not None:
            token[field] = _text(value, field, maximum)
    if "type" in raw:
        token["type"] = _text(raw["type"], "type", 64)
    for field in ("price", "liquidity", "market_cap", "sol_raised", "tokenAmount"):
        if field in raw:
            value = raw[field]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise ValueError(f"Invalid {field}")
            token[field] = value
    if "decimals" in raw:
        value = raw["decimals"]
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 18:
            raise ValueError("Invalid decimals")
        token["decimals"] = value
    return token


def normalize_events(payload):
    """Accept known flat, list, envelope, and enhanced Helius transfer schemas."""
    if isinstance(payload, dict):
        envelope_keys = [key for key in ("transactions", "events", "tokens", "data") if key in payload]
        if len(envelope_keys) > 1:
            raise ValueError("Ambiguous envelope")
        if envelope_keys:
            entries = payload[envelope_keys[0]]
        elif "token" in payload:
            entries = [payload["token"]]
        else:
            entries = [payload]
    else:
        entries = payload
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_TOKENS:
        raise ValueError("Expected one to 100 events")

    candidates = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise TypeError("Event must be an object")
        if "tokenTransfers" in entry:
            transfers = entry["tokenTransfers"]
            if not isinstance(transfers, list) or not transfers:
                raise ValueError("Invalid Helius token transfers")
            for transfer in transfers:
                if not isinstance(transfer, dict):
                    raise TypeError("Invalid Helius token transfer")
                candidate = dict(transfer)
                if "type" in entry:
                    candidate["type"] = entry["type"]
                candidates.append(candidate)
        elif "token" in entry:
            candidates.append(entry["token"])
        else:
            candidates.append(entry)
        if len(candidates) > MAX_TOKENS:
            raise ValueError("Too many tokens")

    received_at = time.time()
    # Validate the entire batch before the first write; bad later elements must
    # never cause partial acceptance of an otherwise malformed request.
    return [_normalize_token(candidate, received_at) for candidate in candidates]


@helius_webhook.post("/webhook/helius")
def handle_helius_event():
    settings = current_app.config.get("SETTINGS")
    if settings is None:
        settings = get_settings()
    secret = settings.webhook_secret
    if not isinstance(secret, str) or not secret:
        return jsonify(error="Webhook disabled"), 503

    scheme, separator, supplied = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not separator or not supplied or not hmac.compare_digest(
        supplied.encode("utf-8"), secret.encode("utf-8")
    ):
        logger.warning("Helius webhook authorization rejected")
        return jsonify(error="Unauthorized"), 401

    try:
        if request.content_length is not None and request.content_length > MAX_BODY_BYTES:
            return jsonify(error="Payload too large"), 413
        if len(request.get_data(cache=True)) > MAX_BODY_BYTES:
            return jsonify(error="Payload too large"), 413
        if not request.is_json:
            return jsonify(error="Expected a JSON payload"), 400
        tokens = normalize_events(request.get_json(silent=True))
    except RequestEntityTooLarge:
        return jsonify(error="Payload too large"), 413
    except (ValueError, TypeError, OverflowError):
        logger.warning("Helius webhook payload rejected")
        return jsonify(error="Malformed token event payload"), 400

    try:
        for token in tokens:
            if enqueue_event(token) is None:
                raise RuntimeError("Queue did not acknowledge persistence")
    except Exception:  # noqa: BLE001 - redact failures and never acknowledge lost events
        # Do not echo input or exception text. A sender may retry this batch;
        # durable queue/state deduplication belongs to the shared storage layer.
        logger.error("Helius webhook durable queue unavailable")
        return jsonify(error="Event queue unavailable"), 503
    logger.info("Helius webhook queued %d token event(s)", len(tokens))
    return jsonify(status="queued", queued=len(tokens)), 202
