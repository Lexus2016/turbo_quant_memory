"""Server lifecycle: daemon role, startup migration, failover and shutdown.

Tools live in ``tools/``, their MCP catalog in ``mcp_app``, their dispatch in
``dispatcher`` and index upkeep in ``index_sync``. This module also re-exports
their public names, so existing ``turbo_memory_mcp.server`` imports keep working.
"""

from __future__ import annotations

import errno
import os
import sys
import threading
from collections.abc import Mapping
from typing import Any

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:  # pragma: no cover - compatibility for current stable SDK
    from mcp.server.fastmcp import FastMCP as MCPServer

from .contracts import (
    PRODUCT_NAME,
    SERVER_ID,
    build_health_payload,
)
from .daemon import (
    ENV_MIGRATE_ON_STARTUP,
    BootstrapResult,
    DaemonClient,
    DaemonEndpoint,
    DaemonListener,
    PrimaryUnreachable,
    _startup_log,
    acquire_daemon_role,
    release_daemon_lock,
)
from .dispatch_common import (
    DISPATCH_LOCK_TIMEOUT_SECONDS,
    ENV_DISPATCH_LOCK_TIMEOUT,
    build_content_preview,
    build_current_project_payload,
    build_runtime_context,
)
from .dispatcher import (
    GLOBAL_SCOPE_TOOLS,
    TOOL_HANDLERS,
    Dispatcher,
    lock_keys_for,
    make_local_dispatcher,
    make_proxy_dispatcher,
)
from .index_maintenance import IndexMaintenance
from .index_sync import DEFAULT_REFRESHER
from .locks import DEFAULT_SCOPE_LOCKS
from .mcp_app import build_server
from .mcp_world import WorldSession
from .migrations import format_pending_warning
from .store import resolve_storage_root
from .tools.docs import (
    index_paths_impl,
    lint_knowledge_base_impl,
)
from .tools.graph import (
    get_related_entities_impl,
    link_entities_impl,
    unlink_entities_impl,
)
from .tools.namespace import (
    collect_index_status,
    collect_storage_stats,
    self_test_impl,
    server_info_impl,
)
from .tools.notes import (
    deprecate_note_impl,
    hydrate_impl,
    promote_note_impl,
    recent_context_impl,
    remember_note_impl,
)
from .tools.search import semantic_search_impl
from .tools.secrets import (
    delete_secret_impl,
    get_secret_impl,
    list_secrets_impl,
    set_secret_impl,
)
from .workspace.runtime import WorkspaceRuntime

_cached_bootstrap: BootstrapResult | None = None
_auto_migration_result: str | None = None


