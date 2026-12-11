"""Expose only the dashboard application; never start bot workers here."""

from dashboard.app import app

app.config["DEBUG"] = False
