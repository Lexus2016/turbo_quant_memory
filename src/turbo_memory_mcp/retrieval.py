"""Semantic retrieval orchestration for Phase 4."""

from __future__ import annotations

import re
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from .contracts import build_search_payload, build_semantic_item_payload
from .retrieval_index import CONFIDENCE_HIGH_SCORE, CONFIDENCE_MEDIUM_SCORE, RetrievalIndex
from .store import (
    DEFAULT_SEARCH_TIERS,
    GLOBAL_SCOPE,
    MARKDOWN_SOURCE_KIND,
    NOTE_PROVENANCE_HUMAN,
    NOTE_SOURCE_KIND,
    NOTE_TIERS,
    PROJECT_SCOPE,
    WORLD_SOURCE_KIND,
    MemoryStore,
)
from .world.mirror import card_fields, is_trusted_row

HYBRID_PROJECT_BIAS = 0.15
MARKDOWN_KIND_BONUS = 0.02
# Additive bonus for notes the user explicitly flagged (provenance=human-explicit).
# Small enough not to override relevance, large enough to win ties and lift a
# close-but-not-top human note. UNCALIBRATED, and measurably UNCALIBRATABLE on real
# data: in the largest live corpus 898 of 905 active notes are provenance=agent and
# 7 are human-explicit (0.8%). A bonus whose population is seven rows cannot be
# separated from noise by any Hit@k/MRR benchmark, so no sweep will ever justify a
# value here. Treat it as a deliberate tie-breaker for a rare hand-flagged note, not
# as a tuned parameter; if the population ever grows, sweep it with
# scripts/sweep_ranking_constant.py (see lesson e1b9b1df42094746 on the P1
# threshold miscalibration).
PROVENANCE_HUMAN_BONUS = 0.06
# Recency bonus: a fresh row wins a CLOSE race against an older row with
# slightly stronger lexicon (the live-reported failure where months-old notes
# outranked the current one). Decays linearly to 0 over RECENCY_WINDOW_DAYS and
# is capped well below a real relevance gap, so it never buries a clearly
# better old match.
#
# SWEPT (scripts/sweep_ranking_constant.py --constant recency, 300 identifier
# queries over the largest live corpus). MRR by value: 0.00 -> 0.399,
# 0.025 -> 0.401, 0.05 -> 0.402, 0.10 -> 0.396, 0.20 -> 0.372. So 0.05 sits at the
# peak of a unimodal curve. Be honest about the size of that peak: +0.003 MRR over
# switching the bonus OFF is about one case in 300, which is noise. What the sweep
# really buys is the DOWNSIDE, which is not noise and now has a number — raising
# the bonus costs an order of magnitude more than it could ever win (0.10 is
# -0.006, 0.20 is -0.031). So: keep 0.05, and do not "make recency matter more".
# The older notes-harness A/B (benchmarks/retrieval_quality_notes.json) reads 0.000
# on global and -0.002 on CATS; that harness derives each query from the gold
# note's own title and saturates at Hit@1 0.99, so it cannot see this curve at all.
RECENCY_BONUS_MAX = 0.05
RECENCY_WINDOW_DAYS = 30.0
MAX_SEMANTIC_LIMIT = 20
# self_test read probe: rows sampled per source kind and scope, and how much of an error to keep.
READ_PROBE_ROWS_PER_KIND = 10
_PROBE_QUERY = "probe"
_PROBE_ERROR_CHARS = 300
AMBIGUOUS_SCORE_DELTA = 0.03
_TOKEN_RE = re.compile(r"\w+", re.UNICODE)
_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_LIST_PREFIX_RE = re.compile(r"^\s*(?:[-*+]\s+|\d+\.\s+)")


