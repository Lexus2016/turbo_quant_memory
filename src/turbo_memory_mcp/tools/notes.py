"""Note tools: write, promote, deprecate, hydrate and the recent-context bootstrap."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ..contracts import (
    DEFAULT_QUERY_MODE,
    RECENT_CONTEXT_FORMATS,
    build_note_write_payload,
    build_recent_context_hook_payload,
    build_recent_context_item_payload,
    build_recent_context_payload,
    render_recent_context_text,
)
from ..dispatch_common import (
    _is_entity_uri,
    _normalize_scope,
    _sync_with_warning,
    build_content_preview,
    build_runtime_context,
)
from ..hydration import hydrate
from ..index_sync import (
    _refresh_project_for_read,
    _remove_retrieval_note,
    _sync_global_note_change,
    _sync_project_note_change,
)
from ..retrieval import MAX_SEMANTIC_LIMIT
from ..retrieval_index import RetrievalIndex
from ..store import (
    GLOBAL_SCOPE,
    NOTE_KINDS,
    NOTE_SOURCE_KIND,
    NOTE_TIERS,
    PROJECT_SCOPE,
    MemoryStore,
)
from ..telemetry import record_hydration_usage


def _tool_remember_note(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return remember_note_impl(
        str(kwargs["title"]),
        str(kwargs["content"]),
        kind=str(kwargs["kind"]),
        tags=kwargs.get("tags"),
        source_refs=kwargs.get("source_refs"),
        scope=str(kwargs.get("scope", "project")),
        provenance=str(kwargs.get("provenance", "agent")),
        tier=kwargs.get("tier"),
        cwd=cwd,
        environ=environ,
    )


def _tool_promote_note(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return promote_note_impl(str(kwargs["note_id"]), cwd=cwd, environ=environ)


def _tool_deprecate_note(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return deprecate_note_impl(
        str(kwargs["note_id"]),
        scope=str(kwargs.get("scope", "project")),
        replacement_note_id=kwargs.get("replacement_note_id"),
        replacement_scope=kwargs.get("replacement_scope"),
        reason=kwargs.get("reason"),
        cwd=cwd,
        environ=environ,
    )


def _tool_hydrate(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return hydrate_impl(
        str(kwargs["item_id"]),
        scope=str(kwargs["scope"]),
        mode=str(kwargs.get("mode", "default")),
        cwd=cwd,
        environ=environ,
    )


def _tool_recent_context(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return recent_context_impl(
        scope=str(kwargs.get("scope", DEFAULT_QUERY_MODE)),
        limit=int(kwargs.get("limit", 10)),
        tier_filter=kwargs.get("tier_filter"),
        format=str(kwargs.get("format", "json")),
        cwd=cwd,
        environ=environ,
    )


# Write-time similarity surfacing thresholds. A near-duplicate (>= DUP) of the
# SAME kind is offered as a supersede candidate; merely related notes (>= RELATED)
# are surfaced for the agent to check for contradiction/overlap. The server never
# auto-deprecates — it only surfaces candidates; the calling agent (an LLM) judges.
_DUPLICATE_SCORE_THRESHOLD = 0.88
_RELATED_SCORE_THRESHOLD = 0.78
_SIMILARITY_HINT_LIMIT = 4


def _build_similarity_hints(store: MemoryStore, note: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Best-effort write-time hints: pre-existing project notes highly similar to
    the one just written. Lets the agent decide whether the new note SUPERSEDES an
    old one (near-duplicate) or CONTRADICTS it (related). Any failure degrades to an
    empty list and never blocks the write."""
    try:
        index = RetrievalIndex(store)
        text = f"{note.get('title', '')}\n{note.get('content', '')}"
        neighbours = index.find_similar(
            text,
            PROJECT_SCOPE,
            limit=_SIMILARITY_HINT_LIMIT,
            exclude_item_id=str(note.get("note_id", "")),
        )
    except Exception:
        return []

    new_kind = str(note.get("note_kind", ""))
    hints: list[dict[str, Any]] = []
    for neighbour in neighbours:
        # The project index also holds markdown doc blocks; only surface notes,
        # otherwise a hint could point deprecate_note at a non-note item_id.
        if neighbour.get("source_kind") != NOTE_SOURCE_KIND:
            continue
        score = float(neighbour.get("score", 0.0))
        if score < _RELATED_SCORE_THRESHOLD:
            continue
        same_kind = bool(new_kind) and neighbour.get("note_kind") == new_kind
        if score >= _DUPLICATE_SCORE_THRESHOLD and same_kind:
            suggestion = "supersede_candidate"
            hint = (
                "Near-duplicate of an existing note. If this note replaces it, link a "
                "'supersedes' relation and deprecate_note(old, replacement_note_id=new)."
            )
        else:
            suggestion = "review_for_conflict"
            hint = (
                "Closely related existing note. Check for contradiction or overlap "
                "and reconcile if they disagree."
            )
        hints.append(
            {
                "item_id": neighbour.get("item_id"),
                "title": neighbour.get("title"),
                "note_kind": neighbour.get("note_kind"),
                "score": score,
                "suggestion": suggestion,
                "hint": hint,
            }
        )
    return hints


