"""Tool dispatch: local under scope locks, or proxied to the primary."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .daemon import (
    DaemonClient,
    _startup_log,
)
from .dispatch_common import _resolve_dispatch_lock_timeout
from .identity import (
    ENV_ACTIVE_PROJECT_ID,
    ENV_PROJECT_ID,
    ENV_PROJECT_NAME,
    ENV_PROJECT_ROOT,
    resolve_project_identity,
)
from .locks import DEFAULT_SCOPE_LOCKS, GLOBAL_LOCK_KEY, ScopeLocks, project_lock_key
from .store import (
    ENV_STORAGE_HOME,
    GLOBAL_SCOPE,
    reconcile_project_identity,
    resolve_storage_root,
)
from .tools.docs import (
    _tool_index_paths,
    _tool_lint_knowledge_base,
)
from .tools.graph import (
    _tool_get_related_entities,
    _tool_link_entities,
    _tool_unlink_entities,
)
from .tools.namespace import (
    _tool_bind_project,
    _tool_list_projects,
    _tool_list_scopes,
    _tool_select_project,
    _tool_self_test,
    _tool_server_info,
    _tool_set_project_labels,
    _tool_unbind_project,
)
from .tools.notes import (
    _tool_deprecate_note,
    _tool_hydrate,
    _tool_promote_note,
    _tool_recent_context,
    _tool_remember_note,
)
from .tools.search import _tool_semantic_search
from .tools.secrets import (
    _tool_delete_secret,
    _tool_get_secret,
    _tool_list_secrets,
    _tool_set_secret,
)
from .tools.world import (
    _tool_consolidation_queue,
    _tool_finish_task,
    _tool_get_world_element,
    _tool_procedure_adopt,
    _tool_procedure_approve,
    _tool_procedure_record,
    _tool_record_observation,
    _tool_save_procedure,
    _tool_start_task,
    _tool_update_world_model,
    _tool_world_model_status,
    _tool_world_session_end,
    _tool_world_session_start,
    attach_learning,
)

Dispatcher = Callable[[str, Mapping[str, Any]], Any]

# Environment variables forwarded from proxy -> primary so the primary resolves
# the proxy's project identity (not its own cwd) for cwd-aware tools, AND so the
# secrets vault master-key resolver sees the same passphrase the user set in
# the interactive shell (the primary daemon typically started earlier with a
# stale env and would otherwise raise MasterKeyUnavailable in multi-client
# setups). The daemon's AF_UNIX socket is 0o600 with a 32-byte authkey, so
# the passphrase stays within the same-user local trust boundary.
#
# DEFECT E (cross-client poisoning): because the primary is shared, key
# resolution depends on whichever client last forwarded a value, so a single
# misconfigured client could break secrets for all of them. TQMEMORY_SECRETS_
# PASSPHRASE must therefore be identical across all clients that share the
# daemon, or set on none of them. A forwarded passphrase that does NOT match
# the vault no longer fails silently: the key-fingerprint check (DEFECT B) now
# converts it into a structured ``master_key_mismatch`` error instead of a
# wrong-key derivation that crashes on decrypt.
_FORWARDED_ENV_KEYS: tuple[str, ...] = (
    ENV_PROJECT_ROOT,
    ENV_PROJECT_ID,
    ENV_PROJECT_NAME,
    ENV_STORAGE_HOME,
    "TQMEMORY_SECRETS_PASSPHRASE",
)

# Project-identity keys a proxy call must resolve from its OWN forwarded
# environment (or, when it forwards none, from its forwarded ``_cwd``). They are
# stripped from the shared primary environment before applying a proxy override
# so a proxy started in repository B cannot inherit the primary's repository-A
# namespace. Storage home and the secrets passphrase are deliberately NOT listed
# here: those are process-level and stay the primary's unless the proxy forwards
# its own value.
_PROJECT_IDENTITY_ENV_KEYS: tuple[str, ...] = (
    ENV_ACTIVE_PROJECT_ID,
    ENV_PROJECT_ROOT,
    ENV_PROJECT_ID,
    ENV_PROJECT_NAME,
)


TOOL_HANDLERS: dict[str, Callable[..., Any]] = {
    "server_info": _tool_server_info,
    "list_scopes": _tool_list_scopes,
    "list_projects": _tool_list_projects,
    "select_project": _tool_select_project,
    "set_project_labels": _tool_set_project_labels,
    "bind_project": _tool_bind_project,
    "unbind_project": _tool_unbind_project,
    "self_test": _tool_self_test,
    "remember_note": _tool_remember_note,
    "promote_note": _tool_promote_note,
    "deprecate_note": _tool_deprecate_note,
    "semantic_search": _tool_semantic_search,
    "hydrate": _tool_hydrate,
    "recent_context": _tool_recent_context,
    "index_paths": _tool_index_paths,
    "lint_knowledge_base": _tool_lint_knowledge_base,
    "link_entities": _tool_link_entities,
    "unlink_entities": _tool_unlink_entities,
    "get_related_entities": _tool_get_related_entities,
    "set_secret": _tool_set_secret,
    "get_secret": _tool_get_secret,
    "list_secrets": _tool_list_secrets,
    "delete_secret": _tool_delete_secret,
    "start_task": _tool_start_task,
    "record_observation": _tool_record_observation,
    "finish_task": _tool_finish_task,
    "consolidation_queue": _tool_consolidation_queue,
    "update_world_model": _tool_update_world_model,
    "save_procedure": _tool_save_procedure,
    "get_world_element": _tool_get_world_element,
    "world_model_status": _tool_world_model_status,
    # Called by the server itself and by the `procedure` command. The MCP catalog does not
    # offer them: an agent has no tool to approve a procedure or to report a passed test.
    "world_procedure_adopt": _tool_procedure_adopt,
    "world_procedure_approve": _tool_procedure_approve,
    "world_procedure_record": _tool_procedure_record,
    "world_session_start": _tool_world_session_start,
    "world_session_end": _tool_world_session_end,
}


# Name of the tool currently holding the shared dispatch lock, so a contention
# failure can say WHICH operation is blocking instead of only that something
# is. Guarded by its own short lock; a plain dict avoids a `global` rebind.
_DISPATCH_HOLDER: dict[str, str | None] = {"tool": None}
_DISPATCH_HOLDER_LOCK = threading.Lock()


# Tools that write global memory whatever their arguments say.
GLOBAL_SCOPE_TOOLS = frozenset({"promote_note", "self_test"})
# Tools that write global memory when called with scope="global". Reading
# global memory (search, hydrate, recent_context, related entities) takes no
# global lock: every store write is an atomic file replace and LanceDB reads
# are versioned. A global or hybrid search takes the global lock itself, only
# around its refresh of the global mirror, so it never holds it across its
# project's refresh.
_GLOBAL_WRITE_TOOLS = frozenset({"remember_note", "deprecate_note", "link_entities", "unlink_entities"})
# Lock key for a call whose project cannot be resolved; its handler then
# reports the real error. Outside the project namespace, so no project's key.
_UNRESOLVED_LOCK_KEY = "unresolved"
_CATALOG_WRITE_TOOLS = frozenset({"set_project_labels", "bind_project", "unbind_project"})


def lock_keys_for(tool: str, kwargs: Mapping[str, Any], project_id: str | None) -> list[str]:
    """Lock keys for one call: its project, then the global scope if touched."""

    project_key = project_lock_key(project_id) if project_id is not None else _UNRESOLVED_LOCK_KEY
    scope = str(kwargs.get("scope") or "").strip().lower()
    if tool in _CATALOG_WRITE_TOOLS:
        return [project_key, GLOBAL_LOCK_KEY]
    if tool in GLOBAL_SCOPE_TOOLS or (tool in _GLOBAL_WRITE_TOOLS and scope == GLOBAL_SCOPE):
        return [project_key, GLOBAL_LOCK_KEY]
    return [project_key]


def _lock_project_identity(
    cwd: Path | str | None, environ: Mapping[str, str] | None
) -> tuple[str | None, bool]:
    """Resolve a call's project and whether a mutable folder binding selected it."""

    try:
        candidate = resolve_project_identity(cwd=cwd, environ=environ)
        project = reconcile_project_identity(candidate, resolve_storage_root(environ), cwd=cwd)
        return project.project_id, project.identity_kind == "folder_binding"
    except Exception:
        return None, False