def semantic_search(
    store: MemoryStore,
    query: str,
    *,
    scope: str,
    limit: int,
    tier_filter: Sequence[str] | None = None,
    source_filter: str | None = None,
    include_world: bool = False,
    sync_empty_project: bool = True,
) -> dict[str, Any]:
    """Search the mirror.

    ``include_world`` adds world-model elements to an unfiltered search. It is
    off for clients without the world model: another client of the project may
    have built one, and they must not start receiving its cards.

    ``sync_empty_project=False`` is for callers that already refreshed the
    project index within a budget: an empty project mirror then means a
    background job is still filling it, and a full sync here would undo the
    budget.
    """
    query_text = query.strip()
    if not query_text:
        raise ValueError("semantic_search requires a non-empty query.")

    resolved_scope = scope.strip().lower()
    if resolved_scope not in {PROJECT_SCOPE, GLOBAL_SCOPE, "hybrid"}:
        raise ValueError(f"Unsupported query scope: {scope}")

    # Optional source-type narrowing: "notes" (memory notes only), "markdown"
    # (indexed doc blocks only) or "world" (world-model elements only). In doc-heavy corpora the reference blocks
    # otherwise crowd decision/lesson notes out of the top ranks on
    # question-shaped queries — measured on this very repository.
    source_kinds: tuple[str, ...] | None = None
    if not include_world and store.list_world_elements():
        source_kinds = (NOTE_SOURCE_KIND, MARKDOWN_SOURCE_KIND)
    if source_filter is not None:
        resolved_source = source_filter.strip().lower()
        if resolved_source == "notes":
            source_kinds = (NOTE_SOURCE_KIND,)
        elif resolved_source == "markdown":
            source_kinds = (MARKDOWN_SOURCE_KIND,)
        elif resolved_source == "world":
            source_kinds = (WORLD_SOURCE_KIND,)
        elif resolved_source not in {"", "all"}:
            raise ValueError(
                f"Unsupported source_filter: {source_filter!r} (use 'notes', 'markdown', 'world' or 'all')"
            )

    # Default tier_filter excludes `episodic` so session handoffs do not
    # drown durable knowledge in regular searches. Callers can pass
    # ('episodic',) to query only handoffs, or list every tier to opt
    # everything in.
    if tier_filter is None:
        resolved_tiers: tuple[str, ...] = tuple(DEFAULT_SEARCH_TIERS)
    else:
        resolved_tiers = tuple(str(t) for t in tier_filter)
        unknown = [t for t in resolved_tiers if t not in NOTE_TIERS]
        if unknown:
            raise ValueError(f"Unknown tier(s) in tier_filter: {unknown}")
        if not resolved_tiers:
            raise ValueError("tier_filter must be None or a non-empty sequence.")

    normalized_limit = max(1, min(int(limit), MAX_SEMANTIC_LIMIT))
    index = RetrievalIndex(store)

    if resolved_scope == PROJECT_SCOPE:
        ranked = _query_scope(
            index, store, PROJECT_SCOPE, query_text, normalized_limit,
            tier_filter=resolved_tiers, source_kinds=source_kinds,
            sync_empty_project=sync_empty_project,
        )
    elif resolved_scope == GLOBAL_SCOPE:
        ranked = _query_scope(
            index, store, GLOBAL_SCOPE, query_text, normalized_limit,
            tier_filter=resolved_tiers, source_kinds=source_kinds,
        )
    else:
        ranked = _rank_candidates(
            [
                *_query_scope(
                    index, store, PROJECT_SCOPE, query_text,
                    max(5, normalized_limit * 2), hybrid=True,
                    tier_filter=resolved_tiers, source_kinds=source_kinds,
                    sync_empty_project=sync_empty_project,
                ),
                *_query_scope(
                    index, store, GLOBAL_SCOPE, query_text,
                    max(5, normalized_limit * 2), hybrid=True,
                    tier_filter=resolved_tiers, source_kinds=source_kinds,
                ),
            ]
        )

    selected = ranked[:normalized_limit]
    overall_state, warning = _resolve_overall_state(selected)
    decorated = [
        _decorate_candidate(
            candidate,
            store=store,
            query=query_text,
            overall_state=overall_state if idx < 2 and overall_state == "ambiguous" else None,
        )
        for idx, candidate in enumerate(selected)
    ]
    items = [build_semantic_item_payload(d) for d in decorated if d is not None]
    return build_search_payload(
        query=query_text,
        scope=resolved_scope,
        items=items,
        confidence_state=overall_state,
        warning=warning,
    )


