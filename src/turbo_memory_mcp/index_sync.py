"""Keeping the derived retrieval index in step with the canonical store."""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .dispatch_common import build_runtime_context
from .ingestion import assess_project_index_freshness, index_paths_with_sync_plan
from .locks import DEFAULT_SCOPE_LOCKS
from .refresher import IndexRefresher, RefreshProgress
from .retrieval_index import RetrievalIndex
from .store import (
    GLOBAL_SCOPE,
    MARKDOWN_FORMAT_VERSION,
    PROJECT_SCOPE,
    RETRIEVAL_FORMAT_VERSION,
    MemoryStore,
)

# Search-time refresh budget: what one search or hydrate does inline before it
# answers. The rest goes to DEFAULT_REFRESHER, in batches under the project
# lock. Overridable per deployment; unparseable or non-positive values fall
# back to the defaults.
INLINE_REFRESH_FILES = 25
INLINE_REFRESH_ITEMS = 500
ENV_INLINE_REFRESH_FILES = "TQMEMORY_INLINE_REFRESH_FILES"
ENV_INLINE_REFRESH_ITEMS = "TQMEMORY_INLINE_REFRESH_ITEMS"


def _inline_refresh_budget(environ: Mapping[str, str] | None, name: str, default: int) -> int:
    env = os.environ if environ is None else environ
    try:
        value = int(str(env.get(name, "")).strip())
    except ValueError:
        return default
    return value if value > 0 else default


def refresh_project_batch(
    store: MemoryStore, *, max_files: int | None, max_items: int | None
) -> RefreshProgress:
    """Bring the project index up to date, doing at most the given work.

    ``None`` budgets mean "everything". With budgets, the markdown pass parses
    at most ``max_files`` changed files and the mirror repair embeds at most
    ``max_items`` rows; the rest is reported for a later batch. A markdown or
    retrieval format change still rebuilds in one go: those are rare, and a
    full markdown pass cannot be split (it ignores the manifests).
    """

    bounded = max_files is not None or max_items is not None
    remaining_files = 0
    root = store.project.project_root
    markdown_roots = store.list_markdown_roots()
    markdown_manifest = store.read_markdown_manifest()
    if markdown_roots and (
        markdown_manifest is None or int(markdown_manifest.get("format_version", 0)) != MARKDOWN_FORMAT_VERSION
    ):
        try:
            _, sync_plan = index_paths_with_sync_plan(store, mode="full", cwd=root)
        except FileNotFoundError:
            pass
        else:
            _apply_project_index_sync_plan(store, sync_plan, bounded=bounded)
    elif assess_project_index_freshness(store, cwd=root)["needs_reindex"]:
        try:
            payload, sync_plan = index_paths_with_sync_plan(
                store, mode="incremental", cwd=root, max_changed_files=max_files
            )
        except FileNotFoundError:
            pass
        else:
            remaining_files = int(str(payload.get("remaining_files", 0)))
            _apply_project_index_sync_plan(store, sync_plan, bounded=bounded)

    if _project_retrieval_requires_rebuild(store):
        _rebuild_scope_index_for_format_change(store, PROJECT_SCOPE)

    # Notes-only projects never enter the markdown branch above, so drift
    # repair must also run here: catches added/removed notes AND on-disk
    # content edits (updated_at drift) before they surface as stale results.
    index = RetrievalIndex(store)
    remaining_items = 0
    try:
        embedded, still_pending = _mirror_pending_blocks(store, index, max_items=max_items)
        repair_budget = None if max_items is None else max(max_items - embedded, 0)
        remaining_items = len(still_pending) + _repair_project_retrieval_if_needed(
            store, index, max_items=repair_budget, skip_block_ids=still_pending
        )
    except Exception as exc:
        _rebuild_scope_index_after_error(index, PROJECT_SCOPE, exc)
    return RefreshProgress(remaining_files=remaining_files, remaining_items=remaining_items)


def _run_refresh_batch(
    cwd: str | None, environ: Mapping[str, str] | None, max_files: int, max_items: int
) -> RefreshProgress:
    _, store = build_runtime_context(cwd=cwd, environ=environ)
    return refresh_project_batch(store, max_files=max_files, max_items=max_items)


DEFAULT_REFRESHER = IndexRefresher(DEFAULT_SCOPE_LOCKS, _run_refresh_batch)


