"""Offline lifecycle tests: no wallet, RPC, WebSocket, or service is started."""

import json
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

import deploy
from bot import runtime, scanner


@pytest.fixture(autouse=True)
def offline_environment(monkeypatch, tmp_path):
    def forbidden(*args, **kwargs):
        raise AssertionError("A real network connection or service launch is forbidden")

    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(scanner.websocket, "WebSocketApp", forbidden)
    monkeypatch.setattr(deploy.subprocess, "Popen", forbidden)
    # Windows has no killpg; still install the offline guard on every platform.
    monkeypatch.setattr(deploy.os, "killpg", forbidden, raising=False)
    settings = SimpleNamespace(
        mode="paper", state_path=tmp_path / "positions.sqlite3",
        websocket_url="wss://offline.invalid/api/data",
        validate_live=forbidden,
    )
    config = ModuleType("bot.config")
    config.get_settings = lambda: settings
    monkeypatch.setitem(sys.modules, "bot.config", config)
    scheduler = ModuleType("bot.scheduler")
    scheduler.handle_token_callback = lambda token: None
    scheduler.start_scheduler = forbidden
    monkeypatch.setitem(sys.modules, "bot.scheduler", scheduler)
    monkeypatch.setattr(scanner, "POLL_INTERVAL", 0.005)
    monkeypatch.setattr(scanner, "RECONNECT_DELAY", 0.0)
    monkeypatch.setattr(runtime, "POLL_INTERVAL", 0.005)
    monkeypatch.setattr(deploy, "POLL_INTERVAL", 0.005)
    return SimpleNamespace(settings=settings, config=config, scheduler=scheduler)


def test_offline_fixture_handles_missing_killpg(monkeypatch, tmp_path):
    monkeypatch.delattr(deploy.os, "killpg")
    offline_environment.__wrapped__(monkeypatch, tmp_path)
    with pytest.raises(AssertionError, match="service launch is forbidden"):
        deploy.os.killpg(100001, signal.SIGTERM)


def install_socket(monkeypatch, script):
    instances = []

    class FakeSocket:
        def __init__(self, endpoint, **callbacks):
            self.endpoint = endpoint
            self.callbacks = callbacks
            self.sent = []
            self.closed = threading.Event()
            instances.append(self)

        def send(self, message):
            self.sent.append(json.loads(message))

        def run_forever(self, **kwargs):
            assert kwargs == {"reconnect": 0}
            script(self, len(instances))

        def close(self):
            self.closed.set()
            self.callbacks["on_close"](self, 1000, "offline close")

        def open(self):
            self.callbacks["on_open"](self)

        def message(self, payload):
            self.callbacks["on_message"](self, json.dumps(payload))

    monkeypatch.setattr(scanner.websocket, "WebSocketApp", FakeSocket)
    return instances


@pytest.mark.parametrize("payload", [
    None, [], 7, {}, {"message": "subscribed"},
    {"txType": "buy", "mint": "ignored"},
    {"txType": "sell", "mint": "ignored"},
    {"txType": "create"}, {"txType": "create", "mint": " "},
    {"txType": "create", "mint": 12},
    {"type": "new_token", "data": None},
    {"type": "new_token", "data": []},
])
def test_ignores_non_creation_or_invalid_payload(payload):
    assert scanner.parse_token_message(json.dumps(payload)) is None


@pytest.mark.parametrize("message", ["not json", b"\xff", "{" * 70000, None])
def test_ignores_malformed_and_oversized_messages(message):
    assert scanner.parse_token_message(message) is None


def test_parses_flat_creation_without_inventing_liquidity():
    token = scanner.parse_token_message(json.dumps({
        "txType": "create", "mint": " mint123 ", "symbol": "MEME",
        "traderPublicKey": "creator123", "solAmount": 5,
        "marketCapSol": 12, "uri": "https://offline.invalid/token",
    }))
    assert token["mint"] == "mint123"
    assert token["symbol"] == "MEME"
    assert token["creator"] == "creator123"
    assert token["solAmount"] == 5
    assert "liquidity" not in token
    assert "sol_raised" not in token