def sync_project_retrieval(store: MemoryStore) -> int:
    return RetrievalIndex(store).sync_project()


def sync_global_retrieval(store: MemoryStore) -> int:
    return RetrievalIndex(store).sync_global()


def _query_scope(
    index: RetrievalIndex,
    store: MemoryStore,
    scope: str,
    query: str,
    limit: int,
    *,
    hybrid: bool = False,
    tier_filter: Sequence[str] | None = None,
    source_kinds: Sequence[str] | None = None,
    sync_empty_project: bool = True,
) -> list[dict[str, Any]]:
    _ensure_scope_synced(index, store, scope, sync_empty_project=sync_empty_project)
    rows = index.search(
        query, scope, limit=max(limit, 5), tier_filter=tier_filter, source_kinds=source_kinds
    )
    if not rows:
        rows = _lexical_fallback_rows(index, scope, query, limit=max(limit, 5), tier_filter=tier_filter)
    if source_kinds:
        # Defensive post-filter: the index-level where-clause is skipped on legacy
        # tables without a source_kind column, and the lexical fallback never
        # applies it — the API contract must hold on every path.
        rows = [row for row in rows if row.get("source_kind") in set(source_kinds)]
    now_epoch = datetime.now(UTC).timestamp()
    candidates = [
        _row_to_candidate(row, store=store, scope=scope, query=query, hybrid=hybrid, now_epoch=now_epoch)
        for row in rows
    ]
    return _rank_candidates(candidates)


def _row_to_candidate(
    row: Mapping[str, Any],
    *,
    store: MemoryStore,
    scope: str,
    query: str,
    hybrid: bool,
    now_epoch: float,
) -> dict[str, Any]:
    """Score one index row. Shared by search and by the self_test read probe."""
    base_score = _distance_to_score(float(row.get("_distance", 1.0)))
    lexical_bonus = _lexical_bonus(row, query)
    project_bias = HYBRID_PROJECT_BIAS if hybrid and scope == PROJECT_SCOPE else 0.0
    kind_bonus = MARKDOWN_KIND_BONUS if row.get("source_kind") == MARKDOWN_SOURCE_KIND else 0.0
    # Read the canonical note JSON (the LanceDB mirror has no provenance
    # column) to learn if the user explicitly flagged this note. Cheap on
    # our scale (hundreds of small JSONs); advisory, never breaks search.
    is_human_flagged = False
    if row.get("source_kind") == NOTE_SOURCE_KIND:
        try:
            cand_note = store.read_note(str(row["note_id"]), scope)
            is_human_flagged = cand_note.get("provenance") == NOTE_PROVENANCE_HUMAN
        except Exception:
            is_human_flagged = False
    provenance_bonus = PROVENANCE_HUMAN_BONUS if is_human_flagged else 0.0
    updated_epoch = _updated_epoch(str(row["updated_at"]))
    recency_bonus = _recency_bonus(updated_epoch, now_epoch=now_epoch)
    is_trusted_element = row.get("source_kind") == WORLD_SOURCE_KIND and is_trusted_row(row)
    if row.get("source_kind") == WORLD_SOURCE_KIND:
        # Between equally relevant elements trust decides, not age: a confirmed
        # rule does not fade, and a fresh hypothesis gains nothing by being new.
        recency_bonus = RECENCY_BONUS_MAX if is_trusted_element else 0.0
    score = min(base_score + lexical_bonus, 1.0)
    effective_score = min(score + project_bias + kind_bonus + provenance_bonus + recency_bonus, 1.0)
    return {
        **row,
        "score": round(score, 3),
        "confidence": round(score, 3),
        "effective_score": effective_score,
        "scope_priority": 0 if scope == PROJECT_SCOPE else 1,
        "source_priority": 0 if row.get("source_kind") == MARKDOWN_SOURCE_KIND else 1,
        "provenance_priority": 0 if is_human_flagged or is_trusted_element else 1,
        "updated_epoch": updated_epoch,
        "item_identity": str(row["item_id"]),
    }