def _refresh_project_for_read(
    store: MemoryStore, *, cwd: Path | str | None, environ: Mapping[str, str] | None
) -> dict[str, Any] | None:
    """Refresh inline within budget; hand the rest to the background worker.

    Returns the ``index_refresh`` status while work is pending, else None.
    While a background job runs for the project, a read does no refresh of
    its own and only reports the job.
    """

    project_id = store.project.project_id
    if DEFAULT_REFRESHER.is_active(project_id):
        return DEFAULT_REFRESHER.status(project_id)
    progress = refresh_project_batch(
        store,
        max_files=_inline_refresh_budget(environ, ENV_INLINE_REFRESH_FILES, INLINE_REFRESH_FILES),
        max_items=_inline_refresh_budget(environ, ENV_INLINE_REFRESH_ITEMS, INLINE_REFRESH_ITEMS),
    )
    if not progress.pending:
        return None
    DEFAULT_REFRESHER.schedule(
        project_id,
        cwd=str(cwd) if cwd is not None else None,
        environ=environ,
        progress=progress,
    )
    return DEFAULT_REFRESHER.status(project_id) or {
        "state": "refreshing",
        "pending_files": progress.remaining_files,
        "pending_items": progress.remaining_items,
    }


def _refresh_project_markdown_if_stale(store: MemoryStore) -> None:
    freshness = assess_project_index_freshness(store, cwd=store.project.project_root)
    if not freshness["needs_reindex"]:
        return

    try:
        _, sync_plan = index_paths_with_sync_plan(
            store,
            mode="incremental",
            cwd=store.project.project_root,
        )
    except FileNotFoundError:
        return
    _apply_project_index_sync_plan(store, sync_plan)


def _refresh_project_indexes_if_needed(store: MemoryStore) -> None:
    refresh_project_batch(store, max_files=None, max_items=None)


def _refresh_global_retrieval_if_needed(store: MemoryStore) -> None:
    if _global_retrieval_requires_rebuild(store):
        _rebuild_scope_index_for_format_change(store, GLOBAL_SCOPE)

    index = RetrievalIndex(store)
    try:
        _repair_global_retrieval_if_needed(store, index)
    except Exception as exc:
        _rebuild_scope_index_after_error(index, GLOBAL_SCOPE, exc)


def _apply_project_index_sync_plan(
    store: MemoryStore, sync_plan: Mapping[str, Any], *, bounded: bool = False
) -> None:
    """Mirror one index run's block changes.

    ``bounded`` (a budgeted refresh) never falls back to a full sync of an
    empty mirror and skips the repair: the caller runs a budgeted repair.
    """
    index = RetrievalIndex(store)
    delete_block_ids = [str(item_id) for item_id in sync_plan.get("delete_block_ids", [])]

    try:
        if not bounded and index.count_rows(PROJECT_SCOPE) == 0:
            if store.has_markdown_blocks() or store.list_notes(PROJECT_SCOPE) or store.list_world_elements():
                _full_project_sync(store, index)
            return

        if delete_block_ids:
            index.delete_items(PROJECT_SCOPE, delete_block_ids)
        # The changed blocks are in the manifests' pending lists; a bounded
        # caller mirrors them within its budget.
        if not bounded:
            _mirror_pending_blocks(store, index, max_items=None)
            _repair_project_retrieval_if_needed(store, index)
    except Exception as exc:
        _rebuild_scope_index_after_error(index, PROJECT_SCOPE, exc)


def _sync_project_note_change(store: MemoryStore, note_id: str) -> None:
    index = RetrievalIndex(store)
    try:
        if index.count_rows(PROJECT_SCOPE) == 0:
            index.sync_project()
            return
        index.sync_project_notes([note_id])
        _repair_project_retrieval_if_needed(store, index)
    except Exception as exc:
        _rebuild_scope_index_after_error(index, PROJECT_SCOPE, exc)


def _sync_world_change(store: MemoryStore, element_ids: Sequence[str]) -> None:
    """Mirror changed world elements; the repair drops the rows of those that were retired."""
    index = RetrievalIndex(store)
    try:
        if index.count_rows(PROJECT_SCOPE) == 0:
            index.sync_project()
            return
        index.sync_project_world(element_ids)
        _repair_project_retrieval_if_needed(store, index)
    except Exception as exc:
        _rebuild_scope_index_after_error(index, PROJECT_SCOPE, exc)