def remember_note_impl(
    title: str,
    content: str,
    *,
    kind: str,
    tags: list[str] | None = None,
    source_refs: list[str] | None = None,
    scope: str = "project",
    provenance: str = "agent",
    tier: str | None = None,
    cwd: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    resolved_scope = _normalize_scope(scope)
    if resolved_scope == GLOBAL_SCOPE:
        raise ValueError("Direct global writes are disabled; write to project scope and use promote_note.")
    if resolved_scope != PROJECT_SCOPE:
        raise ValueError(f"remember_note only supports scope='{PROJECT_SCOPE}' in this server.")
    if not title.strip():
        raise ValueError("remember_note requires a non-empty title.")
    if not content.strip():
        raise ValueError("remember_note requires non-empty content.")
    resolved_kind = kind.strip().lower()
    if resolved_kind not in NOTE_KINDS:
        supported = ", ".join(NOTE_KINDS)
        raise ValueError(f"remember_note requires kind in: {supported}.")
    resolved_tier: str | None = None
    if tier is not None:
        resolved_tier = tier.strip().lower()
        if resolved_tier not in NOTE_TIERS:
            supported = ", ".join(NOTE_TIERS)
            raise ValueError(f"remember_note tier must be one of: {supported}.")

    _, store = build_runtime_context(cwd=cwd, environ=environ)
    note = store.write_project_note(
        title, content, note_kind=resolved_kind, tags=tags,
        source_refs=source_refs, provenance=provenance, tier=resolved_tier,
    )
    warning = _sync_with_warning(lambda: _sync_project_note_change(store, str(note["note_id"])))
    payload = build_note_write_payload(
        note,
        source_path=str(store.note_source_path(note)),
        action="stored",
        content_preview=build_content_preview(note["content"]),
        warning=warning,
    )
    similar_notes = _build_similarity_hints(store, note)
    if similar_notes:
        payload["similar_notes"] = similar_notes

    note_uri = f"note://{note['note_id']}"
    # Auto-link any source_refs that are already entity URIs, so the knowledge
    # graph fills in from the intent the caller already expressed. Best-effort:
    # a linking failure never fails the note write (the note is already stored).
    linked_refs: list[dict[str, str]] = []
    seen_targets: set[str] = set()
    refs = [source_refs] if isinstance(source_refs, str) else (source_refs or [])
    for ref in refs:
        candidate = str(ref).strip()
        if not candidate or candidate == note_uri or candidate in seen_targets:
            continue  # skip blanks, self-loops, and duplicate refs
        if not _is_entity_uri(candidate):
            continue
        seen_targets.add(candidate)
        try:
            linked_refs.append(
                store.add_relation(
                    source=note_uri,
                    target=candidate,
                    relation_type="references",
                    scope=resolved_scope,
                )
            )
        except Exception:
            pass
    if linked_refs:
        payload["linked_refs"] = linked_refs

    hints: list[str] = []
    if not tags:
        hints.append(
            "No tags — add 2-3 lowercase tags (tags=[...]) so this note is filterable, "
            "not only reachable by semantic_search."
        )
    if not linked_refs:
        hints.append(
            f'Connect this note in the knowledge graph: link_entities(source_uri="{note_uri}", '
            'target_uri="file://…|note://…|issue://…", '
            'relation_type="implements|fixes|references|supersedes"). '
            "Or pass source_refs as URIs to auto-link."
        )
    if hints:
        payload["hints"] = hints
    return payload


def promote_note_impl(
    note_id: str,
    *,
    cwd: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    resolved_note_id = note_id.strip()
    if not resolved_note_id:
        raise ValueError("promote_note requires a non-empty note_id.")

    _, store = build_runtime_context(cwd=cwd, environ=environ)
    note = store.promote_note(resolved_note_id)
    warning = _sync_with_warning(lambda: _sync_global_note_change(store, str(note["note_id"])))
    return build_note_write_payload(
        note,
        source_path=str(store.note_source_path(note)),
        action="promoted",
        content_preview=build_content_preview(note["content"]),
        warning=warning,
    )


def deprecate_note_impl(
    note_id: str,
    *,
    scope: str = PROJECT_SCOPE,
    replacement_note_id: str | None = None,
    replacement_scope: str | None = None,
    reason: str | None = None,
    cwd: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    resolved_note_id = note_id.strip()
    if not resolved_note_id:
        raise ValueError("deprecate_note requires a non-empty note_id.")

    resolved_scope = _normalize_scope(scope)
    if resolved_scope not in {PROJECT_SCOPE, GLOBAL_SCOPE}:
        raise ValueError(f"deprecate_note only supports scope='{PROJECT_SCOPE}' or scope='{GLOBAL_SCOPE}'.")

    resolved_replacement_scope = None
    if replacement_scope is not None:
        resolved_replacement_scope = _normalize_scope(replacement_scope)
        if resolved_replacement_scope not in {PROJECT_SCOPE, GLOBAL_SCOPE}:
            raise ValueError("replacement_scope must be 'project' or 'global'.")

    _, store = build_runtime_context(cwd=cwd, environ=environ)
    note = store.deprecate_note(
        resolved_note_id,
        scope=resolved_scope,
        replacement_note_id=replacement_note_id,
        replacement_scope=resolved_replacement_scope,
        reason=reason,
    )
    warning = _sync_with_warning(lambda: _remove_retrieval_note(store, resolved_scope, resolved_note_id))

    action = "superseded" if note["note_status"] == "superseded" else "archived"
    return build_note_write_payload(
        note,
        source_path=str(store.note_source_path(note)),
        action=action,
        content_preview=build_content_preview(note["content"]),
        warning=warning,
    )


def hydrate_impl(
    item_id: str,
    *,
    scope: str,
    mode: str = "default",
    cwd: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    _, store = build_runtime_context(cwd=cwd, environ=environ)
    index_refresh: dict[str, Any] | None = None
    if scope.strip().lower() == PROJECT_SCOPE:
        index_refresh = _refresh_project_for_read(store, cwd=cwd, environ=environ)
    payload = hydrate(store, item_id, scope=scope, mode=mode)
    if index_refresh is not None:
        payload["index_refresh"] = index_refresh
    record_hydration_usage(
        store,
        project_id=store.project.project_id,
        project_name=store.project.project_name,
        response_payload=payload,
    )
    return payload


def recent_context_impl(
    *,
    scope: str = DEFAULT_QUERY_MODE,
    limit: int = 10,
    tier_filter: Sequence[str] | None = None,
    format: str = "json",
    cwd: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any] | str:
    """Query-free session bootstrap: most-recently-updated notes, newest first.

    Reads canonical note JSON directly (no embedding, no vector search), so it
    is deterministic and cheap. Includes every tier by default — crucially the
    `episodic` tier, so session `handoff` notes surface here even though a plain
    semantic_search hides them. This closes the cold-start gap: a fresh session
    can recover "where did I leave off" without guessing a query.

    format="text" returns the same window as compact plain text (see
    render_recent_context_text); format="hook" wraps that text as SessionStart
    hook output for a Claude Code mcp_tool hook.
    """
    _, store = build_runtime_context(cwd=cwd, environ=environ)
    resolved_scope = scope.strip().lower()
    if resolved_scope not in {PROJECT_SCOPE, GLOBAL_SCOPE, "hybrid"}:
        raise ValueError(f"Unsupported scope: {scope}")
    resolved_format = format.strip().lower()
    if resolved_format not in RECENT_CONTEXT_FORMATS:
        raise ValueError(f"Unsupported format: {format}")

    allowed_tiers: set[str] | None = None
    resolved_tier_filter: list[str] | None = None
    if tier_filter is not None:
        normalized = [str(t).strip().lower() for t in tier_filter]
        if not normalized:
            raise ValueError("tier_filter must be None or a non-empty sequence.")
        unknown = [t for t in normalized if t not in NOTE_TIERS]
        if unknown:
            raise ValueError(f"Unknown tier(s) in tier_filter: {unknown}")
        allowed_tiers = set(normalized)
        resolved_tier_filter = normalized

    normalized_limit = max(1, min(int(limit), MAX_SEMANTIC_LIMIT))

    def _collect_notes(read_scope: str) -> list[dict[str, Any]]:
        notes: list[dict[str, Any]] = []
        for note in store.list_notes(read_scope):
            note_tier = str(note.get("tier") or "")
            if allowed_tiers is not None and note_tier and note_tier not in allowed_tiers:
                continue
            notes.append(note)
        # Newest first; note_id as a stable tiebreaker for equal timestamps.
        notes.sort(
            key=lambda n: (str(n.get("updated_at", "")), str(n.get("note_id", ""))),
            reverse=True,
        )
        return notes

    ordered: list[tuple[str, dict[str, Any]]]
    if resolved_scope == "hybrid":
        # Session-bootstrap contract (consensus 2026-08-23): hybrid answers
        # "where did I leave off HERE", so project notes fill the window first
        # (newest first); global notes only backfill leftover slots. The merge
        # is deliberately NOT re-sorted by recency — pure cross-scope recency
        # let fresher other-project promotions evict this project's own
        # handoff from every slot (measured live failure).
        project_notes = _collect_notes(PROJECT_SCOPE)
        selected = [
            (PROJECT_SCOPE, note) for note in project_notes[:normalized_limit]
        ]
        taken_ids = {str(note.get("note_id", "")) for _, note in selected}
        for note in _collect_notes(GLOBAL_SCOPE):
            if len(selected) >= normalized_limit:
                break
            promoted_from = note.get("promoted_from") or {}
            # A promoted copy shares the original's note_id. Suppress it only
            # when this project's original already occupies a slot; promotions
            # of OTHER projects and born-global notes pass through.
            if str(promoted_from.get("note_id", "")) in taken_ids:
                continue
            taken_ids.add(str(note.get("note_id", "")))
            selected.append((GLOBAL_SCOPE, note))
        ordered = selected
    else:
        ordered = [(resolved_scope, note) for note in _collect_notes(resolved_scope)]

    items: list[dict[str, object]] = []
    for read_scope, note in ordered[:normalized_limit]:
        relations = store.get_relations_for_entity(
            uri=f"note://{note['note_id']}",
            scope="hybrid",
            project_id=note.get("project_id"),
        )
        items.append(
            build_recent_context_item_payload(
                note,
                scope=read_scope,
                source_path=str(store.note_source_path(note)),
                compressed_summary=build_content_preview(str(note.get("content", "")), limit=220),
                relations=relations,
            )
        )

    payload = build_recent_context_payload(
        scope=resolved_scope, items=items, tier_filter=resolved_tier_filter
    )
    if resolved_format == "text":
        return render_recent_context_text(payload)
    if resolved_format == "hook":
        return build_recent_context_hook_payload(render_recent_context_text(payload))
    return payload
