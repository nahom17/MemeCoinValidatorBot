"""Singleton worker lifecycle, independent of the dashboard WSGI lifecycle."""

import json
import logging
import os
import queue
import signal
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

logger = logging.getLogger(__name__)
SHUTDOWN_TIMEOUT = 10.0
POLL_INTERVAL = 0.1
HEARTBEAT_INTERVAL = 1.0
# If embedded use leaves a timed-out thread alive, retain its lock until process
# exit. Releasing it early would allow a second worker to race that thread.
_RETAINED_LOCKS = []


@contextmanager
def _shutdown_signals(stop_event):
    previous = {}

    def request_stop(signum, frame):
        logger.info("Shutdown requested by signal %s", signum)
        stop_event.set()

    try:
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGINT, signal.SIGTERM):
                previous[signum] = signal.signal(signum, request_stop)
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


@contextmanager
def _worker_lock(state_path):
    """Nonblocking flock on Linux/POSIX, or a one-byte msvcrt lock on Windows."""
    path = Path(state_path).with_suffix(".worker.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR, 0o600), "r+b")
    acquired = False
    lease = {"retain": False}
    try:
        if os.name == "posix":
            import fcntl

            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise RuntimeError("Another worker already owns this state database") from error
            unlock = lambda: fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        elif os.name == "nt":
            import msvcrt

            if os.fstat(handle.fileno()).st_size == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as error:
                raise RuntimeError("Another worker already owns this state database") from error

            def unlock():
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            raise RuntimeError("This platform does not support an exclusive worker lock")
        acquired = True
        yield lease
    finally:
        if acquired and lease["retain"]:
            _RETAINED_LOCKS.append(handle)
        else:
            try:
                if acquired:
                    unlock()
            finally:
                handle.close()


def _write_heartbeat(settings, status, threads):
    """Atomically publish liveness only; no credentials or trading data are stored."""
    path = Path(settings.state_path).with_suffix(".heartbeat.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    components = {thread.name.removeprefix("worker-"): thread.is_alive() for thread in threads}
    payload = {
        "status": status,
        "healthy": status == "running" and len(components) == 2 and all(components.values()),
        "pid": os.getpid(),
        "mode": settings.mode,
        "updated_at": time.time(),
        "components": components,
    }
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent,
            prefix=path.name + ".", suffix=".tmp", delete=False,
        ) as handle:
            temporary = Path(handle.name)
            json.dump(payload, handle)
            handle.write("\n")
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _run_components(settings, stop_event, lease):
    failures = queue.Queue(maxsize=2)
    threads = []
    failed = False

    def supervise(name, target):
        try:
            target()
        except BaseException as error:  # noqa: BLE001 -- SystemExit is a component failure too.
            failures.put_nowait((name, error))
            stop_event.set()
        else:
            if not stop_event.is_set():
                failures.put_nowait((name, RuntimeError("Component returned before shutdown")))
                stop_event.set()

    try:
        _write_heartbeat(settings, "starting", threads)
        # Import only after config validation and exclusive lock acquisition.
        from bot.scanner import run_scanner
        from bot.scheduler import handle_token_callback, start_scheduler

        logger.info("Starting worker components (mode=%s)", settings.mode)
        targets = (
            ("scheduler", lambda: start_scheduler(stop_event=stop_event)),
            ("scanner", lambda: run_scanner(handle_token_callback, stop_event=stop_event)),
        )
        for name, target in targets:
            if stop_event.is_set():
                break
            thread = threading.Thread(
                target=supervise, args=(name, target),
                name="worker-" + name, daemon=True,
            )
            thread.start()
            threads.append(thread)
        next_heartbeat = 0.0
        while not stop_event.is_set():
            now = time.monotonic()
            if now >= next_heartbeat:
                _write_heartbeat(settings, "running", threads)
                next_heartbeat = now + HEARTBEAT_INTERVAL
            stop_event.wait(POLL_INTERVAL)
    except BaseException as error:
        failed = True
        logger.error("Worker supervisor failed", exc_info=(type(error), error, error.__traceback__))
    finally:
        stop_event.set()
        deadline = time.monotonic() + SHUTDOWN_TIMEOUT
        for thread in threads:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        for thread in threads:
            if thread.is_alive():
                failed = True
                lease["retain"] = True
                logger.error("Worker shutdown timed out for %s", thread.name)
        while not failures.empty():
            name, error = failures.get_nowait()
            failed = True
            logger.error(
                "%s component failed; worker is not healthy", name,
                exc_info=(type(error), error, error.__traceback__),
            )
        try:
            _write_heartbeat(settings, "failed" if failed else "stopped", threads)
        except Exception:
            failed = True
            logger.exception("Failed to publish final worker heartbeat")

    if failed:
        return 1
    logger.info("Worker stopped cleanly")
    return 0


def run_worker(stop_event=None):
    """Validate settings and supervise both components; return the process status.

    Heartbeat health represents component liveness, not trading or feed readiness.
    Startup errors, unexpected component exits, and shutdown timeouts return 1.
    """
    stop_event = stop_event if stop_event is not None else threading.Event()
    with _shutdown_signals(stop_event):
        try:
            from bot.config import get_settings

            settings = get_settings()
            if settings.mode == "live":
                settings.validate_live()
            if stop_event.is_set():
                return 0
            with _worker_lock(settings.state_path) as lease:
                return _run_components(settings, stop_event, lease)
        except Exception:
            logger.exception("Worker configuration, locking, or startup failed")
            return 1


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    return run_worker()


if __name__ == "__main__":
    raise SystemExit(main())
