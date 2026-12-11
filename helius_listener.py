"""Compatibility entry point for authenticated, queue-only Helius ingress."""

import os

from dashboard.app import app

__all__ = ["app"]


if __name__ == "__main__":
    port = int(os.getenv("PORT") or os.getenv("WEBHOOK_PORT", "5678"))
    app.run(host="0.0.0.0", port=port, debug=False)
