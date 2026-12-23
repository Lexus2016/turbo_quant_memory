"""Semantic search tool and its usage accounting."""

from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ..contracts import DEFAULT_QUERY_MODE
from ..dispatch_common import (
    _resolve_dispatch_lock_timeout,
    build_runtime_context,
)
from ..index_sync import (
    _refresh_global_retrieval_if_needed,
    _refresh_project_for_read,
)
from ..locks import DEFAULT_SCOPE_LOCKS, GLOBAL_LOCK_KEY
from ..retrieval import semantic_search
from ..retrieval_index import RetrievalIndex
from ..store import (
    GLOBAL_SCOPE,
    MARKDOWN_SOURCE_KIND,
    NOTE_SOURCE_KIND,
    PROJECT_SCOPE,
    WORLD_SOURCE_KIND,
    MemoryStore,
)
from ..telemetry import record_semantic_search_usage


def _tool_semantic_search(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    source_filter = kwargs.get("source_filter")
    return semantic_search_impl(
        str(kwargs["query"]),
        scope=str(kwargs.get("scope", DEFAULT_QUERY_MODE)),
        limit=int(kwargs.get("limit", 5)),
        tier_filter=kwargs.get("tier_filter"),
        source_filter=None if source_filter is None else str(source_filter),
        include_world=bool(kwargs.get("_world")),
        cwd=cwd,
        environ=environ,
    )


def semantic_search_impl(
    query: str,
    *,
    scope: str = DEFAULT_QUERY_MODE,
    limit: int = 5,
    tier_filter: Sequence[str] | None = None,
    source_filter: str | None = None,
    include_world: bool = False,
    cwd: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    _, store = build_runtime_context(cwd=cwd, environ=environ)
    resolved_scope = scope.strip().lower()
    index_refresh: dict[str, Any] | None = None
    if resolved_scope in {PROJECT_SCOPE, "hybrid"}:
        index_refresh = _refresh_project_for_read(store, cwd=cwd, environ=environ)
        RetrievalIndex(store).heal_null_list_columns(PROJECT_SCOPE)
    if resolved_scope in {GLOBAL_SCOPE, "hybrid"}:
        # The only global write a search makes; see _GLOBAL_WRITE_TOOLS.
        with DEFAULT_SCOPE_LOCKS.hold(
            [GLOBAL_LOCK_KEY], timeout=_resolve_dispatch_lock_timeout(), tool="semantic_search"
        ):
            _refresh_global_retrieval_if_needed(store)
            RetrievalIndex(store).heal_null_list_columns(GLOBAL_SCOPE)
    payload = semantic_search(
        store, query, scope=scope, limit=limit, tier_filter=tier_filter,
        source_filter=source_filter, include_world=include_world, sync_empty_project=False,
    )
    if index_refresh is not None:
        payload["index_refresh"] = index_refresh
    milestone = record_semantic_search_usage(
        store,
        project_id=store.project.project_id,
        project_name=store.project.project_name,
        response_payload=payload,
        raw_source_bytes=_sum_raw_source_bytes(store, payload.get("items", [])),
        environ=environ,
    )
    if milestone is not None:
        payload["impact_milestone"] = milestone
    return payload


def _sum_raw_source_bytes(store: MemoryStore, items: list[dict[str, object]]) -> int:
    total = 0
    for item in items:
        source_kind = str(item.get("source_kind", ""))
        scope = str(item.get("scope", PROJECT_SCOPE))
        try:
            if source_kind == NOTE_SOURCE_KIND:
                note = store.read_note(str(item["item_id"]), scope)
                total += len(str(note["content"]).encode("utf-8"))
                continue
            if source_kind == WORLD_SOURCE_KIND:
                total += Path(str(item["source_path"])).stat().st_size
                continue
            if source_kind == MARKDOWN_SOURCE_KIND and item.get("block_id"):
                block = store.read_markdown_block(str(item["block_id"]))
                total += len(str(block["content_raw"]).encode("utf-8"))
        except (OSError, ValueError, KeyError) as exc:
            # Telemetry byte-count must never break the (already successful)
            # search/hydrate it measures — an unreadable source counts as 0.
            print(
                f"[tqmemory] telemetry byte-count skipped an unreadable source: "
                f"{type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
    return total
