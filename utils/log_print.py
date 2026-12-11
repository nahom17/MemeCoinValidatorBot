"""Logging helper. Importing this module never opens files or configures root logs."""
import logging
import os

LOG_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "logs"))
LOG_FILE = os.path.join(LOG_DIR, "terminal_output.log")
logger = logging.getLogger(__name__)


def log_print(*args, level="info", **kwargs):
    message = " ".join(str(arg) for arg in args)
    # Preserve legacy CLI output. Process entrypoints own logging configuration.
    print(message, **kwargs)
    numeric_level = {"debug": logging.DEBUG, "info": logging.INFO,
                     "warning": logging.WARNING, "error": logging.ERROR}.get(level, logging.INFO)
    logger.log(numeric_level, message)
