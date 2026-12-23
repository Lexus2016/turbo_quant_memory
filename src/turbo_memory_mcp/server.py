"""Phase 4 stdio MCP server for Turbo Quant Memory."""

from __future__ import annotations

import errno
import json
import os
import sys
import threading
from collections.abc import Callable, Mapping
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.types import CallToolResult, TextContent

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:  # pragma: no cover - compatibility for current stable SDK
    from mcp.server.fastmcp import FastMCP as MCPServer

from .contracts import (
    DEFAULT_QUERY_MODE,
    PRODUCT_NAME,
    SERVER_ID,
    build_health_payload,
    build_scope_payload,
    build_self_test_payload,
    build_server_info_payload,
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
    _resolve_dispatch_lock_timeout,
    build_content_preview,
    build_current_project_payload,
    build_runtime_context,
)
from .identity import (
    ENV_ACTIVE_PROJECT_ID,
    ENV_PROJECT_ID,
    ENV_PROJECT_NAME,
    ENV_PROJECT_ROOT,
    resolve_project_identity,
)
from .index_maintenance import IndexMaintenance
from .index_sync import (
    DEFAULT_REFRESHER,
)
from .ingestion import assess_project_index_freshness
from .locks import DEFAULT_SCOPE_LOCKS, GLOBAL_LOCK_KEY, ScopeLocks, project_lock_key
from .migrations import format_pending_warning
from .project_catalog import (
    bind_project as bind_project_folder,
)
from .project_catalog import (
    list_projects as list_catalog_projects,
)
from .project_catalog import (
    resolve_folder,
)
from .project_catalog import (
    set_project_labels as update_project_labels,
)
from .project_catalog import (
    unbind_project as unbind_project_folder,
)
from .retrieval import format_probe_error, probe_read_path
from .retrieval_index import RetrievalIndex
from .store import (
    ENV_STORAGE_HOME,
    GLOBAL_SCOPE,
    MARKDOWN_FORMAT_VERSION,
    PROJECT_SCOPE,
    RETRIEVAL_FORMAT_VERSION,
    MemoryStore,
    detect_orphaned_buckets,
    reconcile_project_identity,
    resolve_storage_root,
)
from .telemetry import build_usage_snapshot
from .tools.docs import (
    _tool_index_paths,
    _tool_lint_knowledge_base,
    index_paths_impl,
    lint_knowledge_base_impl,
)
from .tools.graph import (
    _tool_get_related_entities,
    _tool_link_entities,
    _tool_unlink_entities,
    get_related_entities_impl,
    link_entities_impl,
    unlink_entities_impl,
)
from .tools.notes import (
    _tool_deprecate_note,
    _tool_hydrate,
    _tool_promote_note,
    _tool_recent_context,
    _tool_remember_note,
    deprecate_note_impl,
    hydrate_impl,
    promote_note_impl,
    recent_context_impl,
    remember_note_impl,
)
from .tools.search import (
    _tool_semantic_search,
    semantic_search_impl,
)
from .tools.secrets import (
    _tool_delete_secret,
    _tool_get_secret,
    _tool_list_secrets,
    _tool_set_secret,
    delete_secret_impl,
    get_secret_impl,
    list_secrets_impl,
    set_secret_impl,
)
from .workspace.models import FILE_CHANGED, FILE_DELETED, SessionRow, VersionRecord
from .workspace.paths import to_relative
from .workspace.runtime import WorkspaceRuntime
from .workspace.status import PEER_IDLE_AFTER_S, iso_time, writer_hint

_cached_bootstrap: BootstrapResult | None = None
_auto_migration_result: str | None = None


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


WORKSPACE_DISABLED_REASON = "TQMEMORY_WORKSPACE_DISABLE is set"
_WORKSPACE_INSTRUCTIONS = (
    " When several agents share one working tree: call workspace_status at session start, "
    "announce_work when starting a feature and finish_work when done; read the `workspace` field "
    "whenever a response carries it and re-read any file another session changed before writing it; "
    "file_history and restore_file recover overwritten files. Call workspace_status before editing a file "
    "another session may have touched, and before every commit while other sessions are live. While other "
    "sessions are live, never run destructive git commands (checkout -- ., reset --hard, stash, clean, branch "
    "switch) without the human's explicit confirmation. A session under `idle_sessions` made no tqmemory call "
    f"for {int(PEER_IDLE_AFTER_S // 60)}+ minutes and is not an active peer; a session's mere presence or old "
    "last_activity_at is never a reason to postpone work, only `overlaps` and `recent_changes` are."
)


HOOK_OUTPUT_KEY = "hookSpecificOutput"
_TEXT_DIGEST_MORE = "[workspace] call workspace_status for details"


def _text_digest(digest: Mapping[str, Any]) -> str:
    """Pending workspace lines appended to a plain-text tool result."""

    lines = [f"[workspace] {line}" for line in digest.get("new", [])]
    return "\n\n" + "\n".join([*lines, _TEXT_DIGEST_MORE])


def _describe_workspace(workspace: WorkspaceRuntime | None) -> dict[str, Any]:
    """The ``workspace`` block of health and server_info; fails open to a degraded block."""

    if workspace is None:
        return _fallback_workspace_block(
            enabled=False, state="disabled", reason=WORKSPACE_DISABLED_REASON
        )
    try:
        return workspace.describe()
    except Exception as exc:
        return _fallback_workspace_block(
            enabled=True, state="degraded", reason=str(exc) or type(exc).__name__
        )