def _ensure_scope_synced(
    index: RetrievalIndex, store: MemoryStore, scope: str, *, sync_empty_project: bool = True
) -> None:
    if scope == PROJECT_SCOPE:
        if sync_empty_project and index.count_rows(PROJECT_SCOPE) == 0 and (
            store.has_markdown_blocks(project_id=store.project.project_id)
            or store.list_notes(PROJECT_SCOPE)
            or store.list_world_elements()
        ):
            index.sync_project()
        return

    if index.count_rows(GLOBAL_SCOPE) == 0 and store.list_notes(GLOBAL_SCOPE):
        index.sync_global()


def _rank_candidates(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    candidates.sort(
        key=lambda item: (
            -round(float(item["effective_score"]), 3),
            item.get("provenance_priority", 1),
            item["scope_priority"],
            item["source_priority"],
            -item["updated_epoch"],
            item["item_identity"],
        )
    )
    return candidates


def _decorate_candidate(
    candidate: Mapping[str, Any],
    *,
    store: MemoryStore,
    query: str,
    overall_state: str | None,
) -> dict[str, Any] | None:
    confidence_state = overall_state or _confidence_state(float(candidate["confidence"]))

    payload: dict[str, Any] = {
        "scope": candidate["scope"],
        "project_id": candidate["project_id"],
        "project_name": candidate["project_name"],
        "source_kind": candidate["source_kind"],
        "item_id": candidate["item_id"],
        "source_path": candidate["source_path"],
        "title": candidate["title"],
        "heading_path": list(candidate.get("heading_path", [])),
        "updated_at": candidate["updated_at"],
        "score": candidate["score"],
        "confidence": candidate["confidence"],
        "confidence_state": confidence_state,
        "compressed_summary": _build_compressed_summary(str(candidate["title"]), str(candidate["content_summary_seed"])),
        "key_points": _extract_key_points(str(candidate["content_summary_seed"]), query),
        "can_hydrate": True,
    }
    if candidate.get("block_id"):
        payload["block_id"] = candidate["block_id"]
    if candidate.get("tier"):
        payload["tier"] = str(candidate["tier"])

    if candidate["source_kind"] == NOTE_SOURCE_KIND:
        try:
            note = store.read_note(str(candidate["note_id"]), str(candidate["scope"]))
        except (OSError, ValueError, KeyError) as exc:
            # A LanceDB row can outlive its note JSON (deleted / corrupt). Skip
            # this candidate rather than fail the whole search (audit X2).
            print(
                f"[tqmemory] search skipping candidate with unreadable note "
                f"{candidate.get('note_id')}: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            return None
        payload["note_kind"] = note["note_kind"]
        payload["note_status"] = note["note_status"]
        payload["provenance"] = note.get("provenance") or "agent"
        if note.get("promoted_from"):
            payload["promoted_from"] = dict(note["promoted_from"])
        # The note JSON is authoritative for tier — overwrite any value the
        # mirror in LanceDB has so a hand-edited tier on disk wins.
        if note.get("tier"):
            payload["tier"] = str(note["tier"])

    if candidate["source_kind"] == WORLD_SOURCE_KIND:
        try:
            payload.update(card_fields(store.resolve_project_item(str(candidate["item_id"]))))
        except (OSError, ValueError, KeyError):
            return None  # retired or unreadable since it was indexed
        payload["key_points"] = str(candidate["content_summary_seed"]).splitlines()

    # Construct URI for relations lookup and fetch related entities
    uri: str
    if candidate["source_kind"] == NOTE_SOURCE_KIND:
        uri = f"note://{candidate.get('note_id', candidate['item_id'])}"
    elif candidate["source_kind"] == WORLD_SOURCE_KIND:
        uri = f"world://{candidate['item_id']}"
    else:
        uri = f"file://{candidate['source_path']}"

    relations = store.get_relations_for_entity(
        uri=uri,
        scope="hybrid",
        project_id=candidate.get("project_id"),
    )
    payload["relations"] = relations

    return payload


def _resolve_overall_state(candidates: Sequence[Mapping[str, Any]]) -> tuple[str, str | None]:
    if not candidates:
        return "low", "No relevant memory results found."

    if len(candidates) > 1:
        first = float(candidates[0]["effective_score"])
        second = float(candidates[1]["effective_score"])
        if abs(first - second) <= AMBIGUOUS_SCORE_DELTA or round(first, 2) == round(second, 2):
            return "ambiguous", "Top results are close; hydrate before acting."

    state = _confidence_state(float(candidates[0]["confidence"]))
    if state == "low":
        # Single response-level notice (consensus 2026-08-23): per-item
        # low-confidence warnings fired on every hit of broad multi-topic
        # queries and trained agents to ignore them. The query is vague, not
        # each result defective.
        return state, "Results may be broad; refine the query or hydrate if needed."
    return state, None


def _confidence_state(score: float) -> str:
    if score >= CONFIDENCE_HIGH_SCORE:
        return "high"
    if score >= CONFIDENCE_MEDIUM_SCORE:
        return "medium"
    return "low"


def _distance_to_score(distance: float) -> float:
    return max(0.0, 1.0 - min(distance, 1.0))


def _lexical_fallback_rows(
    index: RetrievalIndex,
    scope: str,
    query: str,
    *,
    limit: int,
    tier_filter: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    allowed = set(tier_filter) if tier_filter else None
    ranked: list[tuple[float, float, dict[str, Any]]] = []
    for row in index.list_rows(scope):
        if allowed is not None:
            row_tier = str(row.get("tier") or "")
            if row_tier and row_tier not in allowed:
                continue
        lexical_score = _lexical_bonus(row, query)
        if lexical_score <= 0.0:
            continue
        ranked.append((lexical_score, _updated_epoch(str(row["updated_at"])), {**row, "_distance": 1.0}))

    ranked.sort(key=lambda item: (-item[0], -item[1], str(item[2]["item_id"])))
    return [row for _, _, row in ranked[:limit]]


def _lexical_bonus(candidate: Mapping[str, Any], query: str) -> float:
    query_terms = tuple(dict.fromkeys(_tokenize(query)))
    if not query_terms:
        return 0.0

    title = str(candidate.get("title", ""))
    tags = " ".join(str(tag) for tag in candidate.get("tags", []))
    content_search = str(candidate.get("content_search", ""))
    full_text = f"{title} {tags} {content_search}".casefold()
    title_tokens = set(_tokenize(title.casefold()))
    tag_tokens = set(_tokenize(tags.casefold()))
    full_tokens = set(_tokenize(full_text))

    overlap = sum(1 for term in query_terms if term in full_tokens)
    title_overlap = sum(1 for term in query_terms if term in title_tokens)
    tag_overlap = sum(1 for term in query_terms if term in tag_tokens)
    phrase_bonus = 0.08 if query.casefold() in full_text else 0.0
    denominator = max(len(query_terms), 1)
    return min(
        (overlap / denominator) * 0.16
        + (title_overlap / denominator) * 0.08
        + (tag_overlap / denominator) * 0.04
        + phrase_bonus,
        0.24,
    )


def _build_compressed_summary(title: str, raw_text: str, limit: int = 220) -> str:
    text = _normalize_text(raw_text)
    if not text:
        return title

    summary = text if text.lower().startswith(title.lower()) else f"{title}: {text}" if title else text
    if len(summary) <= limit:
        return summary
    return summary[: limit - 1].rstrip() + "…"


def _extract_key_points(raw_text: str, query: str, *, max_points: int = 3) -> list[str]:
    candidates: list[str] = []
    for line in raw_text.splitlines():
        cleaned = _clean_candidate_line(line)
        if cleaned:
            candidates.extend(_split_candidate_segments(cleaned))

    if not candidates:
        normalized = _normalize_text(raw_text)
        candidates = _split_candidate_segments(normalized)

    query_terms = set(_tokenize(query))
    scored: list[tuple[int, int, int, str]] = []
    seen: set[str] = set()
    for idx, candidate in enumerate(candidates):
        lowered = candidate.lower()
        if lowered in seen:
            continue
        seen.add(lowered)
        overlap = sum(1 for term in query_terms if term in lowered)
        scored.append((-overlap, idx, len(candidate), candidate))

    scored.sort()
    return [item[3] for item in scored[:max_points]]


def _clean_candidate_line(line: str) -> str | None:
    stripped = line.strip()
    if not stripped or stripped.startswith("```"):
        return None
    stripped = stripped.lstrip("#").strip()
    stripped = _LIST_PREFIX_RE.sub("", stripped)
    stripped = _normalize_text(stripped)
    if len(stripped) < 6:
        return None
    return stripped


def _split_candidate_segments(text: str) -> list[str]:
    segments = [segment.strip() for segment in re.split(r"(?<=[.!?])\s+", text) if segment.strip()]
    return segments or [text.strip()]


def _normalize_text(value: str) -> str:
    cleaned = _LINK_RE.sub(r"\1", value)
    cleaned = cleaned.replace("`", "")
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.strip()


def _recency_bonus(updated_epoch: float, *, now_epoch: float) -> float:
    """Linear recency lift: RECENCY_BONUS_MAX for a just-updated row, decaying
    to 0 at RECENCY_WINDOW_DAYS. Malformed timestamps (epoch 0) get nothing."""
    if updated_epoch <= 0.0:
        return 0.0
    age_days = max(0.0, (now_epoch - updated_epoch)) / 86400.0
    if age_days >= RECENCY_WINDOW_DAYS:
        return 0.0
    return RECENCY_BONUS_MAX * (1.0 - age_days / RECENCY_WINDOW_DAYS)


def _updated_epoch(value: str) -> float:
    try:
        return datetime.fromisoformat(value).timestamp()
    except (ValueError, TypeError):
        # A malformed updated_at must not break retrieval ordering; sort an
        # unparseable timestamp as the oldest possible row (audit H3).
        return 0.0


def _tokenize(value: str) -> list[str]:
    return [match.group(0).casefold() for match in _TOKEN_RE.finditer(value)]


def probe_read_path(store: MemoryStore, *, per_kind: int = READ_PROBE_ROWS_PER_KIND) -> dict[str, Any]:
    """Run a sample of the real index rows through the code a search runs on them.

    For self_test. It is read-only and needs no embedder: it never syncs, heals
    or builds an index, so it cannot change what it checks. A missing or empty
    table is ok, there is nothing to read.
    """
    index = RetrievalIndex(store)
    return {scope: _probe_scope(index, store, scope, per_kind) for scope in (PROJECT_SCOPE, GLOBAL_SCOPE)}


def _probe_scope(index: RetrievalIndex, store: MemoryStore, scope: str, per_kind: int) -> dict[str, Any]:
    try:
        rows = index.sample_rows(scope, per_kind=per_kind)
    except Exception as exc:
        return {"state": "failed", "rows_checked": 0, "error": format_probe_error(exc)}
    now_epoch = datetime.now(UTC).timestamp()
    checked = skipped = 0
    for row in rows:
        try:
            candidate = _row_to_candidate(
                row, store=store, scope=scope, query=_PROBE_QUERY, hybrid=False, now_epoch=now_epoch
            )
            decorated = _decorate_candidate(candidate, store=store, query=_PROBE_QUERY, overall_state=None)
            if decorated is None:
                skipped += 1  # an unreadable note: a search skips it too, so the index is not broken
                continue
            build_semantic_item_payload(decorated)
        except Exception as exc:
            return {
                "state": "failed",
                "rows_checked": checked,
                "item_id": str(row.get("item_id")),
                "error": format_probe_error(exc),
            }
        checked += 1
    result: dict[str, Any] = {"state": "ok", "rows_checked": checked}
    if skipped:
        result["rows_skipped"] = skipped
    return result


def format_probe_error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:_PROBE_ERROR_CHARS]


__all__ = [
    "HYBRID_PROJECT_BIAS",
    "MARKDOWN_KIND_BONUS",
    "MAX_SEMANTIC_LIMIT",
    "READ_PROBE_ROWS_PER_KIND",
    "format_probe_error",
    "probe_read_path",
    "semantic_search",
    "sync_global_retrieval",
    "sync_project_retrieval",
]
