from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from turbo_memory_mcp.index_sync import _repair_global_retrieval_if_needed, _repair_project_retrieval_if_needed
from turbo_memory_mcp.retrieval_index import RetrievalIndex
from turbo_memory_mcp.server import build_runtime_context, index_paths_impl, semantic_search_impl
from turbo_memory_mcp.store import GLOBAL_SCOPE, PROJECT_SCOPE, MemoryStore

_STAMP = "2026-01-01T00:00:00Z"


class _FakeIndex:
    """Records how a repair call touched the index.

    Exposes both the OLD api (count_rows/sync_project/sync_global) and the
    NEW diff api (existing_item_ids/existing_item_updated_at/delete_items/
    sync_*_notes/sync_project_blocks) so a repair written against either
    contract executes without AttributeError and the assertions — not a
    crash — decide pass/fail.
    """

    def __init__(
        self,
        *,
        project: set[str] | None = None,
        global_: set[str] | None = None,
        updated_at: dict[str, str] | None = None,
    ) -> None:
        self._existing = {PROJECT_SCOPE: set(project or set()), GLOBAL_SCOPE: set(global_ or set())}
        self._updated_at = dict(updated_at or {})
        self.full_resyncs = 0
        self.deleted: list[str] = []
        self.note_upserts: list[str] = []
        self.block_upserts: list[str] = []

    # --- old contract ---
    def count_rows(self, scope: str) -> int:
        return len(self._existing[scope])

    def sync_project(self) -> None:
        self.full_resyncs += 1

    def sync_global(self) -> None:
        self.full_resyncs += 1

    # --- new diff contract ---
    def existing_item_ids(self, scope: str) -> set[str]:
        return set(self._existing[scope])

    def existing_item_updated_at(self, scope: str) -> dict[str, str]:
        return {item_id: self._updated_at.get(item_id, _STAMP) for item_id in self._existing[scope]}

    def delete_items(self, scope: str, item_ids: Any) -> None:
        self.deleted.extend(str(i) for i in item_ids)

    def sync_project_notes(self, note_ids: Any) -> None:
        self.note_upserts.extend(str(i) for i in note_ids)

    def sync_global_notes(self, note_ids: Any) -> None:
        self.note_upserts.extend(str(i) for i in note_ids)

    def sync_project_blocks(self, block_ids: Any) -> None:
        self.block_upserts.extend(str(i) for i in block_ids)


