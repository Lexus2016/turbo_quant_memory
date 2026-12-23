"""Stable payload contracts for the current MCP tool surface."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from . import __version__

PRODUCT_NAME = "Turbo Quant Memory for AI Agents"
# The PyPI distribution, renamed in 0.28.0. The CONSOLE SCRIPT stayed
# `turbo-memory-mcp` on purpose, so RUNTIME_COMMAND below does not follow.
PACKAGE_NAME = "turbo-quant-memory"
SERVER_ID = "tqmemory"
RUNTIME_COMMAND = "turbo-memory-mcp serve"
REPOSITORY_URL = "https://github.com/Lexus2016/turbo_quant_memory"
TRANSPORT = "stdio"
DEFAULT_WRITE_SCOPE = "project"
DEFAULT_QUERY_MODE = "project"
QUERY_MODES = ("project", "global", "hybrid")
INDEX_MODES = ("full", "incremental")
HYDRATE_MODES = ("default", "related")
RECENT_CONTEXT_FORMATS = ("json", "text", "hook")
PHASE_1_TOOL_NAMES = ("health", "server_info", "list_scopes", "self_test")
PHASE_2_TOOL_NAMES = (*PHASE_1_TOOL_NAMES, "remember_note", "promote_note", "search_memory")
PHASE_3_TOOL_NAMES = (*PHASE_2_TOOL_NAMES, "index_paths")
PHASE_4_TOOL_NAMES = (*PHASE_1_TOOL_NAMES, "remember_note", "promote_note", "semantic_search", "index_paths")
PHASE_5_TOOL_NAMES = (*PHASE_1_TOOL_NAMES, "remember_note", "promote_note", "deprecate_note", "semantic_search", "hydrate", "index_paths")
PHASE_6_TOOL_NAMES = (*PHASE_5_TOOL_NAMES, "lint_knowledge_base")
PHASE_7_TOOL_NAMES = (*PHASE_6_TOOL_NAMES, "link_entities", "unlink_entities", "get_related_entities")
PHASE_9_TOOL_NAMES = (*PHASE_7_TOOL_NAMES, "set_secret", "get_secret", "list_secrets", "delete_secret")
PHASE_10_TOOL_NAMES = (*PHASE_9_TOOL_NAMES, "recent_context")
PHASE_11_TOOL_NAMES = (*PHASE_10_TOOL_NAMES, "announce_work", "finish_work", "workspace_status", "file_history", "restore_file")
CURRENT_TOOL_NAMES = (
    *PHASE_11_TOOL_NAMES[:3],
    "list_projects", "select_project", "set_project_labels", "bind_project", "unbind_project",
    *PHASE_11_TOOL_NAMES[3:],
)
# Offered to clients with the world model on, after the tools above.
WORLD_TOOL_NAMES = (
    "start_task", "record_observation", "finish_task", "consolidation_queue", "update_world_model", "save_procedure",
    "get_world_element", "world_model_status",
)



def build_install_contract() -> dict[str, dict[str, str]]:
    release_ref = f"v{__version__}"
    git_install_ref = f"git+{REPOSITORY_URL}@{release_ref}"
    return {
        "primary": {
            "tool": "uv",
            "command": f"uv tool install {git_install_ref}",
        },
        "fallback": {
            "tool": "pip",
            "command": f"python -m pip install {git_install_ref}",
        },
    }


def build_supported_client_tiers() -> dict[str, list[str]]:
    return {
        "tier_1": ["Claude Code", "Codex", "Gemini CLI", "Cursor", "OpenCode"],
        "tier_2": ["Antigravity"],
    }


def build_contract_snapshot(
    *,
    storage_root: str | None = None,
    current_project: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, object] = {
        "product_name": PRODUCT_NAME,
        "server_id": SERVER_ID,
        "package_name": PACKAGE_NAME,
        "version": __version__,
        "runtime_command": RUNTIME_COMMAND,
        "transport": TRANSPORT,
        "install": build_install_contract(),
        "client_tiers": build_supported_client_tiers(),
        "default_write_scope": DEFAULT_WRITE_SCOPE,
        "default_query_mode": DEFAULT_QUERY_MODE,
        "query_modes": list(QUERY_MODES),
        "index_modes": list(INDEX_MODES),
        "hydrate_modes": list(HYDRATE_MODES),
    }
    if storage_root is not None:
        payload["storage_root"] = storage_root
    if current_project is not None:
        payload["current_project"] = dict(current_project)
    return payload


def build_health_payload(
    *,
    migrations_pending: bool = False,
    migrations_hint: str | None = None,
    daemon_role: str | None = None,
    migration_auto_result: str | None = None,
) -> dict[str, Any]:
    payload = build_contract_snapshot()
    result: dict[str, object] = {
        "status": "ok",
        "transport": payload["transport"],
        "server_id": payload["server_id"],
        "package_name": payload["package_name"],
        "version": payload["version"],
        "migrations_pending": bool(migrations_pending),
    }
    if migrations_pending and migrations_hint:
        result["migrations_hint"] = migrations_hint
    if daemon_role is not None:
        result["daemon_role"] = daemon_role
    if migration_auto_result is not None:
        result["migration_auto_result"] = migration_auto_result
    return result


def build_server_info_payload(
    *,
    storage_root: str,
    current_project: Mapping[str, Any],
    storage_stats: Mapping[str, Any] | None = None,
    index_status: Mapping[str, Any] | None = None,
    usage_stats: Mapping[str, Any] | None = None,
    migrations: Mapping[str, Any] | None = None,
    orphaned_buckets: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    payload = build_contract_snapshot(storage_root=storage_root, current_project=current_project)
    if storage_stats is not None:
        payload["storage_stats"] = dict(storage_stats)
    if index_status is not None:
        payload["index_status"] = dict(index_status)
    if usage_stats is not None:
        payload["usage_stats"] = dict(usage_stats)
    if migrations is not None:
        payload["migrations"] = dict(migrations)
    if orphaned_buckets is not None:
        payload["orphaned_buckets"] = [dict(bucket) for bucket in orphaned_buckets]
    return payload


def build_scope_payload() -> dict[str, Any]:
    scopes = [
        {
            "name": "project",
            "status": "active",
            "writes": "default",
            "note": "Repository-local notes with automatic current-project identity.",
        },
        {
            "name": "global",
            "status": "active",
            "writes": "promotion_only",
            "note": "Reusable notes promoted explicitly from project scope.",
        },
        {
            "name": "hybrid",
            "status": "active",
            "writes": "read_only",
            "note": "Merged project/global retrieval with a strong project bias.",
        },
    ]
    return {
        "status": "ok",
        "server_id": SERVER_ID,
        "default_write_scope": DEFAULT_WRITE_SCOPE,
        "default_query_mode": DEFAULT_QUERY_MODE,
        "query_modes": list(QUERY_MODES),
        "scopes": scopes,
    }


def build_note_item_payload(
    note: Mapping[str, Any],
    *,
    source_path: str,
    confidence: float,
    can_hydrate: bool,
    content_preview: str,
) -> dict[str, Any]:
    payload: dict[str, object] = {
        "title": note["title"],
        "note_kind": note["note_kind"],
        "note_status": note.get("note_status", "active"),
        "content_preview": content_preview,
        "tags": list(note.get("tags", [])),
        "scope": note["scope"],
        "project_id": note["project_id"],
        "project_name": note["project_name"],
        "source_kind": note["source_kind"],
        "item_id": note["note_id"],
        "source_path": source_path,
        "updated_at": note["updated_at"],
        "provenance": note.get("provenance", "agent"),
        "confidence": round(float(confidence), 3),
        "can_hydrate": can_hydrate,
    }
    if note.get("promoted_from"):
        payload["promoted_from"] = dict(note["promoted_from"])
    if note.get("deprecated_at"):
        payload["deprecated_at"] = note["deprecated_at"]
    if note.get("deprecation_reason"):
        payload["deprecation_reason"] = note["deprecation_reason"]
    if note.get("superseded_by"):
        payload["superseded_by"] = dict(note["superseded_by"])
    return payload


def build_note_write_payload(
    note: Mapping[str, Any],
    *,
    source_path: str,
    action: str,
    content_preview: str,
    warning: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, object] = {
        "status": "ok",
        "action": action,
        "item": build_note_item_payload(
            note,
            source_path=source_path,
            confidence=1.0,
            can_hydrate=True,
            content_preview=content_preview,
        ),
    }
    if warning is not None:
        payload["warning"] = warning
    return payload


def build_search_payload(
    *,
    query: str,
    scope: str,
    items: list[dict[str, object]],
    confidence_state: str | None = None,
    warning: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, object] = {
        "status": "ok",
        "query": query,
        "scope": scope,
        "result_count": len(items),
        "items": items,
    }
    if confidence_state is not None:
        payload["confidence_state"] = confidence_state
    if warning is not None:
        payload["warning"] = warning
    return payload


def build_semantic_item_payload(item: Mapping[str, Any]) -> dict[str, Any]:
    payload: dict[str, object] = {
        "scope": item["scope"],
        "project_id": item["project_id"],
        "project_name": item["project_name"],
        "source_kind": item["source_kind"],
        "item_id": item["item_id"],
        "source_path": item["source_path"],
        "title": item["title"],
        "heading_path": list(item.get("heading_path", [])),
        "updated_at": item["updated_at"],
        "score": round(float(item["score"]), 3),
        "confidence": round(float(item["confidence"]), 3),
        "confidence_state": item["confidence_state"],
        "compressed_summary": item["compressed_summary"],
        "key_points": list(item.get("key_points", [])),
        "can_hydrate": bool(item["can_hydrate"]),
    }
    if item.get("block_id"):
        payload["block_id"] = item["block_id"]
    if item.get("warning"):
        payload["warning"] = item["warning"]
    if item.get("note_kind"):
        payload["note_kind"] = item["note_kind"]
    if item.get("note_status"):
        payload["note_status"] = item["note_status"]
    if item.get("element_kind"):
        for name in ("element_kind", "element_status", "version", "last_confirmed_at"):
            payload[name] = item[name]
    if item.get("tier"):
        payload["tier"] = item["tier"]
    if item.get("provenance"):
        payload["provenance"] = item["provenance"]
    if item.get("promoted_from"):
        payload["promoted_from"] = dict(item["promoted_from"])
    if "relations" in item:
        payload["relations"] = list(item["relations"])
    if item.get("element_kind"):
        # The key points of a world element are its whole text, and get_world_element knows the rest.
        for name in ("project_id", "project_name", "source_path", "heading_path", "compressed_summary", "relations"):
            payload.pop(name, None)
    return payload


def build_recent_context_item_payload(
    note: Mapping[str, Any],
    *,
    scope: str,
    source_path: str,
    compressed_summary: str,
    relations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compact, query-free note payload for the `recent_context` bootstrap tool.

    Shaped to be familiar to clients that already consume `semantic_search`
    hits (same key names) but carries no relevance score — ordering is purely
    by recency.
    """
    payload: dict[str, object] = {
        "scope": scope,
        "project_id": note["project_id"],
        "project_name": note["project_name"],
        "source_kind": note["source_kind"],
        "item_id": note["note_id"],
        "source_path": source_path,
        "title": note["title"],
        "note_kind": note["note_kind"],
        "note_status": note.get("note_status", "active"),
        "tags": list(note.get("tags", [])),
        "updated_at": note["updated_at"],
        "provenance": note.get("provenance", "agent"),
        "compressed_summary": compressed_summary,
        "can_hydrate": True,
    }
    if note.get("tier"):
        payload["tier"] = str(note["tier"])
    if note.get("promoted_from"):
        payload["promoted_from"] = dict(note["promoted_from"])
    if relations:
        payload["relations"] = list(relations)
    return payload


