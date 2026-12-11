"""Explicit, offline configuration checks. Importing this module is silent."""

import logging

logger = logging.getLogger(__name__)


def get_settings():
    from bot.config import get_settings as load_settings

    return load_settings()


def validate_env(settings=None):
    """Return whether settings are valid, without printing any setting values.

    Paper mode needs no signing key or Telegram credentials. Live mode must pass
    the shared settings' safety validation and load a valid signing wallet. This
    is an offline format check, not proof of RPC connectivity or wallet funds.
    """
    try:
        configured = get_settings() if settings is None else settings
        if configured.mode == "paper":
            return True
        if configured.mode != "live":
            logger.error("Invalid trading mode")
            return False
        configured.validate_live()
        from solders.keypair import Keypair

        wallet = Keypair.from_base58_string(configured.private_key)
        if wallet is None or wallet.pubkey() is None:
            logger.error("Live signing wallet unavailable")
            return False
    except Exception:  # noqa: BLE001 - redact all configuration/key loader failures
        # Settings/key parsing exceptions can contain sensitive values.
        logger.error("Environment validation failed; check configuration and live wallet")
        return False
    return True


if __name__ == "__main__":
    raise SystemExit(0 if validate_env() else 1)