def _sync_global_note_change(store: MemoryStore, note_id: str) -> None:
    index = RetrievalIndex(store)
    try:
        if index.count_rows(GLOBAL_SCOPE) == 0:
            index.sync_global()
            return
        index.sync_global_notes([note_id])
        _repair_global_retrieval_if_needed(store, index)
    except Exception as exc:
        _rebuild_scope_index_after_error(index, GLOBAL_SCOPE, exc)


def _remove_retrieval_note(store: MemoryStore, scope: str, note_id: str) -> None:
    index = RetrievalIndex(store)
    try:
        index.delete_items(scope, [note_id])
        if scope == PROJECT_SCOPE:
            _repair_project_retrieval_if_needed(store, index)
        else:
            _repair_global_retrieval_if_needed(store, index)
    except Exception as exc:
        _rebuild_scope_index_after_error(index, scope, exc)


def _rebuild_scope_index_after_error(index: RetrievalIndex, scope: str, exc: BaseException) -> None:
    """Log and full-rebuild a retrieval scope after an incremental update failed.

    The incremental Lance merge/delete paths can fail under spill pressure; we
    rebuild the derived mirror rather than surface an indexing error to the
    caller. Logging keeps that expensive fallback from being silent (audit M2/M4).
    """
    print(
        f"[tqmemory] incremental {scope} index update failed "
        f"({type(exc).__name__}: {exc}); full re-sync",
        file=sys.stderr,
    )
    if scope == GLOBAL_SCOPE:
        index.sync_global()
    else:
        _full_project_sync(index.store, index)


def _rebuild_scope_index_for_format_change(store: MemoryStore, scope: str) -> None:
    """Full re-embed when a scope's retrieval manifest is missing or its
    format_version changed (the lazy post-upgrade rebuild).

    Logged so the first search in a project that was dormant during an upgrade
    is not a silent multi-minute re-embed (audit M4 / Logic-Analysis note).
    """
    print(
        f"[tqmemory] {scope} retrieval index out of date "
        f"(missing/changed format_version); full re-embed",
        file=sys.stderr,
    )
    index = RetrievalIndex(store)
    if scope == GLOBAL_SCOPE:
        index.sync_global()
    else:
        _full_project_sync(store, index)


def _full_project_sync(store: MemoryStore, index: RetrievalIndex) -> None:
    """Mirror the whole project, then clear what ingestion left pending."""
    index.sync_project()
    for manifest in store.list_markdown_file_manifests():
        if manifest.get("mirror_pending_block_ids"):
            store.write_markdown_file_manifest({**manifest, "mirror_pending_block_ids": []})


def _mirror_pending_blocks(
    store: MemoryStore, index: RetrievalIndex, *, max_items: int | None
) -> tuple[int, set[str]]:
    """Mirror the blocks ingestion recorded as pending, at most ``max_items``.

    Each manifest is rewritten with what is still pending once its batch is
    in the mirror, so a run that dies midway resumes where it stopped and a
    huge file is split across batches. Returns how many rows were embedded
    and the block ids still pending.
    """
    embedded = 0
    still_pending: set[str] = set()
    for manifest in store.list_markdown_file_manifests():
        pending = [str(block_id) for block_id in manifest.get("mirror_pending_block_ids", [])]
        if not pending:
            continue
        room = len(pending) if max_items is None else max(max_items - embedded, 0)
        batch, rest = pending[:room], pending[room:]
        if batch:
            index.sync_project_blocks(batch)
            embedded += len(batch)
            store.write_markdown_file_manifest({**manifest, "mirror_pending_block_ids": rest})
        still_pending.update(rest)
    return embedded, still_pending