def build_recent_context_payload(
    *,
    scope: str,
    items: list[dict[str, object]],
    tier_filter: list[str] | None = None,
) -> dict[str, Any]:
    payload: dict[str, object] = {
        "status": "ok",
        "mode": "recent_context",
        "scope": scope,
        "result_count": len(items),
        "items": items,
    }
    if tier_filter is not None:
        payload["tier_filter"] = list(tier_filter)
    return payload


def render_recent_context_text(payload: Mapping[str, Any]) -> str:
    """Render a `recent_context` payload as plain text for hook injection.

    Claude Code parses hook output that starts with "{" and ends with "}" as
    hook-control JSON instead of adding it to the context, so this must never
    look like a JSON object. One line per note carries the hydrate handle
    (item_id + scope); the summary follows on an indented line.
    """
    scope = payload["scope"]
    items = list(payload["items"])
    if not items:
        return f"# tqmemory recent_context: no notes yet (scope={scope})"
    noun = "note" if len(items) == 1 else "notes"
    lines = [f"# tqmemory recent_context: {len(items)} {noun}, scope={scope}, newest first"]
    for item in items:
        title = " ".join(str(item["title"]).split())
        lines.append(
            f"- {str(item['updated_at'])[:10]} [{item['note_kind']}] {title}"
            f' hydrate("{item["item_id"]}", "{item["scope"]}")'
        )
        if item.get("compressed_summary"):
            lines.append(f"  {item['compressed_summary']}")
    return "\n".join(lines)


