"""Tests for singleton daemon bootstrap, listener, and client."""

from __future__ import annotations

import json
import os
import platform
import socket
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from turbo_memory_mcp.daemon import (
    DAEMON_PROTOCOL_VERSION,
    DaemonClient,
    DaemonEndpoint,
    DaemonListener,
    acquire_daemon_role,
    daemon_is_disabled,
    lockfile_path,
    make_primary_endpoint,
    maybe_existing_endpoint,
    release_daemon_lock,
)


@pytest.fixture
def storage_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Point TQMEMORY_HOME at an isolated tmp dir so lockfiles stay sandboxed."""

    home = tmp_path / "tqm_home"
    home.mkdir()
    monkeypatch.setenv("TQMEMORY_HOME", str(home))
    monkeypatch.delenv("TQMEMORY_DAEMON_DISABLE", raising=False)
    return {"TQMEMORY_HOME": str(home)}


def _make_handler(recorded: list[tuple[str, dict[str, Any]]]) -> Any:
    def _handler(tool: str, kwargs: Mapping[str, Any]) -> dict[str, Any]:
        recorded.append((tool, dict(kwargs)))
        if tool == "raise_value_error":
            raise ValueError("boom")
        if tool == "raise_key_error":
            raise KeyError("missing")
        return {"echo": tool, "kwargs": dict(kwargs)}

    return _handler


def _start_primary(
    storage_env: Mapping[str, str],
    handler: Any,
) -> tuple[DaemonListener, DaemonEndpoint]:
    endpoint = make_primary_endpoint(environ=dict(os.environ))
    listener = DaemonListener(endpoint, handler)
    listener.start()
    # Write lockfile so bootstrap discovers this endpoint.
    path = lockfile_path(dict(os.environ))
    path.write_text(__import__("json").dumps(endpoint.to_lockfile()), encoding="utf-8")
    return listener, endpoint


pytestmark_win_daemon = pytest.mark.skipif(
    sys.platform == "win32",
    reason=(
        "AF_PIPE Listener creation fails with WinError 5 (Access denied) "
        "on GitHub Actions Windows runners; pipe-handle lifecycle needs a "
        "dedicated investigation - tracked in TECHNICAL_SPEC follow-ups"
    ),
)


def test_daemon_is_disabled_respects_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TQMEMORY_DAEMON_DISABLE", raising=False)
    assert daemon_is_disabled() is False
    monkeypatch.setenv("TQMEMORY_DAEMON_DISABLE", "1")
    assert daemon_is_disabled() is True
    monkeypatch.setenv("TQMEMORY_DAEMON_DISABLE", "true")
    assert daemon_is_disabled() is True
    monkeypatch.setenv("TQMEMORY_DAEMON_DISABLE", "0")
    assert daemon_is_disabled() is False


def test_endpoint_roundtrip_via_lockfile(storage_env: dict[str, str]) -> None:
    endpoint = make_primary_endpoint(environ=dict(os.environ))
    restored = DaemonEndpoint.from_lockfile(endpoint.to_lockfile())
    assert restored.address == endpoint.address
    assert restored.family == endpoint.family
    assert restored.authkey == endpoint.authkey
    assert restored.pid == endpoint.pid
    assert restored.protocol_version == DAEMON_PROTOCOL_VERSION


def test_bootstrap_returns_primary_when_lockfile_absent(storage_env: dict[str, str]) -> None:
    result = acquire_daemon_role()
    try:
        assert result.role == "primary"
        assert result.endpoint is not None
        assert result.client is None
        assert lockfile_path().exists()
    finally:
        if result.endpoint is not None:
            release_daemon_lock(result.endpoint)


def test_bootstrap_returns_standalone_when_disabled(
    storage_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TQMEMORY_DAEMON_DISABLE", "1")
    result = acquire_daemon_role()
    assert result.role == "standalone"
    assert result.endpoint is None
    assert result.client is None
    assert not lockfile_path().exists()


def test_bootstrap_proxies_to_live_primary(storage_env: dict[str, str]) -> None:
    recorded: list[tuple[str, dict[str, Any]]] = []
    listener, endpoint = _start_primary(storage_env, _make_handler(recorded))
    try:
        result = acquire_daemon_role()
        assert result.role == "proxy"
        assert result.client is not None
        assert result.endpoint is not None
        assert result.endpoint.authkey == endpoint.authkey

        reply = result.client.call("echo_tool", {"a": 1})
        assert reply == {"echo": "echo_tool", "kwargs": {"a": 1}}
        assert recorded == [("echo_tool", {"a": 1})]
        result.client.close()
    finally:
        listener.stop()
        release_daemon_lock(endpoint)


def test_bootstrap_reclaims_stale_lockfile(storage_env: dict[str, str]) -> None:
    # Write a lockfile that points at a PID that cannot exist.
    stale = DaemonEndpoint(
        address=str(Path(os.environ["TQMEMORY_HOME"]) / ".stale.sock"),
        family="AF_UNIX" if platform.system() != "Windows" else "AF_PIPE",
        authkey=b"x" * 32,
        pid=1,  # pid 1 is init; os.kill(1, 0) raises PermissionError on Linux/macOS
        server_version="0.0.0",
        protocol_version=DAEMON_PROTOCOL_VERSION,
    )
    # Use a definitely-dead pid on Unix: pick a huge number unlikely to exist.
    stale_fake_pid = 2**31 - 1
    stale_payload = {**stale.to_lockfile(), "pid": stale_fake_pid}
    path = lockfile_path()
    path.write_text(__import__("json").dumps(stale_payload), encoding="utf-8")

    result = acquire_daemon_role()
    try:
        assert result.role == "primary"
        assert result.endpoint is not None
        assert result.endpoint.pid == os.getpid()
    finally:
        if result.endpoint is not None:
            release_daemon_lock(result.endpoint)


def test_bootstrap_waits_for_starting_primary_instead_of_evicting(
    storage_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live primary whose listener is still binding must be proxied to, not
    evicted (audit H1 split-brain)."""

    # Lockfile points at a live pid (this process) whose listener is not up yet.
    endpoint = make_primary_endpoint(environ=dict(os.environ))
    path = lockfile_path()
    path.write_text(json.dumps(endpoint.to_lockfile()), encoding="utf-8")

    attempts = {"n": 0}

    def _flaky_ping(self: DaemonClient) -> None:
        attempts["n"] += 1
        if attempts["n"] < 3:  # unreachable for the first two attempts
            raise ConnectionError("listener still binding")

    monkeypatch.setattr(DaemonClient, "ping", _flaky_ping)

    result = acquire_daemon_role(ping_retries=3, ping_backoff_seconds=0.0)
    try:
        assert result.role == "proxy"
        assert result.client is not None
        assert attempts["n"] == 3  # retried until the primary became reachable
        # The live primary's lockfile was preserved, not unlinked + reclaimed.
        assert path.exists()
        preserved = DaemonEndpoint.from_lockfile(json.loads(path.read_text(encoding="utf-8")))
        assert preserved.authkey == endpoint.authkey
    finally:
        if result.client is not None:
            result.client.close()
        release_daemon_lock(endpoint)