class _FakeStore:
    def __init__(self, *, note_ids: list[str], block_ids: list[str], scope: str = PROJECT_SCOPE) -> None:
        self._note_ids = note_ids
        self._block_ids = block_ids
        self._scope = scope

    def list_notes(self, scope: str, *_a: Any, **_k: Any) -> list[dict[str, Any]]:
        if scope != self._scope:
            return []
        return [
            {"note_id": nid, "note_status": "active", "updated_at": _STAMP}
            for nid in self._note_ids
        ]

    def list_markdown_blocks(self, *_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return [{"block_id": bid} for bid in self._block_ids]

    def list_world_elements(self) -> list[dict[str, str]]:
        return []

    def list_markdown_block_ids(self, *_a: Any, **_k: Any) -> list[str]:
        return sorted(self._block_ids)


def test_repair_project_reconciles_missing_id_without_full_resync(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # expected {n1,n2,n3,b1,b2}; index is missing n3 -> drift by one row.
    store = _FakeStore(note_ids=["n1", "n2", "n3"], block_ids=["b1", "b2"])
    index = _FakeIndex(project={"n1", "n2", "b1", "b2"})

    _repair_project_retrieval_if_needed(store, index)

    assert index.full_resyncs == 0, "repair must not re-embed the whole corpus for a 1-row drift"
    assert index.note_upserts == ["n3"]
    assert index.block_upserts == []
    assert index.deleted == []
    err = capsys.readouterr().err
    assert "project retrieval drift" in err
    assert "reconciling by id" in err


def test_repair_project_detects_stale_id_even_when_count_matches() -> None:
    # expected {n1,n2,n3,b1,b2} (5); index has a stale 'ghost' instead of n3 (also 5).
    # Count-only repair is blind here; a correct repair reconciles by id.
    store = _FakeStore(note_ids=["n1", "n2", "n3"], block_ids=["b1", "b2"])
    index = _FakeIndex(project={"n1", "n2", "b1", "b2", "ghost"})

    _repair_project_retrieval_if_needed(store, index)

    assert index.full_resyncs == 0
    assert index.deleted == ["ghost"]
    assert index.note_upserts == ["n3"]


def test_repair_project_is_a_noop_when_ids_match() -> None:
    store = _FakeStore(note_ids=["n1", "n2"], block_ids=["b1"])
    index = _FakeIndex(project={"n1", "n2", "b1"})

    _repair_project_retrieval_if_needed(store, index)

    assert index.full_resyncs == 0
    assert index.deleted == []
    assert index.note_upserts == []
    assert index.block_upserts == []


def test_repair_global_reconciles_by_id_without_full_resync() -> None:
    store = _FakeStore(note_ids=["g1", "g2", "g3"], block_ids=[], scope=GLOBAL_SCOPE)
    index = _FakeIndex(global_={"g1", "stale"})

    _repair_global_retrieval_if_needed(store, index)

    assert index.full_resyncs == 0
    assert index.deleted == ["stale"]
    assert sorted(index.note_upserts) == ["g2", "g3"]


def test_repair_project_reembeds_note_whose_updated_at_drifted() -> None:
    # Same id set, but n2's mirror row carries an older updated_at (on-disk
    # edit). A by-id-only repair is blind here; the row must be re-embedded.
    store = _FakeStore(note_ids=["n1", "n2"], block_ids=[])
    index = _FakeIndex(project={"n1", "n2"}, updated_at={"n2": "2025-12-01T00:00:00Z"})

    _repair_project_retrieval_if_needed(store, index)

    assert index.full_resyncs == 0
    assert index.deleted == []
    assert index.note_upserts == ["n2"]
    assert index.block_upserts == []


def test_repair_global_reembeds_note_whose_updated_at_drifted() -> None:
    store = _FakeStore(note_ids=["g1"], block_ids=[], scope=GLOBAL_SCOPE)
    index = _FakeIndex(global_={"g1"}, updated_at={"g1": "2025-12-01T00:00:00Z"})

    _repair_global_retrieval_if_needed(store, index)

    assert index.full_resyncs == 0
    assert index.deleted == []
    assert index.note_upserts == ["g1"]


# --- per-search cost (2026-10-17) ---
# _project_retrieval_requires_rebuild read every block JSON to evaluate a bool
# and the drift repair read them all again for their ids: two full reads per
# search, about 4 s each at 40k blocks.


def _search_env(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    project_root = tmp_path / "repo"
    docs = project_root / "docs"
    docs.mkdir(parents=True)
    for index in range(5):
        (docs / f"doc-{index}.md").write_text(f"# Doc {index}\n\nBody about topic {index}.", encoding="utf-8")
    env = {
        "TQMEMORY_HOME": str(tmp_path / "memory-home"),
        "TQMEMORY_PROJECT_ROOT": str(project_root),
        "TQMEMORY_PROJECT_ID": "project-alpha",
        "TQMEMORY_PROJECT_NAME": "Alpha Project",
    }
    index_paths_impl(paths=[str(docs)], mode="full", cwd=project_root, environ=env)
    semantic_search_impl("topic", cwd=project_root, environ=env)
    return project_root, env


def test_search_on_unchanged_project_reads_no_block_files(tmp_path: Path) -> None:
    project_root, env = _search_env(tmp_path)
    real_load = MemoryStore._iter_json_records_skipping_corrupt
    labels: list[str] = []

    def spy(self: MemoryStore, directory: Path, *, label: str) -> Iterator[dict[str, Any]]:
        labels.append(label)
        return real_load(self, directory, label=label)

    with patch.object(MemoryStore, "_iter_json_records_skipping_corrupt", autospec=True, side_effect=spy):
        payload = semantic_search_impl("topic", cwd=project_root, environ=env)

    assert payload["status"] == "ok"
    assert labels.count("markdown block") == 0


def test_corrupt_block_file_does_not_trigger_full_rebuild(tmp_path: Path) -> None:
    """A block id that exists on disk but cannot be read must be skipped, not
    turned into a full re-sync on every search."""
    project_root, env = _search_env(tmp_path)
    _, store = build_runtime_context(cwd=project_root, environ=env)
    victim = store.list_markdown_block_ids()[0]
    store.project_markdown_block_path(victim).write_text("{", encoding="utf-8")
    RetrievalIndex(store).delete_items(PROJECT_SCOPE, [victim])

    with patch.object(RetrievalIndex, "sync_project", side_effect=AssertionError("full re-sync")):
        payload = semantic_search_impl("topic", cwd=project_root, environ=env)

    assert payload["status"] == "ok"


def test_mirror_timestamps_are_read_without_vectors(tmp_path: Path) -> None:
    """existing_item_updated_at runs on every search; reading the whole table
    pulled every 384-float vector into memory just to compare ids."""
    project_root, env = _search_env(tmp_path)
    _, store = build_runtime_context(cwd=project_root, environ=env)
    index = RetrievalIndex(store)
    expected = index.existing_item_updated_at(PROJECT_SCOPE)

    from lancedb.table import LanceTable

    with patch.object(LanceTable, "to_arrow", side_effect=AssertionError("full table read")):
        stamps = index.existing_item_updated_at(PROJECT_SCOPE)

    assert stamps == expected
    assert set(stamps) == set(store.list_markdown_block_ids())


def test_repair_embeds_at_most_the_item_budget() -> None:
    store = _FakeStore(note_ids=[f"n{index:02d}" for index in range(30)], block_ids=["b1", "b2"])
    index = _FakeIndex(project=set())

    remaining = _repair_project_retrieval_if_needed(store, index, max_items=10)  # type: ignore[arg-type]

    assert remaining == 22
    assert len(index.note_upserts) + len(index.block_upserts) == 10
    assert index.full_resyncs == 0