def build_recent_context_hook_payload(text: str) -> dict[str, Any]:
    """Wrap rendered recent_context text as Claude Code SessionStart hook output.

    Verified on Claude Code 2.1.289: an mcp_tool hook's plain-text result is
    recorded but never shown to the model, while JSON `additionalContext` is.
    Any extra top-level key would fail Claude Code's hook-output validation.
    """
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}


def build_hydrated_markdown_item_payload(
    block: Mapping[str, Any],
    *,
    project_name: str,
) -> dict[str, Any]:
    heading_path = list(block.get("heading_path", []))
    title = heading_path[-1] if heading_path else str(block["source_path"])
    payload: dict[str, object] = {
        "scope": block["scope"],
        "project_id": block["project_id"],
        "project_name": project_name,
        "source_kind": block["source_kind"],
        "item_id": block["block_id"],
        "block_id": block["block_id"],
        "source_path": block["source_path"],
        "title": title,
        "heading_path": heading_path,
        "updated_at": block["updated_at"],
        "content": block["content_raw"],
    }
    # Markdown blocks are always in the `reference` tier; surface it
    # explicitly so clients can branch on a single field instead of
    # also checking source_kind.
    tier = block.get("tier") or "reference"
    payload["tier"] = str(tier)
    if "relations" in block:
        payload["relations"] = list(block["relations"])
    return payload



