"""Scope, project-catalog and runtime-status tools."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

from ..contracts import (
    build_scope_payload,
    build_self_test_payload,
    build_server_info_payload,
)
from ..dispatch_common import (
    build_current_project_payload,
    build_runtime_context,
)
from ..identity import (
    ENV_ACTIVE_PROJECT_ID,
    ENV_PROJECT_ID,
)
from ..ingestion import assess_project_index_freshness
from ..project_catalog import (
    bind_project as bind_project_folder,
)
from ..project_catalog import (
    list_projects as list_catalog_projects,
)
from ..project_catalog import resolve_folder
from ..project_catalog import (
    set_project_labels as update_project_labels,
)
from ..project_catalog import (
    unbind_project as unbind_project_folder,
)
from ..retrieval import format_probe_error, probe_read_path
from ..retrieval_index import RetrievalIndex
from ..store import (
    GLOBAL_SCOPE,
    MARKDOWN_FORMAT_VERSION,
    PROJECT_SCOPE,
    RETRIEVAL_FORMAT_VERSION,
    MemoryStore,
    detect_orphaned_buckets,
    resolve_storage_root,
)
from ..telemetry import build_usage_snapshot


def _tool_server_info(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return server_info_impl(cwd=cwd, environ=environ)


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
    return self_test_impl(world_model=bool(kwargs.get("_world")), cwd=cwd, environ=environ)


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
        from ..migrations import detect_status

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
    world_model: bool = False,
    cwd: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    project, store = build_runtime_context(cwd=cwd, environ=environ)
    payload = build_self_test_payload(
        storage_root=str(store.storage_root),
        current_project=build_current_project_payload(project),
        world_model=world_model,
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
    # World elements share the project index; without a world model this is zero.
    world_count = len(store.list_world_elements())
    project_note_count = int(project_stats["note_count"])
    project_row_count = int(project_stats["retrieval_row_count"])
    global_note_count = int(global_stats["note_count"])
    global_row_count = int(global_stats["retrieval_row_count"])
    project_markdown_format_stale = bool(root_count) and (
        project_markdown_manifest is None
        or int(project_markdown_manifest.get("format_version", 0)) != MARKDOWN_FORMAT_VERSION
    )
    project_retrieval_format_stale = (block_count + project_note_count + world_count) > 0 and (
        project_retrieval_manifest is None
        or int(project_retrieval_manifest.get("format_version", 0)) != RETRIEVAL_FORMAT_VERSION
    )
    global_retrieval_format_stale = global_note_count > 0 and (
        global_retrieval_manifest is None
        or int(global_retrieval_manifest.get("format_version", 0)) != RETRIEVAL_FORMAT_VERSION
    )

    if root_count == 0 and file_count == 0 and block_count == 0 and project_note_count + world_count == 0:
        project_freshness = "empty"
    elif root_count > 0 and file_count == 0 and block_count == 0:
        project_freshness = "not_indexed"
    elif freshness_report["is_stale"] or project_markdown_format_stale or project_retrieval_format_stale:
        project_freshness = "stale"
    elif project_row_count == block_count + project_note_count + world_count:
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
