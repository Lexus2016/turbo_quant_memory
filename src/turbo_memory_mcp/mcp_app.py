"""The MCP tool catalog: one function per tool, forwarding to a dispatcher."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Annotated, Any

from mcp.types import CallToolResult, TextContent

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:  # pragma: no cover - compatibility for current stable SDK
    from mcp.server.fastmcp import FastMCP as MCPServer
from .contracts import (
    DEFAULT_QUERY_MODE,
    SERVER_ID,
)
from .dispatcher import Dispatcher
from .mcp_world import WORLD_INSTRUCTIONS, WorldSession, register_world_tools
from .tools.workspace import (
    WORKSPACE_DISABLED_REASON,
    _describe_workspace,
    _file_history,
    _restore_file,
)
from .workspace.runtime import WorkspaceRuntime
from .workspace.status import PEER_IDLE_AFTER_S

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


class _CatalogServer(MCPServer):
    """An MCP server that reports when a client asks for the tool list, the first thing every client does."""

    on_catalog: Callable[[], None] | None = None

    async def list_tools(self) -> Any:
        if self.on_catalog is not None:
            self.on_catalog()
        return await super().list_tools()


def build_server(
    dispatcher: Dispatcher, workspace: WorkspaceRuntime | None = None, world: WorldSession | None = None
) -> MCPServer:
    mcp = _CatalogServer(
        SERVER_ID,
        instructions=(WORLD_INSTRUCTIONS if world is not None else "") + (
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

    def _client_info() -> tuple[str | None, str | None]:
        try:
            client = mcp.get_context().request_context.session.client_params.clientInfo
            return client.name, client.version
        except (LookupError, AttributeError, ValueError):
            return None, None

    def _begin_workspace_call() -> None:
        """Record the caller's client name once and refresh this session's activity. Raises on failure."""
        if workspace is None:
            return
        workspace.note_client(*_client_info())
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
        if world is not None:
            world.client = world.client or _client_info()[0]
            world.tag(payload)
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

    if world is not None:
        def _world_call(tool: str, kwargs: Mapping[str, Any]) -> Any:
            try:
                return _memory_call(tool, kwargs)
            except ValueError as exc:
                if str(exc) != f"Unknown tool: {tool}":
                    raise
                if kwargs.get("format") == "hook":
                    return {}  # a hook has no use for an error; its client would show it as a failure
                return {
                    "status": "error", "code": "server_outdated",
                    "message": "the shared tqmemory process is older than this client and has no world model",
                    "hint": "Restart every MCP client that uses tqmemory, then retry.",
                }

        def _report_session() -> None:
            world.client = world.client or _client_info()[0]
            world.register(dispatcher)

        mcp.on_catalog = _report_session
        register_world_tools(mcp, _world_call)

    return mcp