def build_hydrated_note_item_payload(
    note: Mapping[str, Any],
    *,
    source_path: str,
) -> dict[str, Any]:
    payload: dict[str, object] = {
        "scope": note["scope"],
        "project_id": note["project_id"],
        "project_name": note["project_name"],
        "source_kind": note["source_kind"],
        "item_id": note["note_id"],
        "title": note["title"],
        "note_kind": note["note_kind"],
        "note_status": note.get("note_status", "active"),
        "source_path": source_path,
        "updated_at": note["updated_at"],
        "content": note["content"],
        "tags": list(note.get("tags", [])),
        "source_refs": list(note.get("source_refs", [])),
    }
    if note.get("tier"):
        payload["tier"] = note["tier"]
    if note.get("provenance"):
        payload["provenance"] = note["provenance"]
    if note.get("promoted_from"):
        payload["promoted_from"] = dict(note["promoted_from"])
    if note.get("deprecated_at"):
        payload["deprecated_at"] = note["deprecated_at"]
    if note.get("deprecation_reason"):
        payload["deprecation_reason"] = note["deprecation_reason"]
    if note.get("superseded_by"):
        payload["superseded_by"] = dict(note["superseded_by"])
    if "relations" in note:
        payload["relations"] = list(note["relations"])
    return payload



def build_hydration_payload(
    *,
    mode: str,
    item: Mapping[str, Any],
    neighbors_before: Sequence[Mapping[str, Any]],
    neighbors_after: Sequence[Mapping[str, Any]],
    neighbor_window: Mapping[str, int],
) -> dict[str, Any]:
    return {
        "status": "ok",
        "mode": mode,
        "scope": item["scope"],
        "source_kind": item["source_kind"],
        "item": dict(item),
        "neighbors_before": [dict(neighbor) for neighbor in neighbors_before],
        "neighbors_after": [dict(neighbor) for neighbor in neighbors_after],
        "neighbor_window": {
            "before": int(neighbor_window["before"]),
            "after": int(neighbor_window["after"]),
        },
    }


def build_indexing_payload(
    *,
    mode: str,
    registered_roots: list[Mapping[str, str]],
    indexed_files: int,
    changed_files: int,
    skipped_files: int,
    deleted_files: int,
    block_count: int,
    missing_roots: Sequence[Mapping[str, str]] | None = None,
    remaining_files: int = 0,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": "ok",
        "mode": mode,
        "registered_roots": [dict(root) for root in registered_roots],
        "indexed_files": indexed_files,
        "changed_files": changed_files,
        "skipped_files": skipped_files,
        "deleted_files": deleted_files,
        "block_count": block_count,
        "remaining_files": remaining_files,
    }
    if missing_roots:
        payload["missing_roots"] = [dict(root) for root in missing_roots]
    return payload