def test_parses_legacy_nested_creation():
    token = scanner.parse_token_message(json.dumps({
        "type": "new_token", "data": {"mint": "abcdef", "sol_raised": 3},
    }))
    assert token == {"mint": "abcdef", "symbol": "abcde", "sol_raised": 3}


def test_queue_and_dedup_are_bounded(monkeypatch, caplog):
    monkeypatch.setattr(scanner, "CALLBACK_QUEUE_SIZE", 2)
    monkeypatch.setattr(scanner, "DEDUP_CACHE_SIZE", 2)
    dispatcher = scanner._TokenDispatcher(lambda token: None, threading.Event())
    assert dispatcher.submit({"mint": "a"})
    assert not dispatcher.submit({"mint": "a"})
    assert dispatcher.submit({"mint": "b"})
    assert not dispatcher.submit({"mint": "c"})
    assert "c" not in dispatcher.seen
    assert dispatcher.tokens.qsize() == 2
    assert "queue full" in caplog.text
    dispatcher.tokens.get_nowait()
    dispatcher.tokens.task_done()
    assert dispatcher.submit({"mint": "c"})
    assert list(dispatcher.seen) == ["b", "c"]


def test_dedup_expires_and_evicted_tokens_can_return(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(scanner.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(scanner, "DEDUP_TTL_SECONDS", 10.0)
    dispatcher = scanner._TokenDispatcher(lambda token: None, threading.Event())
    assert dispatcher.submit({"mint": "a"})
    clock[0] = 9.0
    assert not dispatcher.submit({"mint": "a"})
    clock[0] = 10.0
    assert dispatcher.submit({"mint": "a"})
    assert len(dispatcher.seen) == 1


def test_callback_errors_are_logged_and_worker_continues(caplog):
    stop = threading.Event()
    done = threading.Event()
    seen = []

    def callback(token):
        seen.append(token["mint"])
        if token["mint"] == "bad":
            raise ValueError("callback test failure")
        done.set()

    dispatcher = scanner._TokenDispatcher(callback, stop)
    dispatcher.thread.start()
    try:
        dispatcher.submit({"mint": "bad"})
        dispatcher.submit({"mint": "good"})
        assert done.wait(1)
        assert dispatcher.thread.is_alive()
        assert seen == ["bad", "good"]
        assert "callback test failure" in caplog.text
    finally:
        stop.set()
        dispatcher.thread.join(1)
    assert not dispatcher.thread.is_alive()


def test_subscribes_on_every_open_and_reconnects_iteratively(monkeypatch, caplog):
    stop = threading.Event()
    delivered = threading.Event()
    tokens = []
    active = [0]

    def callback(token):
        tokens.append(token)
        delivered.set()

    def script(ws, attempt):
        active[0] += 1
        assert active[0] == 1, "Reconnect must not occur inside on_close"
        ws.open()
        ws.message({"txType": "create", "mint": "same-mint"})
        assert delivered.wait(1)
        ws.callbacks["on_close"](ws, 1000, "normal")
        active[0] -= 1
        if attempt == 25:
            stop.set()

    instances = install_socket(monkeypatch, script)
    scanner.run_scanner(callback, stop_event=stop)
    assert len(instances) == 25
    assert all(ws.sent == [{"method": "subscribeNewToken"}] for ws in instances)
    assert all(ws.endpoint == "wss://offline.invalid/api/data" for ws in instances)
    assert len(tokens) == 1


def test_socket_callback_never_waits_for_user_callback(monkeypatch):
    stop = threading.Event()
    entered = threading.Event()
    release = threading.Event()
    delivered = threading.Event()

    def callback(token):
        if token["mint"] == "slow":
            entered.set()
            release.wait(2)
        else:
            delivered.set()

    def script(ws, attempt):
        ws.open()
        ws.message({"txType": "create", "mint": "slow"})
        assert entered.wait(1)
        before = time.monotonic()
        ws.message({"type": "new_token", "data": {"mint": "next"}})
        assert time.monotonic() - before < 0.5
        release.set()
        assert delivered.wait(1)
        stop.set()

    install_socket(monkeypatch, script)
    try:
        scanner.run_scanner(callback, stop)
    finally:
        release.set()
        stop.set()


def test_stop_event_closes_an_active_socket(monkeypatch):
    stop = threading.Event()
    opened = threading.Event()
    errors = []

    def script(ws, attempt):
        ws.open()
        opened.set()
        assert ws.closed.wait(1)

    instances = install_socket(monkeypatch, script)

    def run():
        try:
            scanner.run_scanner(lambda token: None, stop)
        except RuntimeError as error:
            errors.append(error)

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert opened.wait(1)
        stop.set()
        thread.join(1)
        assert not thread.is_alive()
        assert instances[0].closed.is_set()
        assert not errors
    finally:
        stop.set()
        thread.join(2)


def test_reconnect_backoff_is_interruptible(monkeypatch):
    stop = threading.Event()
    disconnected = threading.Event()
    monkeypatch.setattr(scanner, "RECONNECT_DELAY", 30.0)

    def script(ws, attempt):
        ws.open()
        disconnected.set()

    instances = install_socket(monkeypatch, script)
    thread = threading.Thread(target=scanner.run_scanner, args=(lambda token: None, stop))
    thread.start()
    try:
        assert disconnected.wait(1)
        stop.set()
        thread.join(1)
        assert not thread.is_alive()
        assert len(instances) == 1
    finally:
        stop.set()
        thread.join(2)


def test_fatal_callback_worker_failure_reaches_supervisor(monkeypatch):
    def callback(token):
        raise SystemExit("fatal callback test")

    def script(ws, attempt):
        ws.open()
        ws.message({"txType": "create", "mint": "fatal"})
        assert ws.closed.wait(1)

    install_socket(monkeypatch, script)
    with pytest.raises(RuntimeError, match="callback worker failed"):
        scanner.run_scanner(callback, threading.Event())


def test_scanner_rejects_invalid_callback_and_honors_preexisting_stop():
    with pytest.raises(TypeError):
        scanner.run_scanner(None)
    stop = threading.Event()
    stop.set()
    assert scanner.run_scanner(lambda token: None, stop) is None


def test_runtime_validates_config_without_starting_components(offline_environment, caplog):
    def invalid():
        raise ValueError("invalid test settings")

    offline_environment.config.get_settings = invalid
    assert runtime.run_worker() == 1
    assert "invalid test settings" in caplog.text
    assert not offline_environment.settings.state_path.with_suffix(".heartbeat.json").exists()


def test_paper_mode_does_not_validate_live_or_require_key(offline_environment):
    stop = threading.Event()
    stop.set()
    assert runtime.run_worker(stop) == 0


def test_live_mode_explicitly_validates_before_startup(offline_environment):
    calls = []
    offline_environment.settings.mode = "live"
    offline_environment.settings.validate_live = lambda: calls.append("validated")
    stop = threading.Event()
    stop.set()
    assert runtime.run_worker(stop) == 0
    assert calls == ["validated"]


def test_live_validation_failure_stops_startup(offline_environment, caplog):
    offline_environment.settings.mode = "live"

    def invalid():
        raise ValueError("live gate closed")

    offline_environment.settings.validate_live = invalid
    assert runtime.run_worker() == 1
    assert "live gate closed" in caplog.text


def test_runtime_starts_both_components_concurrently(monkeypatch, offline_environment):
    stop = threading.Event()
    scheduler_started = threading.Event()
    scanner_started = threading.Event()
    received = []

    def scheduler(stop_event):
        received.append(stop_event)
        scheduler_started.set()
        assert scanner_started.wait(1)
        stop_event.set()

    def discovery(callback, stop_event):
        assert callback is offline_environment.scheduler.handle_token_callback
        received.append(stop_event)
        scanner_started.set()
        assert scheduler_started.wait(1)
        stop_event.wait(1)

    offline_environment.scheduler.start_scheduler = scheduler
    monkeypatch.setattr(scanner, "run_scanner", discovery)
    assert runtime.run_worker(stop) == 0
    assert received == [stop, stop]
    heartbeat = json.loads(offline_environment.settings.state_path.with_suffix(".heartbeat.json").read_text())
    assert heartbeat["status"] == "stopped"
    assert heartbeat["healthy"] is False
    assert heartbeat["components"] == {"scanner": False, "scheduler": False}


@pytest.mark.parametrize("component", ["scheduler", "scanner"])
def test_component_exception_returns_failure(monkeypatch, offline_environment, caplog, component):
    scheduler_started = threading.Event()
    scanner_started = threading.Event()

    def scheduler(stop_event):
        scheduler_started.set()
        assert scanner_started.wait(1)
        if component == "scheduler":
            raise ValueError("scheduler test exception")
        stop_event.wait(1)

    def discovery(callback, stop_event):
        scanner_started.set()
        assert scheduler_started.wait(1)
        if component == "scanner":
            raise ValueError("scanner test exception")
        stop_event.wait(1)

    offline_environment.scheduler.start_scheduler = scheduler
    monkeypatch.setattr(scanner, "run_scanner", discovery)
    assert runtime.run_worker() == 1
    assert component + " component failed" in caplog.text
    heartbeat = json.loads(offline_environment.settings.state_path.with_suffix(".heartbeat.json").read_text())
    assert heartbeat["status"] == "failed"
    assert heartbeat["healthy"] is False


def test_unexpected_component_return_is_not_ready(monkeypatch, offline_environment, caplog):
    started = threading.Event()

    def scheduler(stop_event):
        assert started.wait(1)

    def discovery(callback, stop_event):
        started.set()
        stop_event.wait(1)

    offline_environment.scheduler.start_scheduler = scheduler
    monkeypatch.setattr(scanner, "run_scanner", discovery)
    assert runtime.run_worker() == 1
    assert "Component returned before shutdown" in caplog.text
    assert "ready" not in caplog.text.lower()


def test_worker_lock_is_exclusive_and_released(tmp_path):
    path = tmp_path / "state.sqlite3"
    with (
        runtime._worker_lock(path),
        pytest.raises(RuntimeError, match="Another worker"),
        runtime._worker_lock(path),
    ):
        pytest.fail("A second worker acquired the lock")
    with runtime._worker_lock(path):
        pass
    assert path.with_suffix(".worker.lock").exists()


def test_second_runtime_cannot_start_components(monkeypatch, offline_environment):
    started = threading.Event()
    stop = threading.Event()
    calls = []
    result = []

    def scheduler(stop_event):
        calls.append("scheduler")
        started.set()
        stop_event.wait(2)

    def discovery(callback, stop_event):
        calls.append("scanner")
        stop_event.wait(2)

    offline_environment.scheduler.start_scheduler = scheduler
    monkeypatch.setattr(scanner, "run_scanner", discovery)
    thread = threading.Thread(target=lambda: result.append(runtime.run_worker(stop)))
    thread.start()
    try:
        assert started.wait(1)
        assert runtime.run_worker() == 1
        stop.set()
        thread.join(1)
        assert result == [0]
        assert calls.count("scheduler") == 1
        assert calls.count("scanner") <= 1
    finally:
        stop.set()
        thread.join(2)


def test_heartbeat_is_atomic_and_excludes_secrets(offline_environment):
    settings = offline_environment.settings
    settings.private_key = "never-publish-private-key"
    settings.rpc_url = "https://offline.invalid/never-publish-api-key"
    settings.webhook_secret = "never-publish-webhook-secret"
    runtime._write_heartbeat(settings, "starting", [])
    path = settings.state_path.with_suffix(".heartbeat.json")
    content = path.read_text()
    data = json.loads(content)
    assert data["status"] == "starting"
    assert data["healthy"] is False
    assert data["mode"] == "paper"
    assert data["updated_at"] <= time.time()
    assert "never-publish" not in content
    assert not list(path.parent.glob("*.tmp"))


def test_heartbeat_is_refreshed_while_components_live(monkeypatch, offline_environment):
    stop = threading.Event()
    refreshed = threading.Event()
    statuses = []
    original = runtime._write_heartbeat
    result = []

    def heartbeat(settings, status, threads):
        original(settings, status, threads)
        statuses.append(status)
        if statuses.count("running") >= 2:
            refreshed.set()

    def scheduler(stop_event):
        stop_event.wait(2)

    def discovery(callback, stop_event):
        stop_event.wait(2)

    offline_environment.scheduler.start_scheduler = scheduler
    monkeypatch.setattr(scanner, "run_scanner", discovery)
    monkeypatch.setattr(runtime, "_write_heartbeat", heartbeat)
    monkeypatch.setattr(runtime, "HEARTBEAT_INTERVAL", 0.01)
    thread = threading.Thread(target=lambda: result.append(runtime.run_worker(stop)))
    thread.start()
    try:
        assert refreshed.wait(1)
        data = json.loads(offline_environment.settings.state_path.with_suffix(".heartbeat.json").read_text())
        assert data["healthy"] is True
        assert data["components"] == {"scheduler": True, "scanner": True}
        stop.set()
        thread.join(1)
        assert result == [0]
        assert statuses[-1] == "stopped"
    finally:
        stop.set()
        thread.join(2)


def test_sigterm_requests_clean_shutdown_and_restores_handlers(monkeypatch, offline_environment):
    handlers = {}
    old = {signal.SIGINT: object(), signal.SIGTERM: object()}
    changes = []
    started = threading.Event()

    def register(signum, handler):
        changes.append((signum, handler))
        previous = handlers.get(signum, old[signum])
        handlers[signum] = handler
        return previous

    def scheduler(stop_event):
        assert started.wait(1)
        handlers[signal.SIGTERM](signal.SIGTERM, None)
        stop_event.wait(1)

    def discovery(callback, stop_event):
        started.set()
        stop_event.wait(1)

    monkeypatch.setattr(runtime.signal, "signal", register)
    offline_environment.scheduler.start_scheduler = scheduler
    monkeypatch.setattr(scanner, "run_scanner", discovery)
    assert runtime.run_worker() == 0
    assert len(changes) == 4
    assert handlers == old


def test_shutdown_timeout_is_failure_and_retains_singleton_lock(monkeypatch, offline_environment, caplog):
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def scheduler(stop_event):
        started.set()
        release.wait(2)
        finished.set()

    def discovery(callback, stop_event):
        assert started.wait(1)
        stop_event.set()

    offline_environment.scheduler.start_scheduler = scheduler
    monkeypatch.setattr(scanner, "run_scanner", discovery)
    monkeypatch.setattr(runtime, "SHUTDOWN_TIMEOUT", 0.01)
    retained_before = len(runtime._RETAINED_LOCKS)
    try:
        assert runtime.run_worker() == 1
        assert "shutdown timed out" in caplog.text
        with (
            pytest.raises(RuntimeError, match="Another worker"),
            runtime._worker_lock(offline_environment.settings.state_path),
        ):
            pass
    finally:
        release.set()
        assert finished.wait(1)
        # Closing the handle releases both POSIX flock and Windows byte locks.
        # Test-only cleanup after the ignored-stop thread has actually finished.
        while len(runtime._RETAINED_LOCKS) > retained_before:
            handle = runtime._RETAINED_LOCKS.pop()
            handle.close()


class FakeProcess:
    def __init__(self, pid, returncode=None):
        self.pid = pid
        self.returncode = returncode
        self.waits = []

    def poll(self):
        return self.returncode

    def wait(self, timeout):
        self.waits.append(timeout)
        return self.returncode or 0


def test_deploy_separates_worker_from_web_and_honors_port(monkeypatch):
    stop = threading.Event()
    launched = []
    signaled = []

    def launch(command, **kwargs):
        process = FakeProcess(len(launched) + 100000)
        launched.append((command, kwargs, process))
        if len(launched) == 2:
            stop.set()
        return process

    monkeypatch.setenv("PORT", "4321")
    monkeypatch.setenv("WEB_CONCURRENCY", "3")
    monkeypatch.setattr(deploy.subprocess, "Popen", launch)
    monkeypatch.setattr(deploy, "_signal_child", lambda process, sig: signaled.append((process.pid, sig)))
    assert deploy.main(stop) == 0
    assert len(launched) == 2
    web, worker = launched
    assert web[0][1:4] == ["-m", "gunicorn", "wsgi:app"]
    assert "0.0.0.0:4321" in web[0]
    assert web[0][web[0].index("--workers") + 1] == "3"
    assert Path(worker[0][1]).name == "run.py"
    assert len(worker[0]) == 2
    assert all(item[1]["start_new_session"] == (deploy.os.name == "posix") for item in launched)
    assert len(signaled) == 2
    assert all(item[2].waits for item in launched)


@pytest.mark.parametrize("status, expected", [(0, 1), (4, 4), (-15, 1)])
def test_deploy_child_exit_stops_partner(monkeypatch, status, expected):
    processes = [FakeProcess(100001), FakeProcess(100002, status)]
    launched = []
    signaled = []

    def launch(*args, **kwargs):
        process = processes[len(launched)]
        launched.append(process)
        return process

    monkeypatch.setattr(deploy.subprocess, "Popen", launch)
    monkeypatch.setattr(deploy, "_signal_child", lambda process, sig: signaled.append((process.pid, sig)))
    assert deploy.main() == expected
    assert len(signaled) == 2
    assert all(process.waits for process in processes)


def test_deploy_startup_failure_stops_existing_child(monkeypatch, caplog):
    process = FakeProcess(100001)
    calls = []
    signaled = []

    def launch(*args, **kwargs):
        calls.append(args)
        if len(calls) == 2:
            raise OSError("offline spawn failure")
        return process

    monkeypatch.setattr(deploy.subprocess, "Popen", launch)
    monkeypatch.setattr(deploy, "_signal_child", lambda child, sig: signaled.append(sig))
    assert deploy.main() == 1
    assert signaled == [signal.SIGTERM]
    assert process.waits
    assert "offline spawn failure" in caplog.text


def test_deploy_kills_a_child_that_ignores_shutdown(monkeypatch):
    signals = []
    # This is a mocked POSIX deployment test, not a real Windows process launch.
    # Use a sentinel without adding SIGKILL to the host's global signal module.
    kill_signal = object()
    monkeypatch.setattr(deploy, "signal", SimpleNamespace(
        SIGTERM=signal.SIGTERM, SIGKILL=kill_signal,
    ))

    class UnresponsiveProcess(FakeProcess):
        def wait(self, timeout):
            self.waits.append(timeout)
            if len(self.waits) == 1:
                raise subprocess.TimeoutExpired("fake", timeout)
            return -9

    process = UnresponsiveProcess(100001)
    monkeypatch.setattr(deploy, "_signal_child", lambda child, sig: signals.append(sig))
    assert deploy._stop_children([("worker", process)]) is False
    assert signals == [signal.SIGTERM, kill_signal]
    assert len(process.waits) == 2


@pytest.mark.parametrize("value", ["not-a-port", "0", "65536"])
def test_deploy_rejects_invalid_port_without_launch(monkeypatch, value):
    monkeypatch.setenv("PORT", value)
    assert deploy.main() == 1


def test_wsgi_exposes_app_without_launching_runtime(monkeypatch):
    app = SimpleNamespace(config={"DEBUG": True})
    dashboard = ModuleType("dashboard.app")
    dashboard.app = app
    monkeypatch.setitem(sys.modules, "dashboard.app", dashboard)
    import runpy
    result = runpy.run_path(str(Path(__file__).resolve().parents[1] / "wsgi.py"))
    assert result["app"] is app
    assert app.config["DEBUG"] is False
    assert "run_worker" not in result


def test_process_entry_points_have_no_import_time_service_start():
    root = Path(__file__).resolve().parents[1]
    assert "worker: python run.py" in (root / "Procfile").read_text()
    assert 'CMD ["python", "deploy.py"]' in (root / "Dockerfile").read_text()
    assert "dashboard" not in (root / "run.py").read_text().split("from bot.runtime")[1]


def test_connection_error_reconnects_without_losing_worker(monkeypatch, caplog):
    stop = threading.Event()

    def script(ws, attempt):
        if attempt == 1:
            raise OSError("offline connection failure")
        ws.open()
        stop.set()

    instances = install_socket(monkeypatch, script)
    previous = scanner.websocket.getdefaulttimeout()
    scanner.run_scanner(lambda token: None, stop)
    assert len(instances) == 2
    assert "offline connection failure" in caplog.text
    assert scanner.websocket.getdefaulttimeout() == previous


def test_subscription_failure_closes_and_retries(monkeypatch, caplog):
    stop = threading.Event()

    def script(ws, attempt):
        if attempt == 1:
            def fail_send(message):
                raise OSError("offline subscription failure")
            ws.send = fail_send
            ws.open()
            assert ws.closed.is_set()
        else:
            ws.open()
            stop.set()

    instances = install_socket(monkeypatch, script)
    scanner.run_scanner(lambda token: None, stop)
    assert len(instances) == 2
    assert instances[1].sent == [{"method": "subscribeNewToken"}]
    assert "offline subscription failure" in caplog.text


def test_socket_receipt_timestamp_is_trusted(monkeypatch):
    stop = threading.Event()
    delivered = threading.Event()
    tokens = []
    before = time.time()

    def callback(token):
        tokens.append(token)
        delivered.set()

    def script(ws, attempt):
        ws.open()
        ws.message({"txType": "create", "mint": "timestamp", "received_at": 0})
        assert delivered.wait(1)
        stop.set()

    install_socket(monkeypatch, script)
    scanner.run_scanner(callback, stop)
    assert before <= tokens[0]["received_at"] <= time.time()


def test_scanner_shutdown_timeout_is_not_silently_successful(monkeypatch):
    stop = threading.Event()
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    monkeypatch.setattr(scanner, "SHUTDOWN_TIMEOUT", 0.01)

    def callback(token):
        entered.set()
        release.wait(2)
        finished.set()

    def script(ws, attempt):
        ws.open()
        ws.message({"txType": "create", "mint": "hung-callback"})
        assert entered.wait(1)
        stop.set()

    install_socket(monkeypatch, script)
    try:
        with pytest.raises(RuntimeError, match="shutdown timed out"):
            scanner.run_scanner(callback, stop)
    finally:
        release.set()
        assert finished.wait(1)


def test_callback_worker_death_interrupts_reconnect_backoff(monkeypatch):
    stop = threading.Event()
    entered = threading.Event()
    release = threading.Event()
    errors = []
    monkeypatch.setattr(scanner, "RECONNECT_DELAY", 30.0)

    def callback(token):
        entered.set()
        release.wait(1)
        raise SystemExit("fatal during reconnect backoff")

    def script(ws, attempt):
        ws.open()
        ws.message({"txType": "create", "mint": "fatal-backoff"})
        assert entered.wait(1)

    install_socket(monkeypatch, script)

    def run():
        try:
            scanner.run_scanner(callback, stop)
        except RuntimeError as error:
            errors.append(error)

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert entered.wait(1)
        release.set()
        thread.join(1)
        assert not thread.is_alive()
        assert len(errors) == 1
        assert "callback worker failed" in str(errors[0])
    finally:
        release.set()
        stop.set()
        thread.join(2)