def _fallback_workspace_block(*, enabled: bool, state: str, reason: str) -> dict[str, Any]:
    """Same keys as WorkspaceRuntime.describe(), for when no runtime can describe itself."""

    return {
        "enabled": enabled,
        "state": state,
        "reason": reason,
        "workspace": None,
        "db_path": None,
        "live_sessions": None,
        "idle_sessions": None,
        "journal": {
            "state": "off",
            "reason": None,
            "owner_session": None,
            "over_cap": False,
            "this_session_owns": False,
        },
        "coverage": None,
    }


_NOT_RUNNING_REASON = "change journal is not running"
_HINT_PAGE_SIZE = 200
_HINT_SCAN_LIMIT = 5000


def _no_journal(workspace: WorkspaceRuntime) -> dict[str, Any]:
    """Why the journal cannot serve a request: a failed database is degraded, a refused or stopped journal unavailable."""

    if workspace.db is None:
        return {"status": "degraded", "reason": workspace.degraded_reason or "coordination database is not open"}
    reason = (
        workspace.workspace.journal_refusal
        or workspace.journal_state().get("reason")
        or workspace.degraded_reason
        or _NOT_RUNNING_REASON
    )
    return {"status": "unavailable", "reason": reason}


def _change_details(workspace: WorkspaceRuntime, version_ids: set[int]) -> dict[int, dict[str, Any]]:
    """Recorded event detail for the given versions, found by scanning the change events newest first.

    Bounded by ``_HINT_SCAN_LIMIT``; a read failure yields no details, so hints fall back to what the version row says.
    """

    db = workspace.db
    if db is None or not version_ids:
        return {}
    root_key = workspace.workspace.root_key
    found: dict[int, dict[str, Any]] = {}
    try:
        upper = db.max_event_id(root_key)
        before = upper + 1
        scanned = 0
        while len(found) < len(version_ids) and scanned < _HINT_SCAN_LIMIT:
            page = db.events_window(
                root_key,
                (FILE_CHANGED, FILE_DELETED),
                upper_id=upper,
                before_id=before,
                limit=_HINT_PAGE_SIZE,
            )
            if not page:
                break
            for event in page:
                version_id = event.detail.get("version_id")
                if isinstance(version_id, int) and version_id in version_ids:
                    found[version_id] = event.detail
            scanned += len(page)
            before = page[-1].event_id
    except Exception:
        return found
    return found


def _session_rows(workspace: WorkspaceRuntime) -> dict[str, SessionRow] | None:
    """Live session rows by id, or None when the table could not be read. A failed read is never "no sessions"."""

    db = workspace.db
    if db is None:
        return None
    try:
        return {row.session_id: row for row in db.list_sessions(workspace.workspace.root_key)}
    except Exception:
        return None


def _writer_hint(
    record: VersionRecord,
    sessions: Mapping[str, SessionRow] | None,
    detail: Mapping[str, Any] | None,
) -> str:
    """A hint about who may have written a version. Inferred writers are never stated as fact, a failed lookup
    never asserts that a session ended, and a version without a recorded feature is never labelled with the
    session's current feature."""

    recorded = detail.get("feature") if detail is not None else None
    feature = recorded if isinstance(recorded, str) else ""
    if record.attribution != "inferred":
        return writer_hint(record.attribution, None, feature)
    if sessions is None:
        uncertain = "inside another session's announced area"
        return f"{uncertain} ({feature})" if feature else uncertain
    session = sessions.get(record.session_id) if record.session_id is not None else None
    if session is None and feature:
        return f"inside an announced area ({feature}); that session has ended"
    return writer_hint(record.attribution, session, feature)


def _version_view(record: VersionRecord, hint: str) -> dict[str, Any]:
    return {
        "version_id": record.version_id,
        "kind": record.kind,
        "size": record.size,
        "observed_at": iso_time(record.observed_at),
        "attribution": record.attribution,
        "session_id": record.session_id,
        "writer_hint": hint,
    }


def _file_history(workspace: WorkspaceRuntime, path: str, limit: int) -> dict[str, Any]:
    journal = workspace.journal
    if journal is None:
        return _no_journal(workspace)
    rel = to_relative(workspace.workspace, path.replace("\\", "/"))
    records = journal.history(rel, limit)
    details = _change_details(workspace, {record.version_id for record in records})
    sessions = _session_rows(workspace)
    return {
        "status": "ok",
        "path": rel,
        "versions": [
            _version_view(record, _writer_hint(record, sessions, details.get(record.version_id)))
            for record in records
        ],
    }


def _restore_file(workspace: WorkspaceRuntime, path: str, version: str) -> dict[str, Any]:
    target: int | Literal["HEAD"]
    if version == "HEAD":
        target = "HEAD"
    elif version.isdecimal():
        target = int(version)
    else:
        return {"status": "error", "reason": "version must be a version id or HEAD"}
    journal = workspace.journal
    if journal is None:
        return _no_journal(workspace)
    rel = to_relative(workspace.workspace, path.replace("\\", "/"))
    return journal.restore(rel, target)


