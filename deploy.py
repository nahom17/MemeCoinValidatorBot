"""Container entry point: supervise independent Gunicorn and worker processes."""

import logging
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from bot.runtime import _shutdown_signals

logger = logging.getLogger(__name__)
SHUTDOWN_TIMEOUT = 15.0
POLL_INTERVAL = 0.2


def _positive_integer(name, default, maximum):
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError as error:
        raise ValueError(f"{name} must be an integer") from error
    if not 1 <= value <= maximum:
        raise ValueError(f"{name} must be between 1 and {maximum}")
    return value


def _signal_child(process, signum):
    try:
        if os.name == "posix":
            # Each child has a new session; include Gunicorn's grandchildren.
            os.killpg(process.pid, signum)
        elif process.poll() is None:
            if signum == signal.SIGTERM:
                process.terminate()
            else:
                process.kill()
    except ProcessLookupError:
        pass
    except OSError:
        logger.exception("Failed to signal deployment child %s", process.pid)


def _stop_children(children):
    clean = True
    for name, process in children:
        _signal_child(process, signal.SIGTERM)
    deadline = time.monotonic() + SHUTDOWN_TIMEOUT
    for name, process in children:
        try:
            process.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            clean = False
            logger.error("%s did not stop in time; killing its process group", name)
            _signal_child(process, signal.SIGKILL)
            try:
                process.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                logger.error("%s could not be reaped after forced shutdown", name)
            except OSError:
                logger.exception("Failed to reap %s after forced shutdown", name)
        except OSError:
            clean = False
            logger.exception("Failed to wait for %s shutdown", name)
    return clean


def main(stop_event=None):
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    stop_event = stop_event if stop_event is not None else threading.Event()
    children = []
    result = 0
    with _shutdown_signals(stop_event):
        try:
            port = _positive_integer("PORT", 8080, 65535)
            workers = _positive_integer("WEB_CONCURRENCY", 2, 128)
            root = Path(__file__).resolve().parent
            commands = (
                ("web", [sys.executable, "-m", "gunicorn", "wsgi:app", "--bind",
                         f"0.0.0.0:{port}", "--workers", str(workers), "--timeout", "120"]),
                ("worker", [sys.executable, str(root / "run.py")]),
            )
            for name, command in commands:
                if stop_event.is_set():
                    break
                process = subprocess.Popen(
                    command, cwd=root, start_new_session=(os.name == "posix"),
                )
                children.append((name, process))
                logger.info("Launched %s process (pid=%s)", name, process.pid)
            while not stop_event.is_set():
                for name, process in children:
                    returncode = process.poll()
                    if returncode is not None:
                        logger.error("%s process exited unexpectedly (status=%s)", name, returncode)
                        result = returncode if returncode > 0 else 1
                        stop_event.set()
                        break
                stop_event.wait(POLL_INTERVAL)
        except Exception:
            result = 1
            stop_event.set()
            logger.exception("Deployment startup or supervision failed")
        finally:
            stop_event.set()
            if not _stop_children(children):
                result = result or 1
    return result


if __name__ == "__main__":
    raise SystemExit(main())