def _repair_project_retrieval_if_needed(
    store: MemoryStore,
    index: RetrievalIndex,
    *,
    max_items: int | None = None,
    skip_block_ids: set[str] | frozenset[str] = frozenset(),
) -> int:
    """Reconcile the project index against the store, cheaply.

    The old contract here was ``count != expected -> sync_project()``, i.e. a
    full O(corpus) re-embed under the dispatch lock on any drift (audit M4).
    Instead, diff the id sets: delete stale rows and re-embed ONLY the missing
    ones. Cheaper, and strictly more correct — it also catches the case where
    the count happens to match but the membership differs.

    Notes and world elements are additionally compared by ``updated_at``: an on-disk edit to an
    existing note_id leaves the id set unchanged but the mirror row stale
    (embedded from the pre-edit text). Blocks skip this — markdown content
    changes are already caught by the checksum-based staleness path.

    ``max_items`` bounds how many rows are embedded (notes first, then
    blocks); stale rows are always deleted. Blocks in ``skip_block_ids`` are
    still pending from ingestion and counted there instead. Returns how many
    missing or edited rows are left for a later call.
    """
    notes = store.list_notes(PROJECT_SCOPE)
    expected_note_ids = {str(note["note_id"]) for note in notes}
    expected_block_ids = set(store.list_markdown_block_ids())
    world_updated = {str(element["id"]): str(element["updated_at"]) for element in store.list_world_elements()}
    expected_ids = expected_note_ids | expected_block_ids | set(world_updated)
    mirror_updated = index.existing_item_updated_at(PROJECT_SCOPE)
    existing_ids = set(mirror_updated)
    changed_notes = {
        str(note["note_id"])
        for note in notes
        if str(note["note_id"]) in existing_ids
        and str(note.get("updated_at") or "") != mirror_updated[str(note["note_id"])]
    }
    missing_world = sorted(
        element_id for element_id, updated_at in world_updated.items() if mirror_updated.get(element_id) != updated_at
    )
    if existing_ids == expected_ids and not changed_notes and not missing_world:
        return 0

    stale_ids = existing_ids - expected_ids
    missing_notes = sorted((expected_note_ids - existing_ids) | changed_notes)
    missing_blocks = sorted(expected_block_ids - existing_ids - skip_block_ids)
    if not (stale_ids or missing_notes or missing_blocks or missing_world):
        return 0
    print(
        f"[tqmemory] project retrieval drift (have {len(existing_ids)}, expected "
        f"{len(expected_ids)}); reconciling by id "
        f"+{len(missing_notes) + len(missing_blocks) + len(missing_world)}/-{len(stale_ids)}"
        + (f" (~{len(changed_notes)} edited)" if changed_notes else ""),
        file=sys.stderr,
    )
    if stale_ids:
        index.delete_items(PROJECT_SCOPE, sorted(stale_ids))
    if missing_world:
        # Few and small, and a brief depends on them: always mirrored, outside the item budget.
        index.sync_project_world(missing_world)
    pending = len(missing_notes) + len(missing_blocks)
    if max_items is not None:
        missing_notes = missing_notes[:max_items]
        missing_blocks = missing_blocks[: max(max_items - len(missing_notes), 0)]
    if missing_notes:
        index.sync_project_notes(missing_notes)
    if missing_blocks:
        index.sync_project_blocks(missing_blocks)
    return pending - len(missing_notes) - len(missing_blocks)


def _repair_global_retrieval_if_needed(store: MemoryStore, index: RetrievalIndex) -> None:
    """Reconcile the global index against the store (see project variant)."""
    notes = store.list_notes(GLOBAL_SCOPE)
    expected_ids = {str(note["note_id"]) for note in notes}
    mirror_updated = index.existing_item_updated_at(GLOBAL_SCOPE)
    existing_ids = set(mirror_updated)
    changed_ids = {
        str(note["note_id"])
        for note in notes
        if str(note["note_id"]) in existing_ids
        and str(note.get("updated_at") or "") != mirror_updated[str(note["note_id"])]
    }
    if existing_ids == expected_ids and not changed_ids:
        return

    stale_ids = existing_ids - expected_ids
    missing_ids = (expected_ids - existing_ids) | changed_ids
    print(
        f"[tqmemory] global retrieval drift (have {len(existing_ids)}, expected "
        f"{len(expected_ids)}); reconciling by id "
        f"+{len(missing_ids)}/-{len(stale_ids)}"
        + (f" (~{len(changed_ids)} edited)" if changed_ids else ""),
        file=sys.stderr,
    )
    if stale_ids:
        index.delete_items(GLOBAL_SCOPE, sorted(stale_ids))
    if missing_ids:
        index.sync_global_notes(sorted(missing_ids))


def _project_retrieval_requires_rebuild(store: MemoryStore) -> bool:
    has_project_content = (
        store.has_markdown_blocks() or bool(store.list_notes(PROJECT_SCOPE)) or bool(store.list_world_elements())
    )
    if not has_project_content:
        return False
    manifest = store.read_project_retrieval_manifest()
    return manifest is None or int(manifest.get("format_version", 0)) != RETRIEVAL_FORMAT_VERSION


def _global_retrieval_requires_rebuild(store: MemoryStore) -> bool:
    if not store.list_notes(GLOBAL_SCOPE):
        return False
    manifest = store.read_global_retrieval_manifest()
    return manifest is None or int(manifest.get("format_version", 0)) != RETRIEVAL_FORMAT_VERSION