def _tool_health(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    pending, hint = _migration_pending_signal(cwd=cwd, environ=environ)
    role = _cached_bootstrap.role if _cached_bootstrap else None
    payload = build_health_payload(
        migrations_pending=pending,
        migrations_hint=hint,
        daemon_role=role,
        migration_auto_result=_auto_migration_result,
    )
    if role == "standalone":
        # F6: make the silent standalone fallback loud. In this mode there is no
        # cross-process coordination for notes/relations/manifests/LanceDB.
        payload["daemon_warning"] = (
            "running in uncoordinated standalone mode (daemon bootstrap fell "
            "back after retries); concurrent processes on the same storage root "
            "are NOT serialized. Restart, or ensure a single client, if you rely "
            "on multi-client coordination."
        )
    return payload


# health reports this process's own lifecycle state, so its handler lives here.
TOOL_HANDLERS["health"] = _tool_health


def _migration_pending_signal(
    *, cwd: Any = None, environ: Any = None
) -> tuple[bool, str | None]:
    """Cheap detection of pending schema migrations for client-visible payloads.

    Returns ``(pending, hint)``. ``hint`` is a one-line operator instruction
    safe to surface in MCP responses; ``None`` if nothing is pending.
    Detection failures are swallowed and reported as "no pending" so a
    broken status check never blocks a legitimate tool call.
    """
    try:
        from .migrations import detect_status

        _, store = build_runtime_context(cwd=cwd, environ=environ)
        statuses = detect_status(store)
        pending_subs = [s.subsystem.value for s in statuses.values() if s.needs_upgrade]
        if not pending_subs:
            return False, None
        hint = (
            "Pending tqmemory schema upgrade(s): "
            + ", ".join(pending_subs)
            + ". Stop all MCP clients, then run "
            "`turbo-memory-mcp migrate --apply`. A rolling snapshot is taken "
            "automatically; on failure the CLI prints the exact "
            "`--restore-from` command."
        )
        if "retrieval" in pending_subs:
            hint += (
                " Note: the retrieval upgrade re-embeds every block and note "
                "with the current embedding model, so it can take a while on "
                "large corpora; canonical notes and markdown are not modified."
            )
        return True, hint
    except Exception:
        return False, None


class ProxyRuntime:
    """Dispatcher-shaped wrapper around a DaemonClient with auto-failover.

    When the primary process dies, all proxy processes detect the loss via
    :class:`PrimaryUnreachable` (raised by :meth:`DaemonClient.call` when the
    connect/send phase fails — i.e. the RPC provably never reached the primary
    and is safe to replay).

    On detection, the runtime re-runs :func:`acquire_daemon_role`:

    * If this process wins the promotion race (O_EXCL claim on the lockfile),
      it starts its own :class:`DaemonListener` and swaps the active dispatcher
      to an in-process local dispatcher. Subsequent calls execute directly,
      and other orphaned proxies can now connect to us as the new primary.
    * If another process already promoted, we replace our client with a fresh
      one bound to the new primary's endpoint.
    * Otherwise we fall back to standalone local dispatch (same as
      ``TQMEMORY_DAEMON_DISABLE``).

    A mid-call ``ConnectionError`` (send succeeded but recv failed) is NOT
    recovered from — retrying risks duplicating non-idempotent tools like
    ``remember_note``. Those errors surface to the MCP host.
    """

    def __init__(self, initial_client: DaemonClient) -> None:
        self._state_lock = threading.RLock()
        self._client: DaemonClient | None = initial_client
        self._active_dispatcher: Dispatcher = make_proxy_dispatcher(initial_client)
        self._listener: DaemonListener | None = None
        self._endpoint: Any = None
        self._maintenance: IndexMaintenance | None = None

    def __call__(self, tool: str, kwargs: Mapping[str, Any]) -> Any:
        with self._state_lock:
            active = self._active_dispatcher
        try:
            return active(tool, kwargs)
        except PrimaryUnreachable:
            self._failover()
            with self._state_lock:
                active = self._active_dispatcher
            return active(tool, kwargs)

    @property
    def is_primary(self) -> bool:
        with self._state_lock:
            return self._listener is not None

    def _failover(self) -> None:
        """Re-bootstrap after the primary died. Serialized: only one thread
        runs the recovery flow at a time; concurrent callers block on the
        state lock, then observe the installed state and return.

        Holding the lock across :func:`acquire_daemon_role` is intentional.
        Without it, a second thread could race into ``acquire_daemon_role``
        between this thread's lockfile claim and listener start, and (seeing
        our advertised but not-yet-accepting socket) wrongly conclude the
        endpoint is stale and unlink it. The O_EXCL retry loop would then
        let *both* threads install lockfiles, breaking the singleton
        invariant within a single process. ``acquire_daemon_role`` performs
        no callbacks into this runtime, so no deadlock is possible.
        """

        with self._state_lock:
            if self._listener is not None:
                # Another call already promoted us.
                return

            dead_client = self._client
            self._client = None
            if dead_client is not None:
                try:
                    dead_client.close()
                except Exception:
                    pass

            bootstrap = acquire_daemon_role()

            if bootstrap.role == "primary" and bootstrap.endpoint is not None:
                local_dispatcher = make_local_dispatcher(scope_locks=DEFAULT_SCOPE_LOCKS)

                def _listener_handler(tool: str, kwargs: Mapping[str, Any]) -> Any:
                    return local_dispatcher(tool, kwargs)

                ready = threading.Event()

                listener = DaemonListener(
                    bootstrap.endpoint,
                    _listener_handler,
                    ready_event=ready,
                )
                listener.start()
                self._listener = listener
                self._endpoint = bootstrap.endpoint
                # F8: gate the promoted primary through the same
                # migrate -> warn -> ready path as a normal startup so it never
                # serves writes against a possibly-unmigrated store. This runs
                # under _state_lock (like acquire_daemon_role above): a
                # concurrent caller blocks until ready rather than briefly
                # busy-failing on a stale dispatcher — correct, at the cost of a
                # short availability dip if a migration is pending during
                # failover. On gate failure, tear the half-promoted primary down
                # (fail closed) instead of leaving the listener up with the
                # ready gate stuck shut.
                try:
                    _gate_primary_ready(ready)
                except BaseException:
                    try:
                        listener.stop()
                    except Exception:
                        pass
                    self._listener = None
                    self._endpoint = None
                    raise
                self._active_dispatcher = local_dispatcher
                self._maintenance = IndexMaintenance(resolve_storage_root(), DEFAULT_SCOPE_LOCKS)
                self._maintenance.start()
            elif bootstrap.role == "proxy" and bootstrap.client is not None:
                self._client = bootstrap.client
                self._active_dispatcher = make_proxy_dispatcher(bootstrap.client)
            else:
                # Standalone fallback (retries exhausted or daemon disabled).
                self._active_dispatcher = make_local_dispatcher(scope_locks=DEFAULT_SCOPE_LOCKS)

    def shutdown(self) -> None:
        """Release network/file resources. Safe to call multiple times."""

        with self._state_lock:
            listener = self._listener
            endpoint = self._endpoint
            client = self._client
            maintenance = self._maintenance
            self._listener = None
            self._endpoint = None
            self._client = None
            self._maintenance = None

        if listener is not None:
            try:
                listener.stop()
            except Exception:
                pass
        # A promoted proxy may be running background index batches: finish
        # them before another process can take the lock over.
        if maintenance is not None:
            maintenance.stop()
        DEFAULT_REFRESHER.shutdown(timeout=REFRESHER_SHUTDOWN_TIMEOUT_SECONDS)
        if endpoint is not None:
            try:
                release_daemon_lock(endpoint)
            except Exception:
                pass
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


def _startup_auto_migrate() -> str | None:
    """Apply pending migrations automatically on startup when opted in.

    Controlled by ``TQMEMORY_MIGRATE_ON_STARTUP=1``. Only runs when this
    process is primary or standalone (we own storage). Takes a rolling
    snapshot before applying. Returns a short status string on attempt,
    or None if skipped.
    """
    global _auto_migration_result
    if os.environ.get(ENV_MIGRATE_ON_STARTUP, "").strip() not in {"1", "true", "yes"}:
        return None
    if _cached_bootstrap is None or _cached_bootstrap.role not in ("primary", "standalone"):
        return None
    try:
        _, store = build_runtime_context()
        from .migrations import apply_pending, create_snapshot, detect_status

        statuses = detect_status(store)
        if not any(s.needs_upgrade for s in statuses.values()):
            _startup_log("auto-migrate: no pending migrations")
            _auto_migration_result = "skipped: nothing pending"
            return _auto_migration_result

        _startup_log("auto-migrate: creating snapshot before applying...")
        snap_path = create_snapshot(store.storage_root)
        _startup_log(f"auto-migrate: snapshot at {snap_path}")

        outcomes = apply_pending(store, dry_run=False, snapshot=False)
        failed = [o for o in outcomes if not o.success]
        if failed:
            errs = "; ".join(f"{o.migration.subsystem.value}: {o.error}" for o in failed)
            _startup_log(f"auto-migrate: {len(failed)} step(s) FAILED — {errs}")
            _auto_migration_result = f"failed: {len(failed)} step(s)"
        else:
            _startup_log(f"auto-migrate: applied {len(outcomes)} step(s) OK")
            _auto_migration_result = f"applied: {len(outcomes)} step(s)"
    except Exception as exc:
        _startup_log(f"auto-migrate: error — {exc}")
        _auto_migration_result = f"error: {exc}"
    return _auto_migration_result


def _warn_about_pending_migrations() -> None:
    """Detect pending schema migrations and surface a warning on stderr.

    Called only in primary/standalone (we own the storage in those roles).
    Never raises — detection failure must not block daemon startup.
    """
    try:
        _, store = build_runtime_context()
        msg = format_pending_warning(store)
        if msg:
            print(msg, file=sys.stderr, flush=True)
    except Exception:
        pass


_BENIGN_DISCONNECT_ERRNOS: frozenset[int] = frozenset(
    {errno.EPIPE, errno.ECONNRESET, errno.ESHUTDOWN, errno.ENOTCONN}
)


def _is_benign_stdio_disconnect(exc: BaseException) -> bool:
    """True when ``exc`` is the client closing the stdio pipe, not a real error.

    Matches the dedicated ``OSError`` subclasses (which may carry no ``errno``,
    e.g. when constructed in tests) and a bare ``OSError`` whose ``errno`` names
    a peer-gone condition on platforms that do not map it to
    ``BrokenPipeError`` / ``ConnectionResetError`` (macOS/Windows can surface
    ``ESHUTDOWN`` / ``ENOTCONN``). Scoped to the transport boundary, where the
    only ``OSError`` that escapes ``.run(transport="stdio")`` is a disconnect —
    tool-handler errors are caught by the MCP framework and never propagate here.
    """
    if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
        return True
    return isinstance(exc, OSError) and exc.errno in _BENIGN_DISCONNECT_ERRNOS


def _reraise_unless_stdio_disconnect(exc: BaseException) -> None:
    """Swallow a client closing the stdio pipe; re-raise anything else.

    When the MCP client (our parent process) closes stdout/stdin — on restart,
    session reload, or graceful shutdown — the anyio stdio transport surfaces a
    disconnect error, usually wrapped in a ``BaseExceptionGroup`` by the
    transport's TaskGroup. That is a normal shutdown signal, not a crash: the
    server should exit cleanly instead of dumping an ``ExceptionGroup``
    traceback and leaving the parent to see "endpoint unreachable".

    Only the benign disconnect leaves are stripped. If the group also carries a
    genuine error (or a cancellation / ``KeyboardInterrupt`` / ``SystemExit``),
    that survivor is re-raised so real failures are never masked; a lone benign
    error returns cleanly. ``BaseExceptionGroup.split`` recurses, so nested
    groups are handled too.
    """
    if isinstance(exc, BaseExceptionGroup):
        _matched, remaining = exc.split(_is_benign_stdio_disconnect)
        if remaining is not None:
            raise remaining
        return
    if _is_benign_stdio_disconnect(exc):
        return
    raise exc


def run_stdio_server() -> None:
    """Entry point used by the CLI. Handles daemon bootstrap transparently."""
    global _cached_bootstrap
    bootstrap = acquire_daemon_role()
    _cached_bootstrap = bootstrap

    _startup_log(
        f"role={bootstrap.role} PID={os.getpid()} "
        f"storage={resolve_storage_root()}"
    )

    if bootstrap.role == "primary" and bootstrap.endpoint is not None:
        # _run_primary migrates AFTER binding the listener (audit H1-residual),
        # so the startup migration is not done here for the primary path.
        _run_primary(bootstrap)
    elif bootstrap.role == "proxy" and bootstrap.client is not None:
        _run_proxy(bootstrap)
    else:
        # Standalone has no listener, so migrate inline before serving.
        _startup_auto_migrate()
        _warn_about_pending_migrations()
        _run_standalone()


def _gate_primary_ready(ready: threading.Event) -> None:
    """Run the startup migration + pending-migration warning, then open the
    ready gate. Shared by normal startup (_run_primary) and failover promotion
    (ProxyRuntime._failover) so a promoted primary never serves writes against a
    possibly-unmigrated store (audit F8)."""
    _startup_auto_migrate()
    _warn_about_pending_migrations()
    ready.set()


def _serve_stdio(dispatcher: Dispatcher, workspace: WorkspaceRuntime | None) -> None:
    """Serve one client until it disconnects, then close the tasks it left open."""

    world = WorldSession.from_env()
    try:
        build_server(dispatcher, workspace=workspace, world=world).run(transport="stdio")
    finally:
        if world is not None:
            world.end(dispatcher)


def _run_primary(bootstrap: BootstrapResult) -> None:
    endpoint = bootstrap.endpoint
    assert endpoint is not None  # guarded by run_stdio_server
    dispatcher = make_local_dispatcher(scope_locks=DEFAULT_SCOPE_LOCKS)
    ready = threading.Event()

    def _listener_handler(tool: str, kwargs: Mapping[str, Any]) -> Any:
        # Listener thread uses same dispatcher, which holds the shared lock.
        return dispatcher(tool, kwargs)

    # Bind the listener BEFORE the (possibly minutes-long) startup migration so
    # a racing process can reach us and proxy instead of judging our lockfile
    # stale and evicting it mid-migration (audit H1-residual). The listener
    # answers HELLO/ping immediately; tool calls are held behind `ready` until
    # migration finishes, so no proxy observes a half-migrated store.
    listener = DaemonListener(
        endpoint,
        _listener_handler,
        ready_event=ready,
    )
    listener.start()
    workspace: WorkspaceRuntime | None = None
    maintenance: IndexMaintenance | None = None
    try:
        workspace = WorkspaceRuntime.start()
        _gate_primary_ready(ready)
        maintenance = IndexMaintenance(resolve_storage_root(), DEFAULT_SCOPE_LOCKS)
        maintenance.start()
        _serve_stdio(dispatcher, workspace)
    except BaseException as exc:
        _reraise_unless_stdio_disconnect(exc)
    finally:
        _stop_primary(listener, endpoint, workspace, maintenance)


# How long shutdown waits for a running background index batch. The daemon
# lock is released only after it, so it bounds how long a successor waits.
REFRESHER_SHUTDOWN_TIMEOUT_SECONDS = 30.0


def _stop_primary(
    listener: DaemonListener,
    endpoint: DaemonEndpoint,
    workspace: WorkspaceRuntime | None,
    maintenance: IndexMaintenance | None = None,
) -> None:
    """Stop serving, finish the background batch, then hand the lock over.

    Another process may become primary as soon as the lock is released; it
    must not write the same project while this process's batch still runs.
    """
    try:
        listener.stop()
    finally:
        try:
            if maintenance is not None:
                maintenance.stop()
            DEFAULT_REFRESHER.shutdown(timeout=REFRESHER_SHUTDOWN_TIMEOUT_SECONDS)
        finally:
            try:
                release_daemon_lock(endpoint)
            finally:
                if workspace is not None:
                    workspace.shutdown()


def _run_proxy(bootstrap: BootstrapResult) -> None:
    client = bootstrap.client
    assert client is not None
    runtime = ProxyRuntime(client)
    workspace: WorkspaceRuntime | None = None
    try:
        workspace = WorkspaceRuntime.start()
        _serve_stdio(runtime, workspace)
    except BaseException as exc:
        _reraise_unless_stdio_disconnect(exc)
    finally:
        try:
            runtime.shutdown()
        finally:
            _shutdown_background(workspace)


def _run_standalone() -> None:
    dispatcher = make_local_dispatcher()
    workspace: WorkspaceRuntime | None = None
    try:
        workspace = WorkspaceRuntime.start()
        _serve_stdio(dispatcher, workspace)
    except BaseException as exc:
        _reraise_unless_stdio_disconnect(exc)
    finally:
        _shutdown_background(workspace)


def _shutdown_background(
    workspace: WorkspaceRuntime | None, maintenance: IndexMaintenance | None = None
) -> None:
    try:
        if maintenance is not None:
            maintenance.stop()
        DEFAULT_REFRESHER.shutdown(timeout=REFRESHER_SHUTDOWN_TIMEOUT_SECONDS)
    finally:
        if workspace is not None:
            workspace.shutdown()


__all__ = [
    "DISPATCH_LOCK_TIMEOUT_SECONDS",
    "ENV_DISPATCH_LOCK_TIMEOUT",
    "GLOBAL_SCOPE_TOOLS",
    "PRODUCT_NAME",
    "SERVER_ID",
    "TOOL_HANDLERS",
    "Dispatcher",
    "MCPServer",
    "ProxyRuntime",
    "build_content_preview",
    "build_current_project_payload",
    "build_runtime_context",
    "build_server",
    "collect_index_status",
    "collect_storage_stats",
    "delete_secret_impl",
    "deprecate_note_impl",
    "get_related_entities_impl",
    "get_secret_impl",
    "hydrate_impl",
    "index_paths_impl",
    "link_entities_impl",
    "lint_knowledge_base_impl",
    "list_secrets_impl",
    "lock_keys_for",
    "make_local_dispatcher",
    "make_proxy_dispatcher",
    "promote_note_impl",
    "recent_context_impl",
    "remember_note_impl",
    "run_stdio_server",
    "self_test_impl",
    "semantic_search_impl",
    "server_info_impl",
    "set_secret_impl",
    "unlink_entities_impl",
]