def build_server(dispatcher: Dispatcher, workspace: WorkspaceRuntime | None = None) -> MCPServer:
    mcp = MCPServer(
        SERVER_ID,
        instructions=(
            "Use remember_note(..., kind=..., scope=\"project\") to store typed project notes, "
            "promote reusable knowledge into global scope, deprecate stale notes without deleting "
            "history, retrieve compact "
            "project/global/hybrid memory, hydrate fuller local context through "
            "hydrate(...), index Markdown roots through index_paths(...), and run "
            "lint_knowledge_base(...) to detect broken links, orphans, and duplicate titles. "
            "To exclude directories or files from indexing, create a .tqmemoryignore file "
            "in the project root with glob patterns (one per line, # for comments). "
            "Example patterns: 'workspace-*' skips dirs matching the glob, "
            "'data/reports/*.md' skips specific paths." + _WORKSPACE_INSTRUCTIONS
        ),
        json_response=True,
        log_level="ERROR",
    )

    def _begin_workspace_call() -> None:
        """Record the caller's client name once and refresh this session's activity. Raises on failure."""
        if workspace is None:
            return
        try:
            client = mcp.get_context().request_context.session.client_params.clientInfo
            name, version = client.name, client.version
        except (LookupError, AttributeError):
            name, version = None, None
        workspace.note_client(name, version)
        workspace.touch()

    def _decorate(result: Any) -> Any:
        """Presence on every memory call. Pending lines go into dict results as a field and into text results as
        trailing lines. Fails open to the result unchanged."""
        if workspace is None:
            return result
        try:
            _begin_workspace_call()
            # A hook payload is consumed by Claude Code, so it must not advance the cursor and lose the update.
            if isinstance(result, dict) and HOOK_OUTPUT_KEY in result:
                return result
            digest = workspace.digest()
            if digest is None:
                return result
            if isinstance(result, str):
                return result + _text_digest(digest)
            if isinstance(result, dict):
                return {**result, "workspace": digest}
            return result
        except Exception:
            return result

    selected_folder: Path | None = None
    selected_project_id: str | None = None

    def _memory_call(tool: str, kwargs: Mapping[str, Any]) -> Any:
        payload = dict(kwargs)
        if selected_folder is not None:
            payload["_cwd"] = str(selected_folder)
            if tool not in {"health", "list_scopes", "list_projects", "bind_project", "unbind_project", "set_project_labels"}:
                payload["_required_project_id"] = selected_project_id
        elif selected_project_id is not None and tool not in {
            "list_projects", "set_project_labels", "bind_project", "unbind_project", "select_project"
        }:
            payload["_selected_project_id"] = selected_project_id
            if tool not in {"health", "list_scopes"}:
                payload["_required_project_id"] = selected_project_id
        return _decorate(dispatcher(tool, payload))

    def _with_workspace_block(result: Any) -> Any:
        """health and server_info carry the workspace description; a digest, if any, is merged into it."""
        if not isinstance(result, dict):
            return result
        block = _describe_workspace(workspace)
        digest = result.get("workspace")
        if isinstance(digest, dict):
            block = {**block, **digest}
        if selected_folder is not None and workspace is not None and selected_folder != workspace.workspace.root:
            block["bound_folder_notice"] = (
                "Memory tools use the bound folder; workspace_status and file history "
                "still describe the MCP process's original working tree."
            )
        return {**result, "workspace": block}

    def _workspace_call(action: Callable[[WorkspaceRuntime], dict[str, Any]]) -> dict[str, Any]:
        """Run a workspace tool directly against the runtime. Never touches the memory dispatcher or its lock."""
        if workspace is None:
            return {"status": "disabled", "reason": WORKSPACE_DISABLED_REASON}
        try:
            _begin_workspace_call()
            return action(workspace)
        except ValueError as exc:
            return {"status": "error", "reason": str(exc)}
        except Exception as exc:
            return {"status": "degraded", "reason": str(exc) or type(exc).__name__}

    @mcp.tool()
    def health() -> dict[str, Any]:
        return _with_workspace_block(_memory_call("health", {}))

    @mcp.tool()
    def server_info() -> dict[str, Any]:
        return _with_workspace_block(_memory_call("server_info", {}))

    @mcp.tool()
    def list_scopes() -> dict[str, Any]:
        return _memory_call("list_scopes", {})

    @mcp.tool()
    def list_projects() -> dict[str, Any]:
        """List saved projects with labels and explicitly bound folders."""
        return _memory_call("list_projects", {})

    @mcp.tool()
    def select_project(project_id: str | None = None) -> dict[str, Any]:
        """Select an existing project by ID for this connection; omit ID to reset.

        Вибирає наявний проєкт для цього підключення; без ідентифікатора скидає вибір.
        """
        nonlocal selected_folder, selected_project_id
        result = _decorate(dispatcher("select_project", {"project_id": project_id}))
        selected_folder = None
        selected_project_id = result["project_id"] if project_id is not None else None
        return result

    @mcp.tool()
    def set_project_labels(project_id: str, labels: list[str]) -> dict[str, Any]:
        """Set display-only labels for an existing project id."""
        return _memory_call("set_project_labels", {"project_id": project_id, "labels": labels})

    @mcp.tool()
    def bind_project(project_id: str, path: str = ".") -> dict[str, Any]:
        """Bind a folder to an existing project and use it in this MCP session.

        The folder must already exist. This does not index its files. Use the
        exact project_id from list_projects; labels are never identifiers.
        """
        nonlocal selected_folder, selected_project_id
        result = _memory_call("bind_project", {"project_id": project_id, "path": path})
        selected_folder = Path(result["path"])
        selected_project_id = result["project_id"]
        return result

    @mcp.tool()
    def unbind_project(path: str = ".") -> dict[str, Any]:
        """Remove an exact folder binding; reset this session if it used it."""
        nonlocal selected_folder, selected_project_id
        result = _memory_call("unbind_project", {"path": path})
        if selected_folder == Path(result["path"]):
            selected_folder = None
            selected_project_id = None
        return result

    @mcp.tool()
    def self_test() -> dict[str, Any]:
        return _memory_call("self_test", {})

    @mcp.tool()
    def remember_note(
        title: str,
        content: str,
        kind: str,
        tags: list[str] | None = None,
        source_refs: list[str] | None = None,
        scope: str = "project",
        provenance: str = "agent",
        tier: str | None = None,
    ) -> dict[str, Any]:
        """Store a typed project note. kind must be exactly one of: lesson, decision, pattern, handoff.

        tags: 2-3 lowercase tags are strongly recommended — tags are the only way
          to FILTER notes; an untagged note is reachable by semantic_search alone.
        source_refs: the files / notes / issues this note is about. Pass them as
          entity URIs (note://<id>, file://<relative/path>, issue://KEY,
          https://...) and they are auto-linked into the knowledge graph as
          `references` relations, so get_related_entities can later surface them.
        provenance: who originated the note. Use "human-explicit" when the USER
          asked to remember something ("remember this", "save that"); "agent" for
          your own observations (the default); "external-tool" for API/tool data;
          "system" for automatic processes.
        tier: normally derived from `kind` (handoff -> episodic, every other kind
          -> durable). Override e.g. tier="durable" to keep a `handoff` in the
          default-searchable set, or tier="episodic" to keep a noisy lesson out of
          regular search.

        After storing, connect the note with link_entities(source_uri="note://<id>",
        ...) when it relates to a file, issue, or prior note — the response echoes
        the note's uri and hints this when the note still has no relations.
        """
        return _memory_call(
            "remember_note",
            {
                "title": title,
                "content": content,
                "kind": kind,
                "tags": tags,
                "source_refs": source_refs,
                "scope": scope,
                "provenance": provenance,
                "tier": tier,
            },
        )

    @mcp.tool()
    def promote_note(note_id: str) -> dict[str, Any]:
        return _memory_call("promote_note", {"note_id": note_id})

    @mcp.tool()
    def deprecate_note(
        note_id: str,
        scope: str = "project",
        replacement_note_id: str | None = None,
        replacement_scope: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        return _memory_call(
            "deprecate_note",
            {
                "note_id": note_id,
                "scope": scope,
                "replacement_note_id": replacement_note_id,
                "replacement_scope": replacement_scope,
                "reason": reason,
            },
        )

    @mcp.tool()
    def semantic_search(
        query: str,
        scope: str = DEFAULT_QUERY_MODE,
        limit: int = 5,
        tier_filter: list[str] | None = None,
        source_filter: str | None = None,
    ) -> dict[str, Any]:
        """Compact memory retrieval (dense vector + BM25, fused via RRF).

        By default only the `durable` and `reference` tiers are searched, so
        session `handoff` notes (which live in the `episodic` tier) are NOT
        returned. To recover handoffs / session summaries pass
        ``tier_filter=["episodic"]`` (or list every tier to opt everything in).
        For a query-free "where did I leave off" bootstrap at session start,
        prefer the `recent_context` tool instead.

        source_filter narrows results by source type: ``"notes"`` returns only
        memory notes (decisions/lessons/patterns/handoffs), ``"markdown"`` only
        indexed doc blocks. In doc-heavy projects the reference blocks often
        crowd notes out of the top ranks on question-shaped queries — when you
        are asking "what did we decide/learn about X", pass
        ``source_filter="notes"``.
        """
        return _memory_call(
            "semantic_search",
            {
                "query": query,
                "scope": scope,
                "limit": limit,
                "tier_filter": tier_filter,
                "source_filter": source_filter,
            },
        )

    @mcp.tool()
    def hydrate(
        item_id: str,
        scope: str,
        mode: str = "default",
    ) -> dict[str, Any]:
        return _memory_call(
            "hydrate",
            {"item_id": item_id, "scope": scope, "mode": mode},
        )

    @mcp.tool()
    def index_paths(
        paths: list[str] | None = None,
        mode: str = "incremental",
    ) -> dict[str, Any]:
        """Register and index Markdown directories into project memory.

        Supports .tqmemoryignore files (placed in project root or any indexed
        directory) with glob patterns to exclude paths from indexing.
        One pattern per line, # for comments.  Example patterns:
        ``workspace-*`` skips any directory matching the glob;
        ``data/reports/*.md`` skips files matching a path pattern;
        ``backups/`` (trailing slash, as in .gitignore) skips a directory.
        Agent worktrees under ``.claude/worktrees`` are skipped by default.
        """
        return _memory_call("index_paths", {"paths": paths, "mode": mode})

    @mcp.tool()
    def lint_knowledge_base(
        paths: list[str] | None = None,
        max_issues: int = 200,
    ) -> dict[str, Any]:
        return _memory_call(
            "lint_knowledge_base",
            {"paths": paths, "max_issues": max_issues},
        )

    @mcp.tool()
    def link_entities(
        source_uri: str,
        target_uri: str,
        relation_type: str,
        scope: str = "project",
    ) -> dict[str, Any]:
        """Create a Knowledge Graph link between two entities.
        
        Entities are specified using URIs:
          - Note: note://<note_id>
          - File: file://<relative_path> (relative to project root)
          - External: e.g. issue://BUG-404, task://TASK-101
        """
        return _memory_call(
            "link_entities",
            {
                "source_uri": source_uri,
                "target_uri": target_uri,
                "relation_type": relation_type,
                "scope": scope,
            },
        )

    @mcp.tool()
    def unlink_entities(
        source_uri: str,
        target_uri: str,
        relation_type: str | None = None,
        scope: str = "project",
    ) -> dict[str, Any]:
        """Remove a Knowledge Graph link between two entities.

        source_uri / target_uri use the same URI forms as link_entities:
        note://<note_id>, file://<relative/path>, issue://KEY, https://...
        """
        return _memory_call(
            "unlink_entities",
            {
                "source_uri": source_uri,
                "target_uri": target_uri,
                "relation_type": relation_type,
                "scope": scope,
            },
        )

    @mcp.tool()
    def get_related_entities(
        uri: str,
        relation_type: str | None = None,
        scope: str = "hybrid",
    ) -> dict[str, Any]:
        """Query relations involving a specific entity URI.

        uri: the entity to look up, as note://<note_id>, file://<relative/path>,
        issue://KEY, task://KEY, or https://... — the same URI forms link_entities
        accepts. Returns nothing for an entity that has no links yet.
        """
        return _memory_call(
            "get_related_entities",
            {
                "uri": uri,
                "relation_type": relation_type,
                "scope": scope,
            },
        )

    @mcp.tool()
    def set_secret(name: str, value: str) -> dict[str, Any]:
        """Store an encrypted secret in the active project's vault.

        The value is encrypted with AES-256-GCM under a per-project master
        key resolved from TQMEMORY_SECRETS_PASSPHRASE or the OS keyring.
        Secrets are NEVER indexed, embedded, or returned via
        ``semantic_search`` / ``hydrate``. They live in
        ``~/.turbo-quant-memory/projects/<project_id>/secrets/vault.tqv``
        and stay on this machine.
        """
        return _memory_call("set_secret", {"name": name, "value": value})

    @mcp.tool()
    def get_secret(name: str) -> dict[str, Any]:
        """Fetch a project secret by exact name.

        Returns the value in a dedicated ``secret_value`` field (never in
        descriptive text). Status is ``"ok"`` on hit, ``"missing"`` when
        no such name exists, or ``"error"`` with ``setup_hint`` when no
        master key is configured yet.
        """
        return _memory_call("get_secret", {"name": name})

    @mcp.tool()
    def list_secrets() -> dict[str, Any]:
        """List secret names in the active project. Never returns values."""
        return _memory_call("list_secrets", {})

    @mcp.tool()
    def delete_secret(name: str) -> dict[str, Any]:
        """Delete a project secret by exact name."""
        return _memory_call("delete_secret", {"name": name})

    # Annotated[CallToolResult, dict]: the output schema stays the plain dict
    # schema, while format="text" can return bare text content. A `dict | str`
    # return would make FastMCP wrap every payload as {"result": ...}.
    @mcp.tool()
    def recent_context(
        scope: str = DEFAULT_QUERY_MODE,
        limit: int = 10,
        tier_filter: list[str] | None = None,
        format: str = "json",
    ) -> Annotated[CallToolResult, dict[str, Any]]:
        """Query-free session bootstrap: the most recently updated notes.

        Call this FIRST when starting a new session or resuming after a context
        compaction, when you do not yet know what to search for. Returns notes
        ordered by recency (newest first), NOT by relevance — including
        `handoff` notes (episodic tier), which a plain semantic_search hides by
        default. This is the reliable "where did I leave off" entry point.

        scope: 'project' (default), 'global', or 'hybrid'. Use 'hybrid' to also
        surface promoted cross-project knowledge.
        tier_filter: defaults to all tiers (so handoffs are included). Pass e.g.
        ["durable"] to exclude episodic session notes.
        format: 'json' (default); 'text' — compact plain text, one line per
        note with its hydrate handle (about 20% of the JSON size); 'hook' — the
        same text as Claude Code SessionStart hook output. Use 'hook' from a
        SessionStart mcp_tool hook: Claude Code shows the model only an
        mcp_tool hook's JSON additionalContext, never its plain text.
        """
        result = _memory_call(
            "recent_context",
            {"scope": scope, "limit": limit, "tier_filter": tier_filter, "format": format},
        )
        if isinstance(result, str):
            return CallToolResult(
                content=[TextContent(type="text", text=result)],
                structuredContent={"status": "ok", "mode": "recent_context", "format": "text", "text": result},
            )
        return result

    @mcp.tool()
    def announce_work(
        feature: str,
        areas: list[str] | None = None,
        details: str | None = None,
    ) -> dict[str, Any]:
        """Tell the other agents in this working tree what you are changing.

        feature: short name of the work. areas: workspace-relative files or directories
        (globs allowed). Returns the peers whose announced areas overlap yours and recent
        changes inside them. Inferred writers are guesses from announced areas, never facts.
        """
        return _workspace_call(lambda ws: ws.announce_work(feature, areas, details))

    @mcp.tool()
    def finish_work() -> dict[str, Any]:
        """Clear the work this session announced with announce_work."""
        return _workspace_call(lambda ws: ws.finish_work())

    @mcp.tool()
    def workspace_status() -> dict[str, Any]:
        """Overview of the sessions sharing this working tree: peers, overlaps and recent file changes.

        Call it at session start. Inferred writers are guesses from announced areas, never facts.
        Peers that made no tqmemory call for a long time are listed under `idle_sessions`, not in
        `sessions`, and their announced areas are left out of `overlaps`.
        """
        return _workspace_call(lambda ws: ws.status())

    @mcp.tool()
    def file_history(path: str, limit: int = 20) -> dict[str, Any]:
        """Journaled versions of one file in this working tree, newest first.

        Versions are snapshots taken while several sessions share the tree. Use restore_file
        with a version id to bring one back; the overwritten content is kept as a new version.
        """
        return _workspace_call(lambda ws: _file_history(ws, path, limit))

    @mcp.tool()
    def restore_file(path: str, version: str) -> dict[str, Any]:
        """Write a journaled version of one file back into the working tree.

        version: a version id from file_history, or "HEAD" for the committed content.
        The content being overwritten is kept as a new version, so the restore can be undone.
        """
        return _workspace_call(lambda ws: _restore_file(ws, path, version))

    return mcp


# ---------------------------------------------------------------------------
# Tool dispatch (local / proxy)
# ---------------------------------------------------------------------------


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


def _tool_server_info(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return server_info_impl(cwd=cwd, environ=environ)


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


def _tool_list_scopes(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return build_scope_payload()


def _tool_list_projects(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    projects = list_catalog_projects(resolve_storage_root(environ))
    return {"status": "ok", "project_count": len(projects), "projects": projects}


def _tool_select_project(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    project_id = kwargs.get("project_id")
    env = dict(os.environ if environ is None else environ)
    if project_id is None:
        env.pop(ENV_ACTIVE_PROJECT_ID, None)
        project, _ = build_runtime_context(cwd=cwd, environ=env)
        return {"status": "ok", "selection": "automatic", "project_id": project.project_id,
                "project_name": project.project_name}
    if not isinstance(project_id, str) or not project_id.strip():
        raise ValueError("project_id must be a non-empty existing project ID")
    explicit_id = str(env.get(ENV_PROJECT_ID, "")).strip()
    if explicit_id and explicit_id != project_id:
        raise ValueError(f"TQMEMORY_PROJECT_ID={explicit_id!r} overrides the requested selection")
    env[ENV_ACTIVE_PROJECT_ID] = project_id
    project, _ = build_runtime_context(cwd=cwd, environ=env)
    return {"status": "ok", "selection": "explicit", "project_id": project.project_id,
            "project_name": project.project_name}


def _tool_set_project_labels(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    project_id = str(kwargs["project_id"])
    labels = update_project_labels(resolve_storage_root(environ), project_id, kwargs["labels"])
    return {"status": "ok", "project_id": project_id, "labels": labels}


def _tool_bind_project(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    project_id = str(kwargs["project_id"])
    env = os.environ if environ is None else environ
    explicit_id = str(env.get(ENV_PROJECT_ID, "")).strip()
    if explicit_id and explicit_id != project_id:
        raise ValueError(f"TQMEMORY_PROJECT_ID={explicit_id!r} overrides the requested binding")
    folder = bind_project_folder(
        resolve_storage_root(environ), project_id, str(kwargs.get("path", ".")), cwd=cwd
    )
    return {"status": "ok", "project_id": project_id, "path": str(folder), "files_indexed": False}


def _tool_unbind_project(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    folder = resolve_folder(str(kwargs.get("path", ".")), cwd=cwd, must_exist=False)
    removed = unbind_project_folder(resolve_storage_root(environ), folder)
    return {"status": "ok", "path": str(folder), "removed": removed}


def _tool_self_test(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return self_test_impl(cwd=cwd, environ=environ)


TOOL_HANDLERS: dict[str, Callable[..., Any]] = {
    "health": _tool_health,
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
                return handler(merged_kwargs, cwd=resolved_cwd, environ=resolved_environ)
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
            return handler(merged_kwargs, cwd=resolved_cwd, environ=resolved_environ)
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
        build_server(dispatcher, workspace=workspace).run(transport="stdio")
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
        build_server(runtime, workspace=workspace).run(transport="stdio")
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
        build_server(dispatcher, workspace=workspace).run(transport="stdio")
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


# ---------------------------------------------------------------------------
# Tool implementations (unchanged)
# ---------------------------------------------------------------------------


def server_info_impl(
    *,
    cwd: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    project, store = build_runtime_context(cwd=cwd, environ=environ)
    storage_stats = collect_storage_stats(store)
    index_status = collect_index_status(store, storage_stats=storage_stats)
    usage_stats = build_usage_snapshot(
        store,
        project_id=project.project_id,
        project_name=project.project_name,
        environ=environ,
    )
    migrations = _collect_migrations_status(store)
    orphaned_buckets = detect_orphaned_buckets(store.storage_root)
    return build_server_info_payload(
        storage_root=str(store.storage_root),
        current_project=build_current_project_payload(project),
        storage_stats=storage_stats,
        index_status=index_status,
        usage_stats=usage_stats,
        migrations=migrations,
        orphaned_buckets=orphaned_buckets,
    )


def _collect_migrations_status(store: Any) -> dict[str, Any]:
    """Detailed per-subsystem migration state for server_info responses.

    Lets agents decide on session start whether they should ask the user to
    run `turbo-memory-mcp migrate --apply`. Always returns a dict so clients
    can rely on the field being present; on detection failure the dict
    carries `pending=False` so callers can branch on a single flag.
    """
    try:
        from .migrations import detect_status

        statuses = detect_status(store)
        items = []
        any_pending = False
        for status in statuses.values():
            entry = {
                "subsystem": status.subsystem.value,
                "current_version": int(status.current_version),
                "latest_version": int(status.latest_version),
                "pending": status.needs_upgrade,
                "step_count": len(status.pending),
            }
            if status.error:
                entry["error"] = status.error
            if status.needs_upgrade:
                any_pending = True
            items.append(entry)
        result: dict[str, Any] = {"pending": any_pending, "subsystems": items}
        if any_pending:
            result["hint"] = (
                "Stop all MCP clients, then run "
                "`turbo-memory-mcp migrate --apply` to upgrade. A rolling "
                "snapshot is taken automatically; on failure the CLI prints "
                "the exact `--restore-from` command."
            )
        return result
    except Exception as exc:
        return {"pending": False, "subsystems": [], "error": str(exc)}


def self_test_impl(
    *,
    cwd: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    project, store = build_runtime_context(cwd=cwd, environ=environ)
    payload = build_self_test_payload(
        storage_root=str(store.storage_root),
        current_project=build_current_project_payload(project),
    )
    try:
        read_probe = probe_read_path(store)
    except Exception as exc:
        # Advisory: a probe that itself breaks is not evidence of a broken index.
        payload["read_probe"] = {"state": "unavailable", "error": format_probe_error(exc)}
        return payload
    payload["read_probe"] = read_probe
    if any(scope_probe["state"] == "failed" for scope_probe in read_probe.values()):
        payload["status"] = "degraded"
    return payload


# ---------------------------------------------------------------------------
# Secrets (Phase 9)
# ---------------------------------------------------------------------------


def collect_storage_stats(store: MemoryStore) -> dict[str, Any]:
    snapshot = _cached_storage_snapshot(store)
    retrieval_index = RetrievalIndex(store)

    return {
        "project": {
            "note_count": snapshot["project_note_count"],
            "total_note_count": snapshot["project_total_note_count"],
            "inactive_note_count": snapshot["project_inactive_note_count"],
            "archived_note_count": snapshot["project_archived_note_count"],
            "superseded_note_count": snapshot["project_superseded_note_count"],
            "markdown_root_count": snapshot["markdown_root_count"],
            "markdown_file_count": snapshot["markdown_file_count"],
            "markdown_block_count": snapshot["markdown_block_count"],
            "retrieval_row_count": retrieval_index.count_rows(PROJECT_SCOPE),
            "quarantined_notes": store.scan_quarantined_notes(PROJECT_SCOPE),
        },
        "global": {
            "note_count": snapshot["global_note_count"],
            "total_note_count": snapshot["global_total_note_count"],
            "inactive_note_count": snapshot["global_inactive_note_count"],
            "archived_note_count": snapshot["global_archived_note_count"],
            "superseded_note_count": snapshot["global_superseded_note_count"],
            "retrieval_row_count": retrieval_index.count_rows(GLOBAL_SCOPE),
            "quarantined_notes": store.scan_quarantined_notes(GLOBAL_SCOPE),
        },
    }


def collect_index_status(
    store: MemoryStore,
    *,
    storage_stats: Mapping[str, object] | None = None,
) -> dict[str, Any]:
    stats = dict(storage_stats or collect_storage_stats(store))
    snapshot = _cached_storage_snapshot(store)
    project_stats = dict(stats["project"])
    global_stats = dict(stats["global"])
    freshness_report = assess_project_index_freshness(store, cwd=store.project.project_root)
    project_markdown_manifest = store.read_markdown_manifest()
    project_retrieval_manifest = store.read_project_retrieval_manifest()
    global_retrieval_manifest = store.read_global_retrieval_manifest()

    root_count = int(project_stats["markdown_root_count"])
    file_count = int(project_stats["markdown_file_count"])
    block_count = int(project_stats["markdown_block_count"])
    project_note_count = int(project_stats["note_count"])
    project_row_count = int(project_stats["retrieval_row_count"])
    global_note_count = int(global_stats["note_count"])
    global_row_count = int(global_stats["retrieval_row_count"])
    project_markdown_format_stale = bool(root_count) and (
        project_markdown_manifest is None
        or int(project_markdown_manifest.get("format_version", 0)) != MARKDOWN_FORMAT_VERSION
    )
    project_retrieval_format_stale = (block_count + project_note_count) > 0 and (
        project_retrieval_manifest is None
        or int(project_retrieval_manifest.get("format_version", 0)) != RETRIEVAL_FORMAT_VERSION
    )
    global_retrieval_format_stale = global_note_count > 0 and (
        global_retrieval_manifest is None
        or int(global_retrieval_manifest.get("format_version", 0)) != RETRIEVAL_FORMAT_VERSION
    )

    if root_count == 0 and file_count == 0 and block_count == 0 and project_note_count == 0:
        project_freshness = "empty"
    elif root_count > 0 and file_count == 0 and block_count == 0:
        project_freshness = "not_indexed"
    elif freshness_report["is_stale"] or project_markdown_format_stale or project_retrieval_format_stale:
        project_freshness = "stale"
    elif project_row_count == block_count + project_note_count:
        project_freshness = "fresh"
    else:
        project_freshness = "stale"

    if global_note_count == 0:
        global_freshness = "empty"
    elif not global_retrieval_format_stale and global_row_count == global_note_count:
        global_freshness = "fresh"
    else:
        global_freshness = "stale"

    return {
        "project": {
            "freshness": project_freshness,
            "last_indexed_at": snapshot["last_indexed_at"],
            "last_note_update": snapshot["project_last_note_update"],
            "markdown_format_version": int(project_markdown_manifest.get("format_version", 0))
            if project_markdown_manifest
            else 0,
            "retrieval_format_version": int(project_retrieval_manifest.get("format_version", 0))
            if project_retrieval_manifest
            else 0,
        },
        "global": {
            "freshness": global_freshness,
            "last_note_update": snapshot["global_last_note_update"],
            "retrieval_format_version": int(global_retrieval_manifest.get("format_version", 0))
            if global_retrieval_manifest
            else 0,
        },
    }


@lru_cache(maxsize=32)
def _load_storage_snapshot(
    project_notes_dir: str,
    global_notes_dir: str,
    markdown_roots_dir: str,
    markdown_files_dir: str,
    markdown_blocks_dir: str,
    project_manifest_mtime_ns: int,
    global_manifest_mtime_ns: int,
    markdown_manifest_mtime_ns: int,
) -> dict[str, Any]:
    del project_manifest_mtime_ns, global_manifest_mtime_ns, markdown_manifest_mtime_ns

    project_notes = _read_json_dir(Path(project_notes_dir))
    global_notes = _read_json_dir(Path(global_notes_dir))
    markdown_roots = _read_json_dir(Path(markdown_roots_dir))
    markdown_files = _read_json_dir(Path(markdown_files_dir))
    markdown_blocks = _read_json_dir(Path(markdown_blocks_dir))

    project_note_stats = _count_note_statuses(project_notes)
    global_note_stats = _count_note_statuses(global_notes)

    return {
        "project_note_count": project_note_stats["active"],
        "project_total_note_count": project_note_stats["total"],
        "project_inactive_note_count": project_note_stats["inactive"],
        "project_archived_note_count": project_note_stats["archived"],
        "project_superseded_note_count": project_note_stats["superseded"],
        "global_note_count": global_note_stats["active"],
        "global_total_note_count": global_note_stats["total"],
        "global_inactive_note_count": global_note_stats["inactive"],
        "global_archived_note_count": global_note_stats["archived"],
        "global_superseded_note_count": global_note_stats["superseded"],
        "markdown_root_count": len(markdown_roots),
        "markdown_file_count": len(markdown_files),
        "markdown_block_count": len(markdown_blocks),
        "project_last_note_update": _max_timestamp([note.get("updated_at") for note in project_notes]),
        "global_last_note_update": _max_timestamp([note.get("updated_at") for note in global_notes]),
        "last_indexed_at": _max_timestamp([manifest.get("indexed_at") for manifest in markdown_files]),
    }


def _cached_storage_snapshot(store: MemoryStore) -> dict[str, Any]:
    return _load_storage_snapshot(
        str(store.project_notes_dir()),
        str(store.global_notes_dir()),
        str(store.project_markdown_roots_dir()),
        str(store.project_markdown_files_dir()),
        str(store.project_markdown_blocks_dir()),
        _path_mtime_ns(store.project_manifest_path()),
        _path_mtime_ns(store.global_manifest_path()),
        _path_mtime_ns(store.project_markdown_manifest_path()),
    )


def _read_json_dir(path: Path) -> list[dict[str, object]]:
    if not path.exists():
        return []

    payloads: list[dict[str, object]] = []
    for item_path in sorted(path.glob("*.json")):
        try:
            with item_path.open("r", encoding="utf-8") as handle:
                payloads.append(json.load(handle))
        except (OSError, ValueError) as exc:
            print(
                f"[tqmemory] skipping unreadable json {item_path}: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
    return payloads


def _count_note_statuses(notes: list[dict[str, object]]) -> dict[str, int]:
    archived = 0
    superseded = 0
    active = 0

    for note in notes:
        status = str(note.get("note_status", "active"))
        if status == "archived":
            archived += 1
        elif status == "superseded":
            superseded += 1
        else:
            active += 1

    return {
        "active": active,
        "total": len(notes),
        "inactive": archived + superseded,
        "archived": archived,
        "superseded": superseded,
    }


def _path_mtime_ns(path: Path) -> int:
    if not path.exists():
        return 0
    return int(path.stat().st_mtime_ns)


def _max_timestamp(values: list[object]) -> str | None:
    candidates = [str(value) for value in values if value]
    if not candidates:
        return None
    return max(candidates)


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