def build_self_test_payload(
    *,
    storage_root: str,
    current_project: Mapping[str, Any],
    world_model: bool = False,
) -> dict[str, Any]:
    tool_names = [*CURRENT_TOOL_NAMES, *(WORLD_TOOL_NAMES if world_model else ())]
    payload = build_contract_snapshot(storage_root=storage_root, current_project=current_project)
    return {
        "status": "ok",
        "tool_count": len(tool_names),
        "tool_names": tool_names,
        "server_id": payload["server_id"],
        "package_name": payload["package_name"],
        "version": payload["version"],
        "runtime_command": payload["runtime_command"],
        "transport": payload["transport"],
        "install": payload["install"],
        "client_tiers": payload["client_tiers"],
        "storage_root": payload["storage_root"],
        "current_project": payload["current_project"],
        "namespace_contract": {
            "default_write_scope": payload["default_write_scope"],
            "default_query_mode": payload["default_query_mode"],
            "query_modes": payload["query_modes"],
            "index_modes": payload["index_modes"],
            "hydrate_modes": payload["hydrate_modes"],
        },
    }


def build_set_secret_payload(*, name: str, project_id: str) -> dict[str, Any]:
    return {"status": "ok", "name": name, "project_id": project_id}


def build_get_secret_payload(
    *, name: str, project_id: str, secret_value: str
) -> dict[str, Any]:
    # ``secret_value`` is a DEDICATED field — never interpolated into
    # descriptive ``summary``/``message`` text. Clients should render it
    # masked by default and pass it through programmatically only.
    return {
        "status": "ok",
        "name": name,
        "project_id": project_id,
        "secret_value": secret_value,
    }


def build_get_secret_missing_payload(
    *, name: str, project_id: str
) -> dict[str, Any]:
    return {"status": "missing", "name": name, "project_id": project_id}


def build_list_secrets_payload(
    *, names: list[str], project_id: str
) -> dict[str, Any]:
    return {"status": "ok", "project_id": project_id, "names": list(names)}


def build_delete_secret_payload(
    *, name: str, project_id: str, deleted: bool
) -> dict[str, Any]:
    return {
        "status": "ok",
        "name": name,
        "project_id": project_id,
        "deleted": deleted,
    }


def build_secret_error_payload(
    *, name: str, project_id: str, code: str, setup_hint: str
) -> dict[str, Any]:
    return {
        "status": "error",
        "code": code,
        "name": name,
        "project_id": project_id,
        "setup_hint": setup_hint,
    }


__all__ = [
    "CURRENT_TOOL_NAMES",
    "DEFAULT_QUERY_MODE",
    "DEFAULT_WRITE_SCOPE",
    "HYDRATE_MODES",
    "INDEX_MODES",
    "PACKAGE_NAME",
    "PHASE_1_TOOL_NAMES",
    "PHASE_2_TOOL_NAMES",
    "PHASE_3_TOOL_NAMES",
    "PHASE_4_TOOL_NAMES",
    "PHASE_5_TOOL_NAMES",
    "PHASE_6_TOOL_NAMES",
    "PHASE_7_TOOL_NAMES",
    "PHASE_9_TOOL_NAMES",
    "PHASE_10_TOOL_NAMES",
    "PHASE_11_TOOL_NAMES",
    "PRODUCT_NAME",
    "QUERY_MODES",
    "RECENT_CONTEXT_FORMATS",
    "RUNTIME_COMMAND",
    "SERVER_ID",
    "TRANSPORT",
    "WORLD_TOOL_NAMES",
    "build_contract_snapshot",
    "build_delete_secret_payload",
    "build_get_secret_missing_payload",
    "build_get_secret_payload",
    "build_health_payload",
    "build_hydrated_markdown_item_payload",
    "build_hydrated_note_item_payload",
    "build_hydration_payload",
    "build_indexing_payload",
    "build_install_contract",
    "build_list_secrets_payload",
    "build_note_item_payload",
    "build_note_write_payload",
    "build_recent_context_hook_payload",
    "build_recent_context_item_payload",
    "build_recent_context_payload",
    "build_scope_payload",
    "build_search_payload",
    "build_secret_error_payload",
    "build_self_test_payload",
    "build_semantic_item_payload",
    "build_server_info_payload",
    "build_set_secret_payload",
    "build_supported_client_tiers",
    "render_recent_context_text",
]