def _without_world_relations(value: Any) -> Any:
    """Hide links to world elements from a client without the world model: it has no tool to follow them."""

    if isinstance(value, list):
        return [_without_world_relations(item) for item in value]
    if not isinstance(value, dict):
        return value
    cleaned = {name: _without_world_relations(item) for name, item in value.items()}
    if isinstance(cleaned.get("relations"), list):
        cleaned["relations"] = [
            item for item in cleaned["relations"]
            if not (isinstance(item, dict) and any(str(end).startswith("world://") for end in item.values()))
        ]
    return cleaned


def _run(tool: str, handler: Callable[..., Any], kwargs: dict[str, Any], cwd: Any, environ: Any) -> Any:
    """Run one handler; for a client with the world model, add its learning block to the result.

    The block is an addition: whatever goes wrong with it, the tool's own result is returned.
    """

    result = handler(kwargs, cwd=cwd, environ=environ)
    context = kwargs.get("_world")
    if not isinstance(context, Mapping) or not context:
        return _without_world_relations(result)
    try:
        return attach_learning(tool, kwargs, result, context, cwd=cwd, environ=environ)
    except Exception as exc:
        _startup_log(f"learning block skipped for {tool!r}: {type(exc).__name__}: {exc}")
        return result


def make_local_dispatcher(
    *,
    dispatch_lock: threading.RLock | None = None,
    scope_locks: ScopeLocks | None = None,
    dispatch_lock_timeout: float | None = None,
    default_cwd: Path | str | None = None,
    default_environ: Mapping[str, str] | None = None,
) -> Dispatcher:
    """Return a dispatcher that runs tools in-process.

    Each call takes the lock of the project it acts on, plus the global-scope
    lock when it touches global memory, so MemoryStore / LanceDB access stays
    single-writer per scope while different projects run in parallel. The
    locks are shared by the primary's stdio handler and its daemon listener
    workers (``DEFAULT_SCOPE_LOCKS`` unless ``scope_locks`` is given).
    Passing ``dispatch_lock`` instead serializes every call on that one lock.

    Lock acquisition is bounded by ``dispatch_lock_timeout``: if another
    operation still holds the lock after that, the call fails fast with an
    explicit "server busy" error instead of queueing until the MCP host's
    tool-call timeout (issue #103). ``None`` resolves the bound from
    ``TQMEMORY_DISPATCH_LOCK_TIMEOUT``; a value <= 0 waits without a bound.
    """

    locks = scope_locks or DEFAULT_SCOPE_LOCKS
    timeout = (
        _resolve_dispatch_lock_timeout() if dispatch_lock_timeout is None else dispatch_lock_timeout
    )

    def _dispatch(tool: str, kwargs: Mapping[str, Any]) -> Any:
        handler = TOOL_HANDLERS.get(tool)
        if handler is None:
            raise ValueError(f"Unknown tool: {tool}")
        merged_kwargs = dict(kwargs)
        cwd_override = merged_kwargs.pop("_cwd", None)
        environ_override = merged_kwargs.pop("_environ", None)
        required_project_id = merged_kwargs.pop("_required_project_id", None)
        selected_project_id = merged_kwargs.pop("_selected_project_id", None)
        resolved_cwd = cwd_override if cwd_override is not None else default_cwd
        resolved_environ: Mapping[str, str] | None = None
        if environ_override is not None:
            # Proxy call: resolve project identity from the proxy's forwarded
            # values only. Drop the primary's identity keys first so an empty or
            # partial ``_environ`` cannot leak the primary's namespace (issue #1).
            resolved_environ = {
                key: value
                for key, value in os.environ.items()
                if key not in _PROJECT_IDENTITY_ENV_KEYS
            }
            resolved_environ.update({str(k): str(v) for k, v in environ_override.items()})
        else:
            resolved_environ = default_environ
        if selected_project_id is not None:
            resolved_environ = dict(os.environ if resolved_environ is None else resolved_environ)
            resolved_environ[ENV_ACTIVE_PROJECT_ID] = str(selected_project_id)
        resolved_project_id, uses_binding = _lock_project_identity(resolved_cwd, resolved_environ)
        if required_project_id is not None and resolved_project_id != required_project_id:
            selected_name = "Selected project" if selected_project_id is not None else "Selected folder"
            hint = "check project availability" if selected_project_id is not None else "check its binding"
            raise ValueError(
                f"{selected_name} no longer resolves to project {required_project_id}; "
                f"{hint} before continuing"
            )
        if dispatch_lock is None:
            keys = lock_keys_for(tool, merged_kwargs, resolved_project_id)
            if (uses_binding or required_project_id is not None) and GLOBAL_LOCK_KEY not in keys:
                keys = [*keys, GLOBAL_LOCK_KEY]
            with locks.hold(keys, timeout=timeout, tool=tool):
                if (uses_binding or required_project_id is not None) and (
                    _lock_project_identity(resolved_cwd, resolved_environ)[0] != resolved_project_id
                ):
                    subject = "selection" if selected_project_id is not None else "binding"
                    raise ValueError(f"Project {subject} changed while waiting for the memory lock; retry after checking it")
                return _run(tool, handler, merged_kwargs, resolved_cwd, resolved_environ)
        lock = dispatch_lock
        acquired = lock.acquire(timeout=timeout) if timeout > 0 else lock.acquire()
        if not acquired:
            with _DISPATCH_HOLDER_LOCK:
                holder = _DISPATCH_HOLDER["tool"]
            blocker = f"{holder!r}" if holder else "another operation"
            message = (
                f"memory server busy: {blocker} holds the dispatch lock "
                f"(waited {timeout:g}s); retry this call later"
            )
            # Log too: the caller only sees its own failed tool, while the
            # holder's name is the part that makes the stall diagnosable.
            _startup_log(f"dispatch lock contention: {tool!r} gave up, held by {blocker}")
            raise RuntimeError(message)
        with _DISPATCH_HOLDER_LOCK:
            previous_holder = _DISPATCH_HOLDER["tool"]
            _DISPATCH_HOLDER["tool"] = tool
        try:
            if (uses_binding or required_project_id is not None) and (
                _lock_project_identity(resolved_cwd, resolved_environ)[0] != resolved_project_id
            ):
                subject = "selection" if selected_project_id is not None else "binding"
                raise ValueError(f"Project {subject} changed while waiting for the memory lock; retry after checking it")
            return _run(tool, handler, merged_kwargs, resolved_cwd, resolved_environ)
        finally:
            # Restore rather than clear: RLock is reentrant, so a nested
            # dispatch must hand the slot back to its caller, not blank it.
            with _DISPATCH_HOLDER_LOCK:
                _DISPATCH_HOLDER["tool"] = previous_holder
            lock.release()

    return _dispatch


def make_proxy_dispatcher(client: DaemonClient) -> Dispatcher:
    """Return a dispatcher that forwards every call to the primary via RPC."""

    def _collect_env() -> dict[str, str]:
        collected: dict[str, str] = {}
        for key in _FORWARDED_ENV_KEYS:
            value = os.environ.get(key)
            if value is not None:
                collected[key] = value
        return collected

    def _dispatch(tool: str, kwargs: Mapping[str, Any]) -> Any:
        payload = dict(kwargs)
        payload["_cwd"] = str(Path(payload.get("_cwd") or os.getcwd()).resolve())
        payload["_environ"] = _collect_env()
        return client.call(tool, payload)

    return _dispatch
