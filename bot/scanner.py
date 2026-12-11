"""PumpPortal discovery only; trading decisions belong to the callback owner.

``run_scanner`` is a blocking component. Socket callbacks only parse and enqueue
messages; one bounded worker invokes the callback off the socket thread.
"""

import json
import logging
import queue
import threading
import time
from collections import OrderedDict

import websocket

logger = logging.getLogger(__name__)

WEBSOCKET_ENDPOINTS = ["wss://pumpportal.fun/api/data"]
CALLBACK_QUEUE_SIZE = 256
DEDUP_CACHE_SIZE = 4096
DEDUP_TTL_SECONDS = 300.0
MAX_MESSAGE_BYTES = 65536
RECONNECT_DELAY = 1.0
MAX_RECONNECT_DELAY = 30.0
SHUTDOWN_TIMEOUT = 5.0
POLL_INTERVAL = 0.1


def parse_token_message(message):
    """Normalize flat create events and legacy nested new_token events.

    Acknowledgements and trade events are ignored. Original fields are retained;
    transaction amounts are never invented as liquidity.
    """
    if not isinstance(message, (str, bytes)) or len(message) > MAX_MESSAGE_BYTES:
        logger.warning("Ignoring invalid or oversized scanner message")
        return None
    try:
        data = json.loads(message)
    except (ValueError, TypeError, UnicodeDecodeError):
        logger.warning("Ignoring malformed scanner JSON")
        return None
    if not isinstance(data, dict):
        return None
    if data.get("txType") == "create":
        token_info = data
    elif data.get("type") == "new_token":
        token_info = data.get("data")
    else:
        return None
    if not isinstance(token_info, dict):
        logger.warning("Ignoring new-token event without an object payload")
        return None
    mint = token_info.get("mint")
    if not isinstance(mint, str) or not mint.strip():
        logger.warning("Ignoring new-token event without a mint")
        return None
    token = dict(token_info)
    token["mint"] = mint.strip()
    symbol = token.get("symbol")
    if not isinstance(symbol, str) or not symbol.strip():
        token["symbol"] = token["mint"][:5]
    if "creator" not in token and isinstance(token.get("traderPublicKey"), str):
        token["creator"] = token["traderPublicKey"]
    return token


class _TokenDispatcher:
    """One callback worker with non-blocking admission and bounded deduplication."""

    def __init__(self, callback, stop_event):
        self.callback = callback
        self.stop_event = stop_event
        self.tokens = queue.Queue(maxsize=CALLBACK_QUEUE_SIZE)
        self.seen = OrderedDict()
        self.lock = threading.Lock()
        self.failure = None
        self.thread = threading.Thread(
            target=self._run, name="scanner-callback", daemon=True
        )

    def submit(self, token):
        if self.stop_event.is_set():
            return False
        now = time.monotonic()
        mint = token["mint"]
        # The lock protects only memory operations, never user callbacks.
        with self.lock:
            while self.seen:
                _, oldest = next(iter(self.seen.items()))
                if now - oldest < DEDUP_TTL_SECONDS:
                    break
                self.seen.popitem(last=False)
            if mint in self.seen:
                return False
            try:
                self.tokens.put_nowait(token)
            except queue.Full:
                logger.warning("Scanner callback queue full; dropping mint %s", mint)
                return False
            # Full-queue drops remain eligible for later redelivery.
            self.seen[mint] = now
            while len(self.seen) > DEDUP_CACHE_SIZE:
                self.seen.popitem(last=False)
        return True

    def _run(self):
        try:
            while not self.stop_event.is_set():
                try:
                    token = self.tokens.get(timeout=POLL_INTERVAL)
                except queue.Empty:
                    continue
                try:
                    if not self.stop_event.is_set():
                        self.callback(token)
                except Exception:
                    logger.exception("Token callback failed for mint %s", token["mint"])
                finally:
                    self.tokens.task_done()
        except BaseException as error:
            self.failure = error
            logger.exception("Scanner callback worker terminated unexpectedly")


def _close_socket(socket):
    if socket is not None:
        try:
            socket.close()
        except Exception:
            logger.exception("Failed to close scanner socket")


