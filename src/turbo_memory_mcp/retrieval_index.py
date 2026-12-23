"""Embedded retrieval-index primitives for Phase 4.

Heavy runtime dependencies (fastembed -> ONNX Runtime, lancedb, pyarrow)
are imported lazily inside the functions that actually need them. This keeps
daemon-proxy processes lightweight: if a proxy never builds or queries a
vector table, it never pays the import cost of these libraries.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import sys
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from .store import (
    ACTIVE_NOTE_STATUS,
    GLOBAL_SCOPE,
    MARKDOWN_SOURCE_KIND,
    NOTE_SOURCE_KIND,
    PROJECT_SCOPE,
    WORLD_SOURCE_KIND,
    MemoryStore,
)
from .world.mirror import mirror_world_element

if TYPE_CHECKING:  # pragma: no cover - type-only imports
    import pyarrow as pa
    from sentence_transformers import SentenceTransformer

DEFAULT_EMBEDDING_MODEL_NAME = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
# Multilingual default (EN/UK/RU/PL/ES/ZH). Override per-install via the
# TQMEMORY_EMBEDDING_MODEL env var without touching code — e.g. a deployer who
# wants maximum multilingual quality can point this at a stronger model such as
# BAAI/bge-m3. The retrieval table's vector dimension is DERIVED from whatever
# model is configured (see _resolve_vector_dimensions), so a higher-dimensional
# model just works after a reindex — there is no hardcoded dimension to bump.
# A full sync re-embeds when the model, backend, or backend version changes.
# Повне узгодження перебудовує вектори після зміни моделі або бібліотеки.  # noqa: RUF003
EMBEDDING_MODEL_NAME = os.environ.get("TQMEMORY_EMBEDDING_MODEL", DEFAULT_EMBEDDING_MODEL_NAME)
RETRIEVAL_TABLE_NAME = "items"
# Fallback only — used when the active embedder cannot be probed (e.g. an empty
# schema built before any model is available). The real dimension comes from the
# model via _resolve_vector_dimensions().
DEFAULT_VECTOR_DIMENSIONS = 384
VECTOR_DIMENSIONS = DEFAULT_VECTOR_DIMENSIONS  # back-compat export; default fallback
PROJECT_RETRIEVAL_LAYOUT = "projects/<project_id>/retrieval/"
GLOBAL_RETRIEVAL_LAYOUT = "global/retrieval/"
ITEM_ID_FIELD = "item_id"
_MIRROR_SIGNATURE_FIELDS = (
    "scope", "project_id", "project_name", "source_kind", "note_kind", "tier",
    "item_id", "block_id", "note_id", "source_path", "heading_path", "title",
    "tags", "content_search", "content_summary_seed", "updated_at",
)


def _mirror_signature(row: Mapping[str, Any]) -> str:
    """Compare the full mirrored payload without loading or recomputing vectors."""
    payload = {
        key: (row.get(key) or []) if key in {"heading_path", "tags"} else row.get(key)
        for key in _MIRROR_SIGNATURE_FIELDS
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()

# Retrieval fusion tuning. Equal-weight RRF was measured to underperform pure
# vector on real corpora (the BM25 lane surfaces lexically-similar-but-wrong rows
# and drags a confident dense hit down, worst on doc-heavy corpora). So we gate
# the BM25 lane on dense confidence, and down-weight it when it does run.
#
# Confidence-state labels are calibrated from a measured top-hit distribution
# (2026-08-23 audit, 40 targeted queries over this project's live 115-note
# corpus): the old single 0.82 constant equalled the median top1 (0.828), so
# half of precise queries missed "high". CONFIDENCE_HIGH_SCORE (0.72) sits
# ~0.10 below that median; CONFIDENCE_MEDIUM_SCORE (0.52) keeps the upper half
# of relevant multi-topic hits out of "low" while genuinely weak matches stay low.
#
# VECTOR_GATE_THRESHOLD is deliberately INDEPENDENT of those labels: gating is
# a retrieval precision/recall tradeoff ("skip BM25 only when dense evidence is
# already near-exact"), not a UX label. Do not retune one when calibrating the
# other — each has its own measured justification.
#
# Its VALUE is now measured too, and the answer is regime-dependent — which is the
# gate behaving as designed rather than a number needing a tune. Swept over 300
# identifier-style queries (scripts/sweep_ranking_constant.py on the `ident`
# fixture, where dense similarity is low because the query is a bag of symbols):
# 0.82, 0.95 and 1.01 score identically to three decimals (MRR 0.402), so the gate
# fires in 0 of 300 and BM25 always runs; 0.70 moves one case; 0.00 (always skip
# BM25) costs -0.064 MRR. On the well-formed targeted queries of the 2026-08-23
# audit the median top1 was 0.828, so there the same threshold fires about half the
# time. So the gate stands aside exactly where the BM25 lane earns its place
# (+0.151 MRR over pure vector on that fixture) and engages where dense evidence
# really is near-exact. Validated from below, no headroom above — leave it at 0.82.
CONFIDENCE_HIGH_SCORE = 0.72
CONFIDENCE_MEDIUM_SCORE = 0.52
VECTOR_GATE_THRESHOLD = 0.82
# FTS_LANE_WEIGHT is the BM25 lane's RRF weight. It was 0.3, which did not
# down-weight the lane — it DISABLED it for anything the vector lane had not already
# found. That is arithmetic, not a property of any corpus: with k=60 and
# fetch_limit=30 every vector-only score falls in [1/90, 1/61], while an FTS-only hit
# at BM25 rank 1 scores w/61. To reach position p it must beat the vector row at rank
# p, i.e. w > (k+1)/(k+p) — 0.87 for position 10, 0.97 for the top 3, and >1 to
# displace the top hit. At 0.3 an FTS-only row scored 0.0049 against a worst-case
# vector 0.0111, so the lane could only ever reorder rows both lanes had returned.
# The symptom was visible all along: Hit@3 45.0% against Hit@5 46.3% on the notes
# fixture, a result list that stops filling up because there is nothing to fill it.
#
# Measured (scripts/sweep_ranking_constant.py --constant fts):
#   notes, 300 identifier queries | 0.3: Hit@1 35.3% Hit@5 46.3% MRR 0.402
#                                 | 0.9: Hit@1 49.0% Hit@5 64.7% MRR 0.561
#                                 | 1.0: Hit@1 43.7% Hit@5 77.7% MRR 0.574
#   docs, 179 block queries       | 0.3: Hit@1 95.5% MRR 0.973
#                                 | 0.9: Hit@1 95.5% MRR 0.973  (identical)
#                                 | 1.0: Hit@1 92.2% MRR 0.958  (-0.015)
# So 0.9 is Pareto-dominant: +0.159 MRR on notes for exactly zero cost on the
# doc-heavy corpus the old 0.3 was protecting. 1.0 buys another +0.012 on notes and
# is the ONLY setting that costs anything on docs, which is the regression the
# original equal-weight measurement found — so it is left on the table.
#
# 0.9 also gives the lane the semantics this comment always claimed — with one
# correction: by the time this lane runs, VECTOR_GATE_THRESHOLD has already ruled
# out high dense confidence, so "protects a confident hit" overstates it. What
# 0.9/(k+1) < 1/(k+1) actually buys is narrower: an FTS-only row can never take
# rank 1 away from whatever the dense lane currently has there, confident or not;
# it can only fill in below it, up to rank 8 (w > (k+1)/(k+p) puts the ceiling at
# p=8 for w=0.9, k=60). Two things follow from that ceiling, left as known limits
# rather than fixed here: a caller requesting fewer than 8 results will never see
# an FTS-only hit no matter how exact the lexical match; and an item that scores
# in BOTH lanes even at moderate rank can still outscore a dense-only rank-1 item,
# an additive-RRF property this weight does not change (0.3 had it too, just
# smaller). A confidence-scaled weight (scale FTS by how far top_distance sits
# below the gate) would remove the first correctly and soften the second; not
# attempted here for lack of a benchmark case where it changes the outcome.
#
# k is NOT a useful dial here: swept over k in {10, 20, 60} at w in
# {0.3, 0.5, 0.6, 0.9, 1.0}, every cell was identical to three decimals. Lowering k
# only moves the (k+1)/(k+p) threshold, it does not turn the weight into a smooth
# knob, so do not try to tune retrieval by changing the RRF k.
FTS_LANE_WEIGHT = 0.9

# BM25/FTS tokenizer language. LanceDB's native FTS applies a SINGLE Snowball
# stemmer per index, so this is a per-install choice (not per-document). The
# English default is the historical behavior and is byte-compatible with indexes
# built before this config was made explicit, so existing installs need no
# rebuild. Multilingual reality (measured on LanceDB 0.30.1):
#   - The `simple` base tokenizer splits on Unicode word boundaries, so Cyrillic
#     (UA/RU) already tokenizes correctly; lower_case + ascii_folding give case-
#     and accent-insensitive matching WITHOUT harming Cyrillic (ascii_folding
#     leaves non-Latin scripts intact). So UA/RU EXACT terms already match today.
#   - What English-stemming does NOT do is match Cyrillic INFLECTED forms
#     (документ vs документами). A Cyrillic-dominant deployer can set
#     TQMEMORY_FTS_LANGUAGE=Russian to stem RU (and many shared UA suffixes),
#     at the documented cost of dropping English stemming (one stemmer per index).
#   - Ukrainian has no Snowball stemmer (LanceDB rejects it), so Russian is the
#     closest selectable option. CJK is not segmented by native FTS; the dense
#     vector lane covers CJK/morphological semantics.
# Changing this value only takes effect after the FTS index is rebuilt
# (RetrievalIndex.rebuild_fts, or a reset + reindex) — like switching the model.
DEFAULT_FTS_LANGUAGE = "English"
# Snowball languages this LanceDB build accepts WITH remove_stop_words=True
# (empirically probed). An unrecognized TQMEMORY_FTS_LANGUAGE falls back to the
# default with a warning rather than letting create_fts_index raise — an
# uncaught raise there would silently disable the whole BM25 lane.
_FTS_STEMMER_LANGUAGES = frozenset(
    {
        "Danish",
        "Dutch",
        "English",
        "Finnish",
        "French",
        "German",
        "Hungarian",
        "Italian",
        "Norwegian",
        "Portuguese",
        "Russian",
        "Spanish",
        "Swedish",
    }
)


class TextEmbedder(Protocol):
    def encode(self, texts: Sequence[str]) -> Any:
        """Return one embedding vector per text item."""


# One model per process serves every project. Loading and encoding take this
# lock: two threads loading at once would build the model twice, and the
# tokenizer must not run on two threads at once. Encoding releases it between
# chunks, so a bulk re-embed in one project delays another project's query by
# at most one chunk.
EMBED_CHUNK_SIZE = 64
# Rows embedded and merged per LanceDB write, and ids per delete statement:
# a full rebuild holds one chunk in memory, never the whole corpus.
SYNC_CHUNK_ROWS = 256
DELETE_CHUNK_IDS = 500
_EMBED_LOCK = threading.Lock()
# Tables whose NULL list columns were already looked for in this process (heal_null_list_columns).
_HEALED_TABLES: set[str] = set()


def encode_texts(texts: Sequence[str], *, embedder: TextEmbedder | None = None) -> list[list[float]]:
    """Embed ``texts`` in ``EMBED_CHUNK_SIZE`` chunks, each under the embed lock."""

    items = list(texts)
    if not items:
        return []
    active = embedder or build_default_embedder()
    vectors: list[list[float]] = []
    for start in range(0, len(items), EMBED_CHUNK_SIZE):
        with _EMBED_LOCK:
            encoded = active.encode(items[start : start + EMBED_CHUNK_SIZE])
        vectors.extend([float(value) for value in vector] for vector in encoded)
    return vectors


def build_default_embedder() -> TextEmbedder:
    """Return the active embedder, selected by the TQMEMORY_EMBEDDING_BACKEND env:
    'fastembed' (default, ONNX Runtime) or 'sentence-transformers' (PyTorch).

    fastembed runs the SAME multilingual model as the legacy PyTorch backend but
    far lighter — ONNX Runtime instead of the PyTorch runtime (~1GB+ resident),
    which is what makes the server comfortable on a ~2GB-RAM machine and keeps
    the client install free of multi-GB torch wheels. The PyTorch backend needs
    the [torch] extra (dev installs get it via the dev dependency group for the
    parity test). Both backends produce vector-compatible embeddings for the
    default model. A full sync checks backend identity before reusing vectors.
    """
    backend = os.environ.get("TQMEMORY_EMBEDDING_BACKEND", "fastembed").strip().lower()
    with _EMBED_LOCK:
        if backend == "sentence-transformers":
            return _load_torch_embedder()
        return _load_fastembed_embedder()


class _TorchEmbedder:
    """Adapter exposing the TextEmbedder.encode interface over
    sentence-transformers (its own encode() signature is too loose to satisfy
    the protocol structurally - same reason _FastEmbedEmbedder exists)."""

    def __init__(self, model: SentenceTransformer) -> None:
        self._model = model

    def encode(self, texts: Sequence[str]) -> Any:
        return self._model.encode(list(texts))


@lru_cache(maxsize=1)
def _load_torch_embedder() -> _TorchEmbedder:
    try:
        from sentence_transformers import SentenceTransformer
    except ImportError as exc:
        raise RuntimeError(
            "TQMEMORY_EMBEDDING_BACKEND=sentence-transformers requests the legacy "
            "PyTorch backend, but sentence-transformers is not installed. Install it "
            "with `uv tool install --force 'turbo-quant-memory[torch]'` or unset the env var to use "
            "the default fastembed/ONNX backend (full sync re-embeds when needed)."
        ) from exc

    return _TorchEmbedder(SentenceTransformer(EMBEDDING_MODEL_NAME))


class _FastEmbedEmbedder:
    """Adapter exposing the TextEmbedder.encode interface over fastembed's ONNX
    embedding. Sized for symmetric models (our multilingual MiniLM default); an
    asymmetric query/passage model (e.g. e5) would need prefix handling added here."""

    def __init__(self, model_name: str) -> None:
        from fastembed import TextEmbedding

        self._model = TextEmbedding(model_name)

    def encode(self, texts: Sequence[str]) -> list[list[float]]:
        return [[float(value) for value in vector] for vector in self._model.embed(list(texts))]


@lru_cache(maxsize=1)
def _load_fastembed_embedder() -> _FastEmbedEmbedder:
    return _FastEmbedEmbedder(EMBEDDING_MODEL_NAME)


class RetrievalIndex:
    """File-backed retrieval index mirrored from the canonical JSON store."""

    def __init__(
        self,
        store: MemoryStore,
        *,
        embedder: TextEmbedder | None = None,
        embedding_model_name: str = EMBEDDING_MODEL_NAME,
    ) -> None:
        self.store = store
        self.embedding_model_name = embedding_model_name
        self._embedder = embedder
        self._custom_embedder_type = type(embedder) if embedder is not None else None

    def _embedding_identity(self) -> str:
        """Name, backend and version define vector compatibility. / Ідентичність простору векторів."""
        if self._custom_embedder_type is not None:
            backend = f"custom:{self._custom_embedder_type.__module__}.{self._custom_embedder_type.__qualname__}"
            return f"{self.embedding_model_name}|{backend}"
        backend = os.environ.get("TQMEMORY_EMBEDDING_BACKEND", "fastembed").strip().lower()
        package = "sentence-transformers" if backend == "sentence-transformers" else "fastembed"
        try:
            package_version = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            package_version = "unknown"
        return f"{self.embedding_model_name}|{backend}|{package_version}"

    def project_db_path(self, project_id: str | None = None) -> Path:
        return self.store.project_retrieval_dir(project_id)

    def global_db_path(self) -> Path:
        return self.store.global_retrieval_dir()

    def sync_project(self, project_id: str | None = None) -> int:
        """Mirror every block, project note and world element, streamed in chunks.

        Returns how many rows were mirrored; memory stays bounded by one
        chunk however large the project is.
        """
        resolved_project_id = project_id or self.store.project.project_id

        def _rows() -> Iterator[dict[str, Any]]:
            for block in self.store.iter_markdown_blocks(resolved_project_id):
                yield mirror_markdown_block(self.store, block, project_id=resolved_project_id)
            yield from self._build_note_rows(PROJECT_SCOPE)
            for element in self.store.list_world_elements(resolved_project_id):
                yield mirror_world_element(self.store, element, project_id=resolved_project_id)

        return self._sync_scope(PROJECT_SCOPE, _rows, project_id=resolved_project_id)

    def sync_global(self) -> int:
        """Mirror every global note (see ``sync_project``)."""
        return self._sync_scope(GLOBAL_SCOPE, lambda: iter(self._build_note_rows(GLOBAL_SCOPE)))

    def sync_project_notes(
        self,
        note_ids: Sequence[str],
        *,
        project_id: str | None = None,
    ) -> int:
        resolved_project_id = project_id or self.store.project.project_id
        rows: list[dict[str, Any]] = []
        for note_id in _dedupe_ids(note_ids):
            try:
                note = self.store.read_project_note(note_id, resolved_project_id)
            except FileNotFoundError:
                continue
            if note["note_status"] != ACTIVE_NOTE_STATUS:
                continue
            rows.append(mirror_note_record(self.store, note))
        return self.upsert_rows(PROJECT_SCOPE, rows, project_id=resolved_project_id)

    def sync_project_world(self, element_ids: Sequence[str], *, project_id: str | None = None) -> int:
        """Mirror the named world elements that are still active."""
        resolved_project_id = project_id or self.store.project.project_id
        wanted = set(_dedupe_ids(element_ids))
        rows = [
            mirror_world_element(self.store, element, project_id=resolved_project_id)
            for element in self.store.list_world_elements(resolved_project_id) if element["id"] in wanted
        ]
        return self.upsert_rows(PROJECT_SCOPE, rows, project_id=resolved_project_id)

    def sync_global_notes(self, note_ids: Sequence[str]) -> int:
        rows: list[dict[str, Any]] = []
        for note_id in _dedupe_ids(note_ids):
            try:
                note = self.store.read_global_note(note_id)
            except FileNotFoundError:
                continue
            if note["note_status"] != ACTIVE_NOTE_STATUS:
                continue
            rows.append(mirror_note_record(self.store, note))
        return self.upsert_rows(GLOBAL_SCOPE, rows)

    def sync_project_blocks(
        self,
        block_ids: Sequence[str],
        *,
        project_id: str | None = None,
    ) -> int:
        resolved_project_id = project_id or self.store.project.project_id

        def _rows() -> Iterator[dict[str, Any]]:
            for block_id in _dedupe_ids(block_ids):
                try:
                    block = self.store.read_markdown_block(block_id, resolved_project_id)
                except FileNotFoundError:
                    continue
                except (OSError, ValueError) as exc:
                    # A corrupt block must not fail the sync: the caller would fall
                    # back to a full re-sync, and the next search would do it again.
                    print(
                        f"[tqmemory] skipping unreadable markdown block {block_id}: {type(exc).__name__}: {exc}",
                        file=sys.stderr,
                    )
                    continue
                yield mirror_markdown_block(self.store, block, project_id=resolved_project_id)

        return self.upsert_rows(PROJECT_SCOPE, _rows(), project_id=resolved_project_id)

    def upsert_rows(
        self,
        scope: str,
        rows: Iterable[Mapping[str, Any]],
        *,
        project_id: str | None = None,
    ) -> int:
        """Insert or update rows in ``SYNC_CHUNK_ROWS`` chunks; returns how many."""
        written = 0
        for chunk in _chunked((dict(row) for row in rows), SYNC_CHUNK_ROWS):
            if written == 0:
                manifest = (
                    self.store.read_project_retrieval_manifest(project_id)
                    if scope == PROJECT_SCOPE
                    else self.store.read_global_retrieval_manifest()
                )
                if manifest is None or manifest.get("embedding_identity") != self._embedding_identity():
                    # Mark before writing: a crash cannot leave mixed vectors under a valid identity.
                    # Позначте до запису, щоб збій не приховав змішані вектори.
                    self._write_scope_manifest(scope, project_id=project_id, embedding_identity="mixed")
            self._write_chunk(scope, chunk, project_id=project_id)
            written += len(chunk)
        if written:
            self._write_scope_manifest(scope, project_id=project_id)
        return written

    def delete_items(
        self,
        scope: str,
        item_ids: Sequence[str],
        *,
        project_id: str | None = None,
    ) -> int:
        normalized_ids = _dedupe_ids(item_ids)
        if not normalized_ids:
            return 0

        table = self._open_scope_table(scope, project_id=project_id)
        if table is None:
            return 0

        # Bounded IN lists: a stale-row cleanup can name tens of thousands of ids.
        for start in range(0, len(normalized_ids), DELETE_CHUNK_IDS):
            batch = normalized_ids[start : start + DELETE_CHUNK_IDS]
            if len(batch) == 1:
                where = f"{ITEM_ID_FIELD} = {_quote_sql_string(batch[0])}"
            else:
                values = ", ".join(_quote_sql_string(item_id) for item_id in batch)
                where = f"{ITEM_ID_FIELD} IN ({values})"
            table.delete(where)
        self._write_scope_manifest(scope, project_id=project_id)
        return len(normalized_ids)

    def search(
        self,
        query: str,
        scope: str,
        *,
        limit: int,
        project_id: str | None = None,
        tier_filter: Sequence[str] | None = None,
        source_kinds: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Hybrid retrieval: dense vector search + BM25 (FTS), merged via RRF.

        Phase 3 brings the BM25 lane on top of the existing dense-vector
        recall. Each backend returns its top candidates independently;
        Reciprocal Rank Fusion combines them so an item that ranks well in
        either lane bubbles to the top.

        source_kinds narrows results to specific source types (e.g. only
        memory notes, or only markdown blocks) — in doc-heavy corpora the
        reference blocks otherwise crowd decision/lesson notes out of the
        top ranks on question-shaped queries.

        Backwards compatibility: if the on-disk LanceDB table has no FTS
        index yet (legacy installs that have not run the Phase 3
        migration), the FTS lane silently returns no rows and search
        falls back to vector-only — same behavior as before.
        """
        table = self._open_scope_table(scope, project_id=project_id)
        if table is None or self.count_rows(scope, project_id=project_id) == 0:
            return []

        where_conditions: list[str] = []
        if tier_filter and _table_has_tier_column(table):
            tiers_quoted = ", ".join(_quote_sql_string(str(t)) for t in tier_filter)
            where_conditions.append(f"tier IN ({tiers_quoted})")
        if source_kinds and _table_has_column(table, "source_kind"):
            kinds_quoted = ", ".join(_quote_sql_string(str(k)) for k in source_kinds)
            where_conditions.append(f"source_kind IN ({kinds_quoted})")
        where_clause: str | None = " AND ".join(where_conditions) or None

        # Take a few extra candidates per lane so RRF has signal to merge.
        fetch_limit = max(limit * 3, limit)
        query_vector = self._embed_texts([query])[0]
        vector_rows = _safe_vector_search(table, query_vector, fetch_limit, where_clause)

        # Vector-first gating: when the dense lane already has a confident top hit,
        # return it directly and skip BM25 entirely. Equal-weight RRF was measured
        # to drag a confident dense hit DOWN when BM25 surfaced lexically-similar-
        # but-wrong rows (worst on doc-heavy corpora). Gating fixes that and also
        # saves the FTS query on the common confident case.
        if vector_rows:
            top_distance = float(vector_rows[0].get("_distance", 1.0))
            if (1.0 - min(top_distance, 1.0)) >= VECTOR_GATE_THRESHOLD:
                return vector_rows[:limit]

        # Low dense confidence: bring in BM25 as a rescue lane that recovers recall
        # without overruling the dense lane. FTS_LANE_WEIGHT is what makes that true
        # rather than aspirational — see the note on the constant for why a smaller
        # weight silences the lane outright instead of merely quietening it.
        fts_rows = _safe_fts_search(table, query, fetch_limit, where_clause)
        merged = _rrf_merge(
            [vector_rows, fts_rows], k=60, limit=limit, weights=[1.0, FTS_LANE_WEIGHT]
        )
        return merged

    def find_similar(
        self,
        text: str,
        scope: str,
        *,
        limit: int = 5,
        project_id: str | None = None,
        exclude_item_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Dense-vector nearest neighbours for write-time duplicate/conflict
        surfacing.

        Unlike :meth:`search`, this uses ONLY the vector lane and returns a
        ``score`` that is an interpretable cosine similarity in ``[0, 1]``
        (``1`` = identical). Duplicate/supersede detection needs an absolute
        similarity, not an RRF rank-fusion score whose magnitude is meaningless
        on its own. Best-effort: degrades to an empty list if the index is
        unavailable or empty, so it can never block a write.
        """
        if not text.strip():
            return []
        table = self._open_scope_table(scope, project_id=project_id)
        if table is None or self.count_rows(scope, project_id=project_id) == 0:
            return []
        query_vector = self._embed_texts([text])[0]
        # Fetch one extra when excluding self so we still return up to `limit`.
        fetch = limit + (1 if exclude_item_id else 0)
        rows = _safe_vector_search(table, query_vector, fetch, None)
        results: list[dict[str, Any]] = []
        for row in rows:
            item_id = str(row.get("item_id", ""))
            if exclude_item_id and item_id == exclude_item_id:
                continue
            distance = float(row.get("_distance", 1.0))
            results.append(
                {
                    "item_id": item_id,
                    "title": str(row.get("title", "")),
                    "note_kind": row.get("note_kind"),
                    "tier": row.get("tier"),
                    "source_kind": row.get("source_kind"),
                    "source_path": row.get("source_path"),
                    "updated_at": row.get("updated_at"),
                    # Mirrors retrieval._distance_to_score; inlined to avoid a
                    # retrieval -> retrieval_index import cycle.
                    "score": round(max(0.0, 1.0 - min(distance, 1.0)), 4),
                }
            )
            if len(results) >= limit:
                break
        return results

    def list_rows(self, scope: str, *, project_id: str | None = None) -> list[dict[str, Any]]:
        table = self._open_scope_table(scope, project_id=project_id)
        if table is None or self.count_rows(scope, project_id=project_id) == 0:
            return []
        return [_normalize_row(row) for row in table.to_arrow().to_pylist()]

    def sample_rows(self, scope: str, *, per_kind: int, project_id: str | None = None) -> list[dict[str, Any]]:
        """Up to ``per_kind`` rows of each source kind, read-only and without an embedder.

        For the self_test read probe. Sampling by kind matters: a sync writes
        every markdown block before the notes, so the first rows of a
        doc-heavy table are all blocks and never reach a damaged note. Rows are
        normalized like those of a search.
        """
        table = self._open_scope_table(scope, project_id=project_id)
        if table is None or self.count_rows(scope, project_id=project_id) == 0:
            return []
        if _table_has_column(table, "source_kind"):
            arrows = [
                table.search().where(f"source_kind = {_quote_sql_string(kind)}").limit(per_kind).to_arrow()
                for kind in (MARKDOWN_SOURCE_KIND, NOTE_SOURCE_KIND, WORLD_SOURCE_KIND)
            ]
        else:  # a legacy table without the column has no kinds to tell apart
            arrows = [table.search().limit(per_kind).to_arrow()]
        return [_normalize_row(row) for arrow in arrows for row in arrow.to_pylist()]

    def existing_item_ids(self, scope: str, *, project_id: str | None = None) -> set[str]:
        """Set of ``item_id`` currently materialized in the scope table.

        Used by drift repair to reconcile the index against the store by id
        (delete stale rows, re-embed only the missing ones) instead of a full
        O(corpus) re-embed. Reads only the id column; never embeds.
        """
        table = self._open_scope_table(scope, project_id=project_id)
        if table is None or self.count_rows(scope, project_id=project_id) == 0:
            return set()
        column = table.to_arrow().column(ITEM_ID_FIELD).to_pylist()
        return {str(item_id) for item_id in column if item_id is not None}

    def existing_item_updated_at(self, scope: str, *, project_id: str | None = None) -> dict[str, str]:
        """Map ``item_id`` -> ``updated_at`` as materialized in the scope table.

        Drift repair compares these against the store's timestamps to catch
        on-disk edits to an EXISTING item — a pure by-id diff cannot see those.
        Reads only the two columns; never embeds.
        """
        table = self._open_scope_table(scope, project_id=project_id)
        row_count = 0 if table is None else self.count_rows(scope, project_id=project_id)
        if table is None or row_count == 0:
            return {}
        # Project the two columns: a full read pulls every vector into memory
        # (about 5 KB per row) on every search.
        columns = [name for name in (ITEM_ID_FIELD, "updated_at") if name in table.schema.names]
        arrow = table.search().select(columns).limit(row_count).to_arrow()
        ids = arrow.column(ITEM_ID_FIELD).to_pylist()
        if "updated_at" in arrow.column_names:
            stamps: list[Any] = arrow.column("updated_at").to_pylist()
        else:  # legacy tables without the column: force one re-embed by reporting empty stamps
            stamps = [None] * len(ids)
        return {
            str(item_id): str(stamp or "")
            for item_id, stamp in zip(ids, stamps, strict=True)
            if item_id is not None
        }

    def existing_item_signatures(self, scope: str, *, project_id: str | None = None) -> dict[str, str]:
        """Stream non-vector columns for a bounded-memory full-sync diff."""
        table = self._open_scope_table(scope, project_id=project_id)
        if table is None or self.count_rows(scope, project_id=project_id) == 0:
            return {}
        if not set(_MIRROR_SIGNATURE_FIELDS).issubset(table.schema.names):
            return {}  # A legacy schema needs a full re-merge.
        signatures: dict[str, str] = {}
        batches = table.search().select(list(_MIRROR_SIGNATURE_FIELDS)).limit(None).to_batches(batch_size=512)
        for batch in batches:
            for row in batch.to_pylist():
                signatures[str(row[ITEM_ID_FIELD])] = _mirror_signature(row)
        return signatures

    def count_rows(self, scope: str, project_id: str | None = None) -> int:
        table = self._open_scope_table(scope, project_id=project_id)
        if table is None:
            return 0

        count_method = getattr(table, "count_rows", None)
        if callable(count_method):
            return int(count_method())

        legacy_count_method = getattr(table, "countRows", None)
        if callable(legacy_count_method):
            return int(legacy_count_method())

        raise AttributeError("LanceDB table does not expose a supported count_rows method.")

    def _embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []

        embedder = self._embedder or build_default_embedder()
        self._embedder = embedder
        return encode_texts(texts, embedder=embedder)

    def _build_note_rows(self, scope: str) -> list[dict[str, Any]]:
        return [mirror_note_record(self.store, note) for note in self.store.list_notes(scope)]

    def _sync_scope(
        self,
        scope: str,
        row_source: Callable[[], Iterable[dict[str, Any]]],
        *,
        project_id: str | None = None,
    ) -> int:
        """Make the scope table hold exactly the rows of ``row_source``.

        Source rows are embedded in ``SYNC_CHUNK_ROWS`` batches, while existing
        signatures remain in memory; missing rows are deleted afterwards. If a merge fails, the
        table is rewritten from a fresh pass over the source, streamed the
        same way.
        """
        manifest = (
            self.store.read_project_retrieval_manifest(project_id)
            if scope == PROJECT_SCOPE
            else self.store.read_global_retrieval_manifest()
        )
        has_table = self._open_scope_table(scope, project_id=project_id) is not None
        identity = self._embedding_identity()
        if has_table and (manifest is None or manifest.get("embedding_identity") != identity):
            # Old or changed model: every vector needs replacing, including unchanged text.
            # Стара або змінена модель: усі вектори треба побудувати заново.  # noqa: RUF003
            return self._overwrite_scope(scope, row_source, project_id=project_id)
        existing_signatures = self.existing_item_signatures(scope, project_id=project_id)
        existing_ids = set(existing_signatures) or self.existing_item_ids(scope, project_id=project_id)
        seen_ids: set[str] = set()
        try:
            for chunk in _chunked(row_source(), SYNC_CHUNK_ROWS):
                seen_ids.update(str(row[ITEM_ID_FIELD]) for row in chunk)
                changed = [
                    row for row in chunk
                    if existing_signatures.get(str(row[ITEM_ID_FIELD])) != _mirror_signature(row)
                ]
                if changed:
                    self._write_chunk(scope, changed, project_id=project_id)
        except Exception as exc:
            print(
                f"[tqmemory] {scope} mirror merge failed ({type(exc).__name__}: {exc}); rewriting the table",
                file=sys.stderr,
            )
            return self._overwrite_scope(scope, row_source, project_id=project_id)
        if not seen_ids:
            if existing_ids or not has_table:
                self.reset_scope(scope, project_id=project_id)
            self._write_scope_manifest(scope, project_id=project_id, embedding_identity=identity)
            return 0
        stale_ids = existing_ids - seen_ids
        if stale_ids:
            self.delete_items(scope, sorted(stale_ids), project_id=project_id)
        self._write_scope_manifest(scope, project_id=project_id, embedding_identity=identity)
        return len(seen_ids)

    def _overwrite_scope(
        self,
        scope: str,
        row_source: Callable[[], Iterable[dict[str, Any]]],
        *,
        project_id: str | None = None,
    ) -> int:
        table: Any = None
        written = 0
        for chunk in _chunked(row_source(), SYNC_CHUNK_ROWS):
            indexed = self._with_vectors(chunk)
            if table is None:
                table = self._connect_scope(scope, project_id=project_id).create_table(
                    RETRIEVAL_TABLE_NAME, indexed, schema=_schema_for(indexed), mode="overwrite"
                )
            else:
                table.add(indexed)
            written += len(chunk)
        if table is None:
            self.reset_scope(scope, project_id=project_id)
            self._write_scope_manifest(scope, project_id=project_id, embedding_identity=self._embedding_identity())
            return 0
        self._write_scope_manifest(scope, project_id=project_id, embedding_identity=self._embedding_identity())
        return written

    def _write_chunk(self, scope: str, rows: list[dict[str, Any]], *, project_id: str | None = None) -> None:
        """Embed one chunk and insert or update it, creating the table if missing."""
        indexed = self._with_vectors(rows)
        table = self._open_scope_table(scope, project_id=project_id)
        if table is None:
            # Declared schema, never inferred: a first chunk of markdown rows
            # alone would type note_kind/note_id as null and tags as
            # list<null>, and every later note upsert would then fail.
            self._connect_scope(scope, project_id=project_id).create_table(
                RETRIEVAL_TABLE_NAME, indexed, schema=_schema_for(indexed), mode="overwrite"
            )
            return
        _repair_null_columns(table)
        _backfill_null_lists(table)
        table.merge_insert(ITEM_ID_FIELD).when_matched_update_all().when_not_matched_insert_all().execute(indexed)

    def _with_vectors(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        vectors = self._embed_texts([row["content_search"] for row in rows])
        return [{**row, "vector": vector} for row, vector in zip(rows, vectors, strict=True)]

    def _connect_scope(self, scope: str, *, project_id: str | None = None) -> Any:
        db_path = self.project_db_path(project_id) if scope == PROJECT_SCOPE else self.global_db_path()
        db_path.mkdir(parents=True, exist_ok=True)
        import lancedb

        return lancedb.connect(str(db_path))

    def reset_scope(self, scope: str, *, project_id: str | None = None) -> None:
        db_path = self.project_db_path(project_id) if scope == PROJECT_SCOPE else self.global_db_path()
        db_path.mkdir(parents=True, exist_ok=True)
        import lancedb

        database = lancedb.connect(str(db_path))
        database.create_table(RETRIEVAL_TABLE_NAME, schema=_table_schema(), mode="overwrite")
        self._write_scope_manifest(scope, project_id=project_id)

    def rebuild_fts(self, scope: str, *, project_id: str | None = None) -> bool:
        """Rebuild the BM25/FTS index with the current tokenizer config.

        The lazy ``_ensure_fts_index`` path only CREATES a missing index; it
        never replaces an existing one. So after changing TQMEMORY_FTS_LANGUAGE
        this is how the new stemmer actually reaches an already-built table.
        Returns False when the scope table does not exist yet (nothing to
        rebuild); a genuine LanceDB failure propagates so the caller sees it.
        """
        table = self._open_scope_table(scope, project_id=project_id)
        if table is None:
            return False
        _rebuild_fts_index(table)
        return True

    def heal_null_list_columns(self, scope: str, *, project_id: str | None = None) -> None:
        """Fill the NULL list columns of an existing table, once per process per table.

        For a read to call: reads already treat NULL as [], so this is best
        effort and never raises. A heal that fails (say a commit conflict with
        another writer) is not retried by every search; the next write to the
        table heals it as well. The caller holds the scope's lock.
        """
        db_path = self.project_db_path(project_id) if scope == PROJECT_SCOPE else self.global_db_path()
        key = str(db_path)
        if key in _HEALED_TABLES:
            return
        table = self._open_scope_table(scope, project_id=project_id)
        if table is None:
            return
        _HEALED_TABLES.add(key)
        try:
            _backfill_null_lists(table)
        except Exception as exc:
            print(
                f"[tqmemory] could not backfill NULL list columns of the {scope} index: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )

    def _open_scope_table(self, scope: str, project_id: str | None = None) -> Any | None:
        if scope == PROJECT_SCOPE:
            db_path = self.project_db_path(project_id)
        elif scope == GLOBAL_SCOPE:
            db_path = self.global_db_path()
        else:
            raise ValueError(f"Unsupported retrieval scope: {scope}")

        if not db_path.exists():
            return None

        import lancedb

        database = lancedb.connect(str(db_path))
        try:
            return database.open_table(RETRIEVAL_TABLE_NAME)
        except Exception:
            return None

    def _write_scope_manifest(
        self, scope: str, *, project_id: str | None = None, embedding_identity: str | None = None
    ) -> None:
        if scope == PROJECT_SCOPE:
            self.store.write_project_retrieval_manifest(project_id, embedding_identity=embedding_identity)
            return
        if scope == GLOBAL_SCOPE:
            self.store.write_global_retrieval_manifest(embedding_identity=embedding_identity)
            return
        raise ValueError(f"Unsupported retrieval scope: {scope}")


def _schema_for(indexed_rows: Sequence[Mapping[str, Any]]) -> pa.Schema:
    """The declared table schema, sized to the rows' own vectors."""
    return _table_schema(len(indexed_rows[0]["vector"]))


def _is_null_type(data_type: Any) -> bool:
    import pyarrow as pa

    return bool(pa.types.is_null(data_type) or (pa.types.is_list(data_type) and pa.types.is_null(data_type.value_type)))


def _repair_null_columns(table: Any) -> None:
    """Give columns that were inferred as null their declared type.

    Tables created from markdown rows alone (before 0.32.0) typed note_kind,
    note_id and tags as null, and every note upsert then failed with "Spill
    has sent an error", falling back to a full re-sync. Such columns hold no
    data, so dropping and re-adding them with the declared type loses nothing
    and needs no re-embedding.
    """
    import pyarrow as pa

    schema = table.schema
    vector_type = schema.field("vector").type if "vector" in schema.names else None
    dimensions = getattr(vector_type, "list_size", None)
    expected = _table_schema(dimensions if isinstance(dimensions, int) and dimensions > 0 else None)
    broken = [
        field.name
        for field in schema
        if field.name in expected.names
        and _is_null_type(field.type)
        and not _is_null_type(expected.field(field.name).type)
    ]
    if not broken:
        return
    print(f"[tqmemory] retyping null mirror columns {broken}", file=sys.stderr)
    table.drop_columns(broken)
    table.add_columns(pa.schema([expected.field(name) for name in broken]))


# list<string> mirror columns. Rows carry [] (never NULL) where there is nothing to list.
_LIST_COLUMNS = ("heading_path", "tags")
_EMPTY_STRING_LIST_SQL = "arrow_cast(make_array(), 'List(Utf8)')"


def _backfill_null_lists(table: Any) -> None:
    """Turn NULL into [] in the list columns, in place and without re-embedding.

    _repair_null_columns re-adds a retyped column with NULL in every existing
    row, though those rows meant an empty list, and tables repaired by 0.32
    already hold that NULL. Only list columns are filled: a NULL block_id,
    note_kind or note_id is correct for the other kind of row. The count guard
    keeps a healthy table from getting a new Lance version on every sync.
    """
    for name in _LIST_COLUMNS:
        if name not in table.schema.names or _is_null_type(table.schema.field(name).type):
            continue
        if table.count_rows(f"{name} IS NULL") == 0:
            continue
        print(f"[tqmemory] backfilling NULL {name} with empty lists", file=sys.stderr)
        table.update(where=f"{name} IS NULL", values_sql={name: _EMPTY_STRING_LIST_SQL})


def _normalize_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """A mirror row with NULL list columns read as [].

    Tables healed before this version, and any table nobody has written to
    since upgrading, still hold NULL there; `.get(key, [])` does not help
    because the key is present.
    """
    normalized = dict(row)
    for name in _LIST_COLUMNS:
        if name in normalized and normalized[name] is None:
            normalized[name] = []
    return normalized


def _chunked(items: Iterable[Any], size: int) -> Iterator[list[Any]]:
    chunk: list[Any] = []
    for item in items:
        chunk.append(item)
        if len(chunk) >= size:
            yield chunk
            chunk = []
    if chunk:
        yield chunk


def _dedupe_ids(item_ids: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(str(item_id) for item_id in item_ids if str(item_id).strip()))


def _quote_sql_string(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _safe_vector_search(
    table: Any,
    query_vector: list[float],
    limit: int,
    where_clause: str | None,
) -> list[dict[str, Any]]:
    """Dense-vector lane. Returns rows with `_distance`. Defensive on any
    LanceDB error so search keeps working even if one lane breaks."""
    try:
        builder = table.search(query_vector).metric("cosine").limit(limit)
        if where_clause:
            builder = builder.where(where_clause)
        return [_normalize_row(row) for row in builder.to_list()]
    except Exception as exc:
        # The vector lane is primary; a persistent failure here (corrupt table,
        # disk full) otherwise looks like "no results". Make it visible (M2).
        print(f"[tqmemory] vector search lane failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return []


def _safe_fts_search(
    table: Any,
    query_text: str,
    limit: int,
    where_clause: str | None,
) -> list[dict[str, Any]]:
    """BM25/FTS lane. Returns rows with `_score`. Idempotently ensures the
    FTS index exists on first use; degrades to an empty list on legacy
    installs whose table predates the Phase 3 index."""
    if not query_text.strip():
        return []
    try:
        _ensure_fts_index(table)
        builder = table.search(query_text, query_type="fts").limit(limit)
        if where_clause:
            builder = builder.where(where_clause)
        return [_normalize_row(row) for row in builder.to_list()]
    except Exception as exc:
        # FTS is the secondary lane; on current installs the index exists, so a
        # failure here (not just a legacy missing-index) is worth surfacing (M2).
        print(f"[tqmemory] fts search lane failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return []


def _resolve_fts_language() -> str:
    """Snowball stemmer language for the BM25 lane, from TQMEMORY_FTS_LANGUAGE.

    Defaults to English (unchanged behavior). An empty or unrecognized value
    falls back to the default with a stderr warning — see _FTS_STEMMER_LANGUAGES
    for why we never pass an unvalidated value straight to create_fts_index.
    """
    raw = os.environ.get("TQMEMORY_FTS_LANGUAGE", DEFAULT_FTS_LANGUAGE).strip()
    if not raw:
        return DEFAULT_FTS_LANGUAGE
    normalized = raw.capitalize()
    if normalized not in _FTS_STEMMER_LANGUAGES:
        print(
            f"[tqmemory] TQMEMORY_FTS_LANGUAGE={raw!r} is not a supported FTS "
            f"stemmer language; falling back to {DEFAULT_FTS_LANGUAGE}. "
            f"Supported: {', '.join(sorted(_FTS_STEMMER_LANGUAGES))}.",
            file=sys.stderr,
        )
        return DEFAULT_FTS_LANGUAGE
    return normalized


def _fts_index_kwargs() -> dict[str, Any]:
    """Explicit BM25/FTS tokenizer config for create_fts_index.

    Pinned EXPLICITLY rather than relying on LanceDB's implicit defaults so a
    future LanceDB upgrade cannot silently change retrieval tokenization, and so
    the multilingual reasoning lives in one visible place (see DEFAULT_FTS_LANGUAGE).
    The values match LanceDB 0.30.1's defaults for the English case, i.e. existing
    indexes stay byte-compatible and need no rebuild.
    """
    return {
        "use_tantivy": False,
        "base_tokenizer": "simple",
        "language": _resolve_fts_language(),
        "lower_case": True,
        "stem": True,
        "remove_stop_words": True,
        "ascii_folding": True,
        "with_position": False,
    }


def _ensure_fts_index(table: Any) -> None:
    """Create the BM25 index on `content_search` if missing. Idempotent.

    LanceDB raises when the index already exists and `replace=False`; that
    is exactly the no-op path we want.
    """
    try:
        table.create_fts_index("content_search", replace=False, **_fts_index_kwargs())
    except Exception:
        pass


def _rebuild_fts_index(table: Any) -> None:
    """Force-rebuild the BM25 index with the current tokenizer config.

    Unlike _ensure_fts_index this passes ``replace=True``, so it is the path to
    apply a changed TQMEMORY_FTS_LANGUAGE onto an already-indexed table. It does
    NOT swallow errors: callers (migrations, RetrievalIndex.rebuild_fts) want a
    genuine failure to surface rather than leave a stale index in place.
    """
    table.create_fts_index("content_search", replace=True, **_fts_index_kwargs())


def _rrf_merge(
    result_lists: list[list[dict[str, Any]]],
    *,
    k: int = 60,
    limit: int,
    weights: Sequence[float] | None = None,
) -> list[dict[str, Any]]:
    """Reciprocal Rank Fusion.

    For each row, score = sum over lanes of 1 / (k + rank_in_lane). Higher
    is better. `k=60` is the standard from the original RRF paper and
    keeps the formula robust to outliers.

    By convention ``result_lists`` is ``[vector_rows, fts_rows]``. Items
    that appeared only in the FTS lane lack a real `_distance`. Rather than
    a flat neutral value (which pinned every BM25-only hit to the same
    base score regardless of how strongly BM25 matched), we synthesize a
    `_distance` from the item's BM25 rank: rank 1 -> ~0.15 (a strong
    exact-term match can then reach high confidence), decaying with rank.
    This is what lets the BM25 lane actually influence the downstream
    additive score instead of being silently capped.
    """
    scores: dict[str, float] = {}
    rows: dict[str, dict[str, Any]] = {}
    fts_rank: dict[str, int] = {}
    for lane_index, hits in enumerate(result_lists):
        lane_weight = (
            weights[lane_index] if weights is not None and lane_index < len(weights) else 1.0
        )
        for rank, row in enumerate(hits, start=1):
            iid = str(row.get("item_id") or "")
            if not iid:
                continue
            scores[iid] = scores.get(iid, 0.0) + lane_weight / (k + rank)
            # Lane 1 is the FTS lane by convention; remember each item's
            # best BM25 rank so FTS-only hits can be scored by it below.
            if lane_index == 1:
                fts_rank.setdefault(iid, rank)
            if iid not in rows:
                rows[iid] = dict(row)
            elif "_distance" not in rows[iid] and "_distance" in row:
                # Prefer the vector row when an item appeared in both lanes:
                # _distance carries more downstream signal than _score alone.
                rows[iid] = dict(row)

    ordered = sorted(scores.items(), key=lambda kv: -kv[1])
    output: list[dict[str, Any]] = []
    for iid, rrf_score in ordered[:limit]:
        record = rows[iid]
        if "_distance" not in record:
            # FTS-only hit: map its BM25 rank to a synthetic distance so the
            # additive scorer reflects how well BM25 matched (rank 1 -> 0.15,
            # +0.08 per rank, capped at 0.6) instead of a flat neutral that
            # capped every BM25 hit at the same mid-range base.
            rank = fts_rank.get(iid, limit)
            record["_distance"] = round(min(0.15 + 0.08 * (rank - 1), 0.6), 4)
        record["_rrf_score"] = round(rrf_score, 6)
        output.append(record)
    return output


def _table_has_tier_column(table: Any) -> bool:
    """True when the LanceDB table carries the Phase-2 `tier` column.

    Returns False for v1 tables that pre-date Phase 2 (and for any
    unexpected schema-introspection failure). Falling back to False
    means tier_filter is skipped silently — degraded but not broken.
    `schema` can be a property whose getter raises (e.g. old or
    proxied LanceDB versions), so we wrap the read itself, not just
    the `.names` access.
    """
    return _table_has_column(table, "tier")


def _table_has_column(table: Any, column: str) -> bool:
    try:
        schema_attr = getattr(table, "schema", None)
    except Exception:
        return False
    if schema_attr is None:
        return False
    try:
        field_names = list(schema_attr.names)
    except Exception:
        return False
    return column in field_names


def mirror_markdown_block(
    store: MemoryStore,
    block: Mapping[str, Any],
    *,
    project_id: str,
) -> dict[str, Any]:
    from .store import NOTE_TIER_REFERENCE  # local import avoids cycle

    heading_path = [str(heading) for heading in block.get("heading_path", [])]
    title = heading_path[-1] if heading_path else str(block["source_path"])
    content_raw = str(block["content_raw"])
    content_search = "\n".join(part for part in [title, content_raw] if part)
    return {
        "scope": PROJECT_SCOPE,
        "project_id": project_id,
        "project_name": store.project.project_name,
        "source_kind": MARKDOWN_SOURCE_KIND,
        "note_kind": None,
        "tier": NOTE_TIER_REFERENCE,
        "item_id": str(block["block_id"]),
        "block_id": str(block["block_id"]),
        "note_id": None,
        "source_path": str(block["source_path"]),
        "heading_path": heading_path,
        "title": title,
        "tags": [],
        "content_search": content_search,
        "content_summary_seed": content_raw,
        "updated_at": str(block["updated_at"]),
    }


def mirror_note_record(store: MemoryStore, note: Mapping[str, Any]) -> dict[str, Any]:
    from .store import NOTE_TIER_DURABLE, tier_for_kind  # local import avoids cycle

    title = str(note["title"])
    content = str(note["content"])
    note_kind = str(note["note_kind"])
    tags = [str(tag) for tag in note.get("tags", [])]
    content_search = "\n".join(part for part in [title, note_kind, " ".join(tags), content] if part)
    tier = note.get("tier") or tier_for_kind(note_kind) or NOTE_TIER_DURABLE
    return {
        "scope": str(note["scope"]),
        "project_id": str(note["project_id"]),
        "project_name": str(note["project_name"]),
        "source_kind": NOTE_SOURCE_KIND,
        "note_kind": note_kind,
        "tier": str(tier),
        "item_id": str(note["note_id"]),
        "block_id": None,
        "note_id": str(note["note_id"]),
        "source_path": str(store.note_source_path(note)),
        "heading_path": [],
        "title": title,
        "tags": tags,
        "content_search": content_search,
        "content_summary_seed": content,
        "updated_at": str(note["updated_at"]),
    }


def _resolve_vector_dimensions() -> int:
    """Embedding dimension of the ACTIVE model, probed once via a tiny encode.

    Derived rather than hardcoded so a deployer can point TQMEMORY_EMBEDDING_MODEL
    at a higher-quality / different-dimension model (e.g. BAAI/bge-m3 at 1024) and
    have the retrieval schema follow automatically after a reindex. Falls back to
    DEFAULT_VECTOR_DIMENSIONS if the model cannot be probed.
    """
    try:
        probe = encode_texts(["dimension probe"])
        return len(probe[0])
    except Exception:
        return DEFAULT_VECTOR_DIMENSIONS


def _table_schema(dimensions: int | None = None) -> pa.Schema:
    import pyarrow as pa

    vector_dim = dimensions if dimensions is not None else _resolve_vector_dimensions()
    return pa.schema(
        [
            pa.field("scope", pa.string()),
            pa.field("project_id", pa.string()),
            pa.field("project_name", pa.string()),
            pa.field("source_kind", pa.string()),
            pa.field("note_kind", pa.string()),
            pa.field("tier", pa.string()),
            pa.field("item_id", pa.string()),
            pa.field("block_id", pa.string()),
            pa.field("note_id", pa.string()),
            pa.field("source_path", pa.string()),
            pa.field("heading_path", pa.list_(pa.string())),
            pa.field("title", pa.string()),
            pa.field("tags", pa.list_(pa.string())),
            pa.field("content_search", pa.string()),
            pa.field("content_summary_seed", pa.string()),
            pa.field("updated_at", pa.string()),
            pa.field("vector", pa.list_(pa.float32(), vector_dim)),
        ]
    )


__all__ = [
    "DEFAULT_EMBEDDING_MODEL_NAME",
    "DEFAULT_FTS_LANGUAGE",
    "EMBEDDING_MODEL_NAME",
    "GLOBAL_RETRIEVAL_LAYOUT",
    "ITEM_ID_FIELD",
    "PROJECT_RETRIEVAL_LAYOUT",
    "RETRIEVAL_TABLE_NAME",
    "VECTOR_DIMENSIONS",
    "RetrievalIndex",
    "build_default_embedder",
    "mirror_markdown_block",
    "mirror_note_record",
]