def test_bootstrap_reclaims_after_live_primary_stays_unreachable(
    storage_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A genuinely wedged primary (live pid, never reachable) must still be
    reclaimed after the retries are exhausted, without hanging."""

    endpoint = make_primary_endpoint(environ=dict(os.environ))
    path = lockfile_path()
    path.write_text(json.dumps(endpoint.to_lockfile()), encoding="utf-8")

    attempts = {"n": 0}

    def _wedged_ping(self: DaemonClient) -> None:
        attempts["n"] += 1
        raise ConnectionError("wedged")

    monkeypatch.setattr(DaemonClient, "ping", _wedged_ping)

    result = acquire_daemon_role(ping_retries=2, ping_backoff_seconds=0.0)
    try:
        assert result.role == "primary"
        assert result.client is None
        assert attempts["n"] == 3  # ping_retries + 1, then gave up and reclaimed
    finally:
        if result.endpoint is not None:
            release_daemon_lock(result.endpoint)


def test_client_connect_is_bounded_when_primary_is_wedged(
    storage_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A primary that accepts the socket but never completes the handshake must
    not hang the client forever; connect is time-bounded and raises so the
    bootstrap can retry/reclaim (field bug: a stale primary hung all clients)."""

    endpoint = make_primary_endpoint(environ=dict(os.environ))
    client = DaemonClient(endpoint)

    block = threading.Event()

    def _hang(self: DaemonClient) -> Any:
        block.wait(5.0)  # emulate a blocking, never-answering authkey handshake
        raise AssertionError("connect worker should have been abandoned")

    monkeypatch.setattr(DaemonClient, "_connect", _hang)

    start = time.monotonic()
    with pytest.raises(TimeoutError):
        client.ping(connect_timeout=0.3)
    elapsed = time.monotonic() - start
    block.set()  # release the abandoned worker thread

    assert elapsed < 2.0  # bounded, not hung


@pytestmark_win_daemon
def test_listener_defers_calls_until_ready_event(storage_env: dict[str, str]) -> None:
    """With a ready_event, HELLO/ping is answered immediately but tool calls are
    held until the event is set (audit H1-residual barrier)."""

    recorded: list[tuple[str, dict[str, Any]]] = []
    ready = threading.Event()
    endpoint = make_primary_endpoint(environ=dict(os.environ))
    listener = DaemonListener(endpoint, _make_handler(recorded), ready_event=ready)
    listener.start()
    try:
        client = DaemonClient(endpoint)
        client.ping()  # HELLO succeeds even though ready is not set

        results: dict[str, Any] = {}

        def _call() -> None:
            results["reply"] = client.call("echo_tool", {"x": 1})

        caller = threading.Thread(target=_call, daemon=True)
        caller.start()
        caller.join(0.6)

        assert caller.is_alive()  # the tool call is blocked behind the barrier
        assert recorded == []  # handler not invoked while not ready

        ready.set()
        caller.join(5.0)

        assert not caller.is_alive()
        assert results["reply"] == {"echo": "echo_tool", "kwargs": {"x": 1}}
        assert recorded == [("echo_tool", {"x": 1})]
        client.close()
    finally:
        listener.stop()
        release_daemon_lock(endpoint)


@pytestmark_win_daemon
def test_aborted_authentication_does_not_stop_listener(storage_env: dict[str, str]) -> None:
    recorded: list[tuple[str, dict[str, Any]]] = []
    listener, endpoint = _start_primary(storage_env, _make_handler(recorded))
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as raw:
            raw.connect(endpoint.address)
        client = DaemonClient(endpoint)
        try:
            client.ping(connect_timeout=2.0)
        finally:
            client.close()
    finally:
        listener.stop()
        release_daemon_lock(endpoint)


@pytestmark_win_daemon
def test_silent_peer_does_not_block_other_clients(storage_env: dict[str, str]) -> None:
    recorded: list[tuple[str, dict[str, Any]]] = []
    listener, endpoint = _start_primary(storage_env, _make_handler(recorded))
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as silent:
            silent.connect(endpoint.address)
            client = DaemonClient(endpoint)
            try:
                client.ping(connect_timeout=2.0)
            finally:
                client.close()
    finally:
        listener.stop()
        release_daemon_lock(endpoint)


@pytestmark_win_daemon
def test_client_propagates_value_error(storage_env: dict[str, str]) -> None:
    recorded: list[tuple[str, dict[str, Any]]] = []
    listener, endpoint = _start_primary(storage_env, _make_handler(recorded))
    try:
        client = DaemonClient(endpoint)
        with pytest.raises(ValueError, match="boom"):
            client.call("raise_value_error", {})
        client.close()
    finally:
        listener.stop()
        release_daemon_lock(endpoint)


@pytestmark_win_daemon
def test_client_propagates_key_error(storage_env: dict[str, str]) -> None:
    recorded: list[tuple[str, dict[str, Any]]] = []
    listener, endpoint = _start_primary(storage_env, _make_handler(recorded))
    try:
        client = DaemonClient(endpoint)
        with pytest.raises(KeyError):
            client.call("raise_key_error", {})
        client.close()
    finally:
        listener.stop()
        release_daemon_lock(endpoint)


@pytestmark_win_daemon
def test_local_dispatcher_serializes_proxied_calls(
    storage_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two proxied calls must not execute concurrently.

    The listener takes no lock of its own; the local dispatcher it hands calls
    to keeps single-writer semantics for the store. We verify by tracking
    overlapping handler executions across four clients.
    """

    from turbo_memory_mcp import server

    active = 0
    peak = 0
    lock = threading.Lock()

    def _handler(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> dict[str, Any]:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            time.sleep(0.05)
            return {"ok": True}
        finally:
            with lock:
                active -= 1

    monkeypatch.setitem(server.TOOL_HANDLERS, "health", _handler)
    dispatch = server.make_local_dispatcher(dispatch_lock=threading.RLock(), dispatch_lock_timeout=0.0)

    endpoint = make_primary_endpoint(environ=dict(os.environ))
    listener = DaemonListener(endpoint, dispatch)
    listener.start()
    try:
        clients = [DaemonClient(endpoint) for _ in range(4)]
        threads = [
            threading.Thread(target=client.call, args=("health", {}))
            for client in clients
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10.0)
        assert peak == 1, f"expected serialized execution, saw {peak} concurrent handlers"
        for client in clients:
            client.close()
    finally:
        listener.stop()


def test_maybe_existing_endpoint_rejects_dead_pid(storage_env: dict[str, str]) -> None:
    fake_endpoint = DaemonEndpoint(
        address=str(Path(os.environ["TQMEMORY_HOME"]) / ".phantom.sock"),
        family="AF_UNIX" if platform.system() != "Windows" else "AF_PIPE",
        authkey=b"y" * 32,
        pid=2**31 - 1,
        server_version="0.0.0",
        protocol_version=DAEMON_PROTOCOL_VERSION,
    )
    path = lockfile_path()
    path.write_text(__import__("json").dumps(fake_endpoint.to_lockfile()), encoding="utf-8")
    assert maybe_existing_endpoint() is None


def test_maybe_existing_endpoint_rejects_wrong_protocol(storage_env: dict[str, str]) -> None:
    endpoint = make_primary_endpoint(environ=dict(os.environ))
    payload = endpoint.to_lockfile()
    payload["protocol_version"] = "99.0"
    path = lockfile_path()
    path.write_text(__import__("json").dumps(payload), encoding="utf-8")
    assert maybe_existing_endpoint() is None


def test_release_daemon_lock_cleans_socket(storage_env: dict[str, str]) -> None:
    if platform.system() == "Windows":
        pytest.skip("Named pipes are not file-system artifacts")
    endpoint = make_primary_endpoint(environ=dict(os.environ))
    path = lockfile_path()
    path.write_text(__import__("json").dumps(endpoint.to_lockfile()), encoding="utf-8")
    # Touch the socket path so release can observe it.
    Path(endpoint.address).touch()
    release_daemon_lock(endpoint)
    assert not path.exists()
    assert not Path(endpoint.address).exists()


@pytestmark_win_daemon
def test_proxy_dispatcher_forwards_cwd_and_environ(
    storage_env: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Proxy must forward caller cwd + identity env vars so the primary
    resolves the *proxy's* project identity, not its own."""

    from turbo_memory_mcp.server import make_proxy_dispatcher

    captured: dict[str, Any] = {}

    def _handler(tool: str, kwargs: Mapping[str, Any]) -> dict[str, Any]:
        captured["tool"] = tool
        captured["kwargs"] = dict(kwargs)
        return {"ok": True}

    endpoint = make_primary_endpoint(environ=dict(os.environ))
    listener = DaemonListener(endpoint, _handler)
    listener.start()
    try:
        client = DaemonClient(endpoint)
        dispatcher = make_proxy_dispatcher(client)

        # Simulate a proxy whose cwd and project-identity env differ from primary's.
        proxy_cwd = tmp_path / "some_project_worktree"
        proxy_cwd.mkdir()
        monkeypatch.chdir(proxy_cwd)
        monkeypatch.setenv("TQMEMORY_PROJECT_ID", "proxy-project-xyz")
        monkeypatch.setenv("TQMEMORY_PROJECT_NAME", "Proxy Project")

        dispatcher("health", {})

        assert captured["tool"] == "health"
        assert str(Path(captured["kwargs"]["_cwd"]).resolve()) == str(proxy_cwd.resolve())
        assert captured["kwargs"]["_environ"]["TQMEMORY_PROJECT_ID"] == "proxy-project-xyz"
        assert captured["kwargs"]["_environ"]["TQMEMORY_PROJECT_NAME"] == "Proxy Project"

        selected_folder = tmp_path / "selected_folder"
        selected_folder.mkdir()
        dispatcher("server_info", {"_cwd": str(selected_folder), "_required_project_id": "alpha"})
        assert captured["kwargs"]["_cwd"] == str(selected_folder.resolve())
        assert captured["kwargs"]["_required_project_id"] == "alpha"
        client.close()
    finally:
        listener.stop()


def _capture_local_environ(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Any, dict[str, Any]]:
    """Install a capturing ``health`` handler on the local dispatcher.

    Returns ``(server_module, captured)`` where ``captured`` records the
    ``cwd`` and ``environ`` that :func:`make_local_dispatcher` resolves and
    hands to the tool handler -- i.e. exactly what the primary uses to resolve
    a proxy call's project identity.
    """

    from turbo_memory_mcp import server

    captured: dict[str, Any] = {}

    def _capture(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> dict[str, Any]:
        captured["cwd"] = cwd
        captured["environ"] = None if environ is None else dict(environ)
        return {"ok": True}

    monkeypatch.setitem(server.TOOL_HANDLERS, "health", _capture)
    return server, captured


def test_local_dispatcher_empty_proxy_environ_does_not_inherit_primary_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression for #1: a proxy forwarding an empty ``_environ`` must resolve
    identity from its own ``_cwd``, never from the primary's project root."""

    server, captured = _capture_local_environ(monkeypatch)

    # Primary process env: repo-A identity plus a shared secrets passphrase.
    monkeypatch.setenv("TQMEMORY_PROJECT_ROOT", "/repo/a")
    monkeypatch.delenv("TQMEMORY_PROJECT_ID", raising=False)
    monkeypatch.delenv("TQMEMORY_PROJECT_NAME", raising=False)
    monkeypatch.setenv("TQMEMORY_SECRETS_PASSPHRASE", "shared-secret")

    dispatch = server.make_local_dispatcher()
    # Proxy in repo B forwards its cwd but no identity overrides.
    dispatch("health", {"_cwd": "/repo/b", "_environ": {}})

    assert captured["cwd"] == "/repo/b"
    assert captured["environ"] is not None
    # Primary's project namespace must NOT leak into the proxy call.
    assert "TQMEMORY_PROJECT_ROOT" not in captured["environ"]
    # Non-identity primary env (secrets passphrase, DEFECT E) is retained.
    assert captured["environ"]["TQMEMORY_SECRETS_PASSPHRASE"] == "shared-secret"


def test_local_dispatcher_partial_proxy_environ_does_not_leak_primary_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression for #1: forwarding one identity key must not drag the
    primary's other identity keys along with it."""

    server, captured = _capture_local_environ(monkeypatch)

    monkeypatch.setenv("TQMEMORY_PROJECT_ROOT", "/repo/a")
    monkeypatch.setenv("TQMEMORY_PROJECT_ID", "primary-id")
    monkeypatch.setenv("TQMEMORY_PROJECT_NAME", "Primary")

    dispatch = server.make_local_dispatcher()
    dispatch("health", {"_cwd": "/repo/b", "_environ": {"TQMEMORY_PROJECT_NAME": "Proxy"}})

    env = captured["environ"]
    assert env is not None
    assert env["TQMEMORY_PROJECT_NAME"] == "Proxy"
    assert "TQMEMORY_PROJECT_ROOT" not in env
    assert "TQMEMORY_PROJECT_ID" not in env


def test_local_dispatcher_direct_primary_call_keeps_default_environ(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A direct primary stdio call carries no ``_environ`` field and must keep
    using the primary's own default environment unchanged."""

    server, captured = _capture_local_environ(monkeypatch)

    default_environ = {"TQMEMORY_PROJECT_ROOT": "/repo/primary"}
    dispatch = server.make_local_dispatcher(
        default_cwd="/repo/primary",
        default_environ=default_environ,
    )
    dispatch("health", {})  # no _cwd, no _environ

    assert captured["cwd"] == "/repo/primary"
    assert captured["environ"] == default_environ


def test_local_dispatcher_lock_contention_fails_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue #103: a busy dispatch lock must fail fast with an explicit error.

    Regression for the 420s-class hard timeouts: when another operation holds
    the shared dispatch lock (a slow hydration, a wedged primary), concurrent
    callers used to queue on the RLock until the MCP host's tool-call timeout.
    A bounded acquire must instead return a fast "server busy" error, and the
    same dispatcher must keep working once the lock is free.
    """

    from turbo_memory_mcp import server

    def _ok(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> dict[str, Any]:
        return {"ok": True}

    monkeypatch.setitem(server.TOOL_HANDLERS, "health", _ok)

    busy = threading.RLock()
    held = threading.Event()
    release = threading.Event()

    def _holder() -> None:
        busy.acquire()
        held.set()
        release.wait(10)
        busy.release()

    holder = threading.Thread(target=_holder, name="tqmemory-test-lock-holder", daemon=True)
    holder.start()
    assert held.wait(5)

    try:
        dispatch = server.make_local_dispatcher(
            dispatch_lock=busy,
            dispatch_lock_timeout=0.05,
        )
        start = time.monotonic()
        with pytest.raises(RuntimeError, match="server busy"):
            dispatch("health", {})
        elapsed = time.monotonic() - start
        # Fails fast — nowhere near the MCP host's default tool timeout.
        assert elapsed < 5.0
    finally:
        release.set()
        holder.join(10)

    # Once the lock is free the same dispatcher serves normally.
    assert dispatch("health", {}) == {"ok": True}


def test_local_dispatcher_contention_error_names_the_holding_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The busy error must name WHICH tool holds the lock, not just that one does.

    A caller only ever sees its own tool name, so without the holder the stall
    is undiagnosable in the field.
    """

    from turbo_memory_mcp import dispatcher, server

    entered = threading.Event()
    release = threading.Event()

    def _slow(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> dict[str, Any]:
        entered.set()
        release.wait(10)
        return {"ok": True}

    def _fast(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> dict[str, Any]:
        return {"ok": True}

    monkeypatch.setitem(server.TOOL_HANDLERS, "index_paths", _slow)
    monkeypatch.setitem(server.TOOL_HANDLERS, "health", _fast)

    shared = threading.RLock()
    dispatch = server.make_local_dispatcher(dispatch_lock=shared, dispatch_lock_timeout=0.05)
    blocker = threading.Thread(
        target=lambda: dispatch("index_paths", {}),
        name="tqmemory-test-slow-holder",
        daemon=True,
    )
    blocker.start()
    try:
        assert entered.wait(5)
        with pytest.raises(RuntimeError, match="'index_paths' holds the dispatch lock"):
            dispatch("health", {})
    finally:
        release.set()
        blocker.join(10)

    # Holder slot is handed back, so a later contention does not blame a
    # finished call.
    assert dispatcher._DISPATCH_HOLDER["tool"] is None


def test_dispatch_lock_timeout_reads_env_override() -> None:
    """The bound is tunable in the field without a release."""

    from turbo_memory_mcp import dispatch_common, server

    assert dispatch_common._resolve_dispatch_lock_timeout({}) == server.DISPATCH_LOCK_TIMEOUT_SECONDS
    assert dispatch_common._resolve_dispatch_lock_timeout({server.ENV_DISPATCH_LOCK_TIMEOUT: "90"}) == 90.0
    assert dispatch_common._resolve_dispatch_lock_timeout({server.ENV_DISPATCH_LOCK_TIMEOUT: " 0 "}) == 0.0
    # Garbage must not disable dispatch — fall back to the default.
    assert (
        dispatch_common._resolve_dispatch_lock_timeout({server.ENV_DISPATCH_LOCK_TIMEOUT: "soon"})
        == server.DISPATCH_LOCK_TIMEOUT_SECONDS
    )


def test_local_dispatcher_zero_timeout_waits_unbounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """timeout <= 0 restores the pre-#103 unbounded wait as an escape hatch."""

    from turbo_memory_mcp import server

    def _ok(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> dict[str, Any]:
        return {"ok": True}

    monkeypatch.setitem(server.TOOL_HANDLERS, "health", _ok)

    busy = threading.RLock()
    held = threading.Event()
    release = threading.Event()

    def _holder() -> None:
        busy.acquire()
        held.set()
        release.wait(10)
        busy.release()

    holder = threading.Thread(target=_holder, name="tqmemory-test-unbounded", daemon=True)
    holder.start()
    assert held.wait(5)

    dispatch = server.make_local_dispatcher(dispatch_lock=busy, dispatch_lock_timeout=0.0)
    result: list[Any] = []
    waiter = threading.Thread(target=lambda: result.append(dispatch("health", {})), daemon=True)
    waiter.start()
    # Still queueing well past any bounded timeout would have fired.
    waiter.join(0.5)
    assert waiter.is_alive()
    assert result == []

    release.set()
    holder.join(10)
    waiter.join(10)
    assert result == [{"ok": True}]


@pytestmark_win_daemon
def test_call_does_not_retry_to_prevent_duplicates(storage_env: dict[str, str]) -> None:
    """Regression: RPC failures mid-call must NOT be silently retried, because
    that would duplicate non-idempotent tools like remember_note."""

    # Handler that crashes the connection exactly once by closing it mid-reply.
    call_count = {"n": 0}

    def _handler(tool: str, kwargs: Mapping[str, Any]) -> dict[str, Any]:
        call_count["n"] += 1
        # Pretend the primary crashed right after receiving the call: simulate
        # by raising inside the handler (listener sends an error payload).
        raise RuntimeError("simulated primary crash")

    endpoint = make_primary_endpoint(environ=dict(os.environ))
    listener = DaemonListener(endpoint, _handler)
    listener.start()
    try:
        client = DaemonClient(endpoint)
        # Handler raises -> client surfaces it, but handler is only called once.
        with pytest.raises(RuntimeError, match="simulated primary crash"):
            client.call("remember_note", {"title": "x", "content": "y", "kind": "lesson"})
        assert call_count["n"] == 1, "handler should NOT be invoked twice"
        client.close()
    finally:
        listener.stop()


def test_call_raises_primary_unreachable_when_connect_fails(
    storage_env: dict[str, str],
) -> None:
    """Connect-phase failure must raise PrimaryUnreachable so callers can
    safely failover without worrying about duplicate state."""

    from turbo_memory_mcp.daemon import PrimaryUnreachable

    if platform.system() == "Windows":
        pytest.skip("AF_PIPE semantics differ; covered on Unix")

    # Point a client at a socket path that doesn't exist.
    phantom = DaemonEndpoint(
        address=str(Path(os.environ["TQMEMORY_HOME"]) / ".phantom.sock"),
        family="AF_UNIX",
        authkey=b"z" * 32,
        pid=os.getpid(),
        server_version="0.0.0",
        protocol_version=DAEMON_PROTOCOL_VERSION,
    )
    client = DaemonClient(phantom)
    with pytest.raises(PrimaryUnreachable):
        client.call("health", {})
    client.close()


@pytestmark_win_daemon
def test_proxy_runtime_promotes_when_primary_dies(
    storage_env: dict[str, str],
) -> None:
    """When the primary goes away, a proxy's next call must auto-promote
    (start its own listener + serve locally) rather than surface an error.
    """

    from turbo_memory_mcp.server import ProxyRuntime

    recorded: list[tuple[str, dict[str, Any]]] = []

    # 1. Start a primary.
    listener, endpoint = _start_primary(storage_env, _make_handler(recorded))

    # 2. Bootstrap a proxy against that primary.
    bootstrap = acquire_daemon_role()
    assert bootstrap.role == "proxy"
    assert bootstrap.client is not None

    runtime = ProxyRuntime(bootstrap.client)
    try:
        # First call works via the original primary.
        reply = runtime("echo_tool", {"phase": "pre_kill"})
        assert reply["echo"] == "echo_tool"
        assert reply["kwargs"]["phase"] == "pre_kill"
        assert recorded[-1][0] == "echo_tool"

        # 3. Kill the primary — stop listener, unlink the lockfile, and close
        #    the client's cached connection so the next call MUST reconnect.
        #    (In production, kernel tears down sockets when the owning process
        #    dies; here we simulate by closing the client's cached conn.)
        listener.stop()
        release_daemon_lock(endpoint)
        bootstrap.client.close()

        # 4. Next call must auto-promote. ProxyRuntime catches
        #    PrimaryUnreachable (reconnect to gone socket fails), runs
        #    acquire_daemon_role, wins the claim (no other bootstrap is
        #    competing in this test), starts its own DaemonListener, and
        #    routes the retry to the in-process local dispatcher.
        reply = runtime("health", {})
        assert isinstance(reply, dict)
        assert runtime.is_primary, "proxy should have promoted itself"
        # New primary's lockfile must point at OUR pid.
        new_endpoint = maybe_existing_endpoint()
        assert new_endpoint is not None
        assert new_endpoint.pid == os.getpid()
    finally:
        runtime.shutdown()


@pytestmark_win_daemon
def test_proxy_runtime_reconnects_when_another_process_promoted(
    storage_env: dict[str, str],
) -> None:
    """When the primary dies but another process wins the promotion race,
    this proxy must reconnect to the new primary (not promote itself)."""

    from turbo_memory_mcp.server import ProxyRuntime

    recorded_old: list[tuple[str, dict[str, Any]]] = []
    recorded_new: list[tuple[str, dict[str, Any]]] = []

    # 1. Start "old" primary.
    old_listener, old_endpoint = _start_primary(storage_env, _make_handler(recorded_old))

    # 2. Bootstrap a proxy against it.
    bootstrap = acquire_daemon_role()
    assert bootstrap.role == "proxy"
    assert bootstrap.client is not None
    runtime = ProxyRuntime(bootstrap.client)

    new_listener: DaemonListener | None = None
    new_endpoint: DaemonEndpoint | None = None
    try:
        # 3. Simulate the old primary dying, and a NEW primary (different
        #    endpoint) taking over the lockfile.
        old_listener.stop()
        release_daemon_lock(old_endpoint)
        bootstrap.client.close()

        # Hand-roll a second primary on a fresh endpoint + lockfile to mimic
        # a different process winning the promotion race.
        new_listener, new_endpoint = _start_primary(storage_env, _make_handler(recorded_new))

        # 4. The proxy's next call must fail-over to the new primary.
        reply = runtime("echo_tool", {"phase": "post_failover"})
        assert reply["echo"] == "echo_tool"
        assert runtime.is_primary is False, (
            "proxy should reconnect to the new primary, not promote itself"
        )
        # The NEW primary's handler was the one that saw the call.
        assert recorded_new, "new primary should have received the re-dispatched call"
    finally:
        runtime.shutdown()
        if new_listener is not None:
            new_listener.stop()
        if new_endpoint is not None:
            release_daemon_lock(new_endpoint)


@pytestmark_win_daemon
def test_proxy_runtime_preserves_midcall_connection_error(
    storage_env: dict[str, str],
) -> None:
    """Mid-call ConnectionError (send ok, recv failed) must NOT trigger
    failover, because retrying could duplicate non-idempotent tools.

    We simulate by having the server crash between receiving the call and
    sending the reply; the listener swallows that as a RuntimeError reply
    (since the handler raised). That's reported to the caller without
    failover, which is the desired semantics for non-idempotent tools.
    """

    from turbo_memory_mcp.server import ProxyRuntime

    handler_calls = {"n": 0}

    def _crash_handler(tool: str, kwargs: Mapping[str, Any]) -> dict[str, Any]:
        handler_calls["n"] += 1
        raise RuntimeError("handler crashed mid-processing")

    endpoint = make_primary_endpoint(environ=dict(os.environ))
    listener = DaemonListener(endpoint, _crash_handler)
    listener.start()
    # Write lockfile so bootstrap finds it.
    path = lockfile_path(dict(os.environ))
    path.write_text(__import__("json").dumps(endpoint.to_lockfile()), encoding="utf-8")

    try:
        bootstrap = acquire_daemon_role()
        assert bootstrap.role == "proxy"
        assert bootstrap.client is not None
        runtime = ProxyRuntime(bootstrap.client)
        try:
            with pytest.raises(RuntimeError, match="handler crashed"):
                runtime("remember_note", {"title": "x", "content": "y", "kind": "lesson"})
            # Handler should be invoked exactly once — no silent retry.
            assert handler_calls["n"] == 1
            # Runtime should NOT have promoted; the primary is still alive.
            assert runtime.is_primary is False
        finally:
            runtime.shutdown()
    finally:
        listener.stop()
        release_daemon_lock(endpoint)


@pytestmark_win_daemon
def test_proxy_runtime_concurrent_failover_promotes_once(
    storage_env: dict[str, str],
) -> None:
    """Two threads hitting PrimaryUnreachable simultaneously must produce
    exactly one promotion, not two competing ones.

    Regression: an earlier draft released the state lock around
    acquire_daemon_role, which let a second thread unlink the first
    thread's lockfile (thinking the endpoint was stale because the
    listener hadn't yet started accepting). Both threads would then
    install primary state and the singleton invariant would break.
    """

    from turbo_memory_mcp.server import ProxyRuntime

    # 1. Start a primary.
    recorded: list[tuple[str, dict[str, Any]]] = []
    listener, endpoint = _start_primary(storage_env, _make_handler(recorded))

    # 2. Bootstrap a proxy.
    bootstrap = acquire_daemon_role()
    assert bootstrap.role == "proxy"
    assert bootstrap.client is not None
    runtime = ProxyRuntime(bootstrap.client)

    # 3. Kill the primary and close the proxy's cached connection so the
    #    next RPC raises PrimaryUnreachable.
    listener.stop()
    release_daemon_lock(endpoint)
    bootstrap.client.close()

    # 4. Fire two concurrent calls. Exactly one must complete the promotion,
    #    the other must observe the already-promoted state and retry locally.
    results: list[Any] = []
    errors: list[BaseException] = []

    def _worker() -> None:
        try:
            results.append(runtime("health", {}))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(2)]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)

        assert not errors, f"unexpected errors: {errors!r}"
        assert len(results) == 2
        assert runtime.is_primary, "one of the threads should have promoted"
        # Lockfile must point at our pid exactly once; sanity-check the
        # stored endpoint matches our installed listener.
        current = maybe_existing_endpoint()
        assert current is not None
        assert current.pid == os.getpid()
    finally:
        runtime.shutdown()


@pytestmark_win_daemon
def test_proxied_call_gets_busy_error_naming_the_holder(
    storage_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A proxied call must hit the dispatch-lock bound like a local one.

    The listener used to wrap the handler in its own unbounded acquire of the
    same RLock, so the bounded acquire inside the dispatcher re-entered for
    free and proxies waited out the 120 s RPC timeout instead.
    """

    from turbo_memory_mcp import server

    entered = threading.Event()
    release = threading.Event()

    def _slow(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> dict[str, Any]:
        entered.set()
        release.wait(10)
        return {"ok": True}

    def _fast(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> dict[str, Any]:
        return {"ok": True}

    monkeypatch.setitem(server.TOOL_HANDLERS, "index_paths", _slow)
    monkeypatch.setitem(server.TOOL_HANDLERS, "health", _fast)

    shared = threading.RLock()
    dispatch = server.make_local_dispatcher(dispatch_lock=shared, dispatch_lock_timeout=0.2)
    endpoint = make_primary_endpoint(environ=dict(os.environ))
    listener = DaemonListener(endpoint, dispatch)
    listener.start()
    blocker = threading.Thread(target=lambda: dispatch("index_paths", {}), daemon=True)
    blocker.start()
    client = DaemonClient(endpoint)
    try:
        assert entered.wait(5)
        start = time.monotonic()
        with pytest.raises(RuntimeError, match="'index_paths' holds the dispatch lock"):
            client.call("health", {})
        assert time.monotonic() - start < 5.0
    finally:
        release.set()
        blocker.join(10)
        client.close()
        listener.stop()


@pytestmark_win_daemon
def test_proxied_call_through_scope_locks_gets_busy_naming_the_holder(
    storage_env: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The production wiring: a listener over a per-project scope-lock dispatcher."""

    from turbo_memory_mcp import server
    from turbo_memory_mcp.locks import ScopeLocks

    entered = threading.Event()
    release = threading.Event()

    def _slow(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> dict[str, Any]:
        entered.set()
        release.wait(10)
        return {"ok": True}

    def _fast(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> dict[str, Any]:
        return {"ok": True}

    monkeypatch.setitem(server.TOOL_HANDLERS, "index_paths", _slow)
    monkeypatch.setitem(server.TOOL_HANDLERS, "health", _fast)
    project = {
        "TQMEMORY_HOME": storage_env["TQMEMORY_HOME"],
        "TQMEMORY_PROJECT_ROOT": str(tmp_path),
        "TQMEMORY_PROJECT_ID": "project-alpha",
    }
    dispatch = server.make_local_dispatcher(scope_locks=ScopeLocks(), dispatch_lock_timeout=0.2)
    endpoint = make_primary_endpoint(environ=dict(os.environ))
    listener = DaemonListener(endpoint, dispatch)
    listener.start()
    blocker = threading.Thread(target=lambda: dispatch("index_paths", {"_environ": project}), daemon=True)
    blocker.start()
    client = DaemonClient(endpoint)
    try:
        assert entered.wait(5)
        start = time.monotonic()
        with pytest.raises(RuntimeError, match="'index_paths' holds the dispatch lock"):
            client.call("health", {"_environ": project})
        assert time.monotonic() - start < 5.0
    finally:
        release.set()
        blocker.join(10)
        client.close()
        listener.stop()