def run_scanner(on_token_callback, stop_event=None):
    """Run discovery until stopped with exactly one iterative reconnect loop.

    Per-token callback errors are logged and isolated. Fatal worker failures and
    incomplete shutdown raise so the runtime can exit nonzero. Callbacks should
    themselves bound network operations and observe the runtime shutdown event.
    """
    if not callable(on_token_callback):
        raise TypeError("on_token_callback must be callable")
    stop_event = stop_event if stop_event is not None else threading.Event()
    if stop_event.is_set():
        return
    from bot.config import get_settings

    settings = get_settings()
    configured_endpoint = getattr(settings, "websocket_url", None)
    endpoints = [configured_endpoint] if configured_endpoint else WEBSOCKET_ENDPOINTS
    if not endpoints:
        raise ValueError("At least one scanner endpoint is required")

    dispatcher = _TokenDispatcher(on_token_callback, stop_event)
    active_socket = [None]
    monitor_stop = threading.Event()
    worker_failed = threading.Event()

    def on_message(socket, message):
        if stop_event.is_set():
            return
        token = parse_token_message(message)
        if token is not None:
            # The scheduler rejects stale queued events using this trusted stamp.
            token["received_at"] = time.time()
            dispatcher.submit(token)

    def on_open(socket):
        if stop_event.is_set():
            _close_socket(socket)
            return
        try:
            socket.send(json.dumps({"method": "subscribeNewToken"}))
        except Exception:
            logger.exception("New-token subscription failed")
            _close_socket(socket)
            return
        logger.info("Scanner connected and subscribed to new tokens")

    def on_error(socket, error):
        logger.warning("Scanner WebSocket error: %s", error)
        _close_socket(socket)

    def on_close(socket, status_code, message):
        # Only the outer loop reconnects, never a socket callback.
        logger.info("Scanner socket closed (status=%s)", status_code)

    def monitor():
        while not monitor_stop.wait(POLL_INTERVAL):
            if not dispatcher.thread.is_alive() and not stop_event.is_set():
                worker_failed.set()
                stop_event.set()
            if stop_event.is_set() or worker_failed.is_set():
                # Repeat until run_forever exits, covering shutdown during connect.
                _close_socket(active_socket[0])

    monitor_thread = threading.Thread(
        target=monitor, name="scanner-stop-monitor", daemon=True
    )
    previous_timeout = websocket.getdefaulttimeout()
    try:
        # WebSocketApp has no per-instance connect timeout. This singleton scanner
        # temporarily bounds the library default and restores it during cleanup.
        websocket.setdefaulttimeout(getattr(settings, "http_timeout", 5.0))
        dispatcher.thread.start()
        monitor_thread.start()
        attempt = 0
        while not stop_event.is_set():
            if worker_failed.is_set() or dispatcher.failure is not None:
                raise RuntimeError("Scanner callback worker failed") from dispatcher.failure
            endpoint = endpoints[attempt % len(endpoints)]
            socket = None
            try:
                socket = websocket.WebSocketApp(
                    endpoint,
                    on_message=on_message,
                    on_error=on_error,
                    on_open=on_open,
                    on_close=on_close,
                )
                active_socket[0] = socket
                if not stop_event.is_set() and not worker_failed.is_set():
                    socket.run_forever(reconnect=0)
            except Exception:
                logger.exception("Scanner connection attempt failed")
            finally:
                _close_socket(socket)
                active_socket[0] = None
            if worker_failed.is_set() or dispatcher.failure is not None:
                raise RuntimeError("Scanner callback worker failed") from dispatcher.failure
            if stop_event.is_set():
                break
            delay = min(RECONNECT_DELAY * (2 ** min(attempt, 10)), MAX_RECONNECT_DELAY)
            attempt += 1
            logger.info("Scanner reconnecting in %.1f seconds", delay)
            stop_event.wait(delay)
        if worker_failed.is_set() or dispatcher.failure is not None:
            raise RuntimeError("Scanner callback worker failed") from dispatcher.failure
    finally:
        stop_event.set()
        _close_socket(active_socket[0])
        monitor_stop.set()
        if monitor_thread.ident is not None:
            monitor_thread.join(timeout=SHUTDOWN_TIMEOUT)
        if dispatcher.thread.ident is not None:
            dispatcher.thread.join(timeout=SHUTDOWN_TIMEOUT)
        websocket.setdefaulttimeout(previous_timeout)
        if monitor_thread.is_alive() or dispatcher.thread.is_alive():
            raise RuntimeError("Scanner shutdown timed out; a callback may still be running")
