"""Canonical storage of the world model: elements, their versions, and episodes.

Layout under ``<storage_root>/projects/<project_id>/world/``::

    manifest.json                  format version of the subsystem
    index.json                     state of every element: THE commit point
    elements/<id>/v<N>.json        content of one version, never edited in place
    code/<id>/v<N>.py, .tests.json procedure code and its tests
    runs/<id>.json                 masked output of the latest run of a procedure
    episodes/<episode_id>.json     one task: evidence, not knowledge
    sessions/<session_id>.json     per-session counters of the learning loop
    note_offers.json               how often earlier notes were offered for distillation
    queue.json                     derived: open episodes and those awaiting learning

A batch writes its new version files first and then replaces ``index.json``
once. A crash before that leaves the previous state, with unreferenced files
that the next write replaces; so a batch applies completely or not at all.
Every read-modify-write runs under ``lock()``, which other processes respect.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from ..file_lock import DEFAULT_LOCK_TIMEOUT_SECONDS, exclusive_file_lock, when_free
from ..identity import _ensure_safe_id
from .schema import (
    CONTENT_FIELDS,
    EPISODE_RETENTION_DAYS,
    ERR_MODEL_DAMAGED,
    ERR_NOT_FOUND,
    LEARN_ROUTINE,
    LEARN_URGENT,
    OPTIONAL_DEFAULTS,
    RETIRED,
    WORLD_FORMAT_VERSION,
    WorldError,
    element_id_for,
    normalize_key,
    normalize_kind,
)

if TYPE_CHECKING:
    from ..store import MemoryStore

HISTORY_LIMIT = 100
_ENTRY_FIELDS = frozenset(
    {"kind", "key", "title", "version", "status", "evidence", "task_types", "confirmations", "contradictions",
     "last_confirmed_at", "created_at", "updated_at"}
)


def now() -> datetime:
    return datetime.now(UTC)


def stamp(moment: datetime | None = None) -> str:
    return (moment or now()).isoformat(timespec="microseconds")


def parse_stamp(value: Any) -> datetime:
    """A stored timestamp; an unreadable one counts as very old."""

    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def new_episode_id() -> str:
    return f"ep-{uuid4().hex[:12]}"


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    from ..store import _write_json_atomic

    _write_json_atomic(path, payload)


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", encoding="utf-8", newline="", dir=path.parent, delete=False) as handle:
        handle.write(text)
    try:
        when_free(lambda: os.replace(handle.name, path))
    finally:
        Path(handle.name).unlink(missing_ok=True)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(when_free(lambda: path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return None
    if not isinstance(data, dict):
        raise ValueError(f"{path} does not hold a JSON object")  # noqa: TRY004
    return data


class WorldStore:
    """File access for one project's world model. The rules of the model live in ``ops`` and ``episodes``."""

    def __init__(self, memory: MemoryStore, project_id: str | None = None) -> None:
        self.memory = memory
        self.root = memory.project_dir(project_id) / "world"

    # ----- layout -----

    @property
    def index_path(self) -> Path:
        return self.root / "index.json"

    @property
    def manifest_path(self) -> Path:
        return self.memory.world_manifest_path(self.root.parent.name)

    @property
    def queue_path(self) -> Path:
        return self.root / "queue.json"

    def version_path(self, element_id: str, version: int) -> Path:
        return self.root / "elements" / _ensure_safe_id(element_id, field="element id") / f"v{int(version)}.json"

    def code_path(self, element_id: str, version: int) -> Path:
        return self.root / "code" / _ensure_safe_id(element_id, field="element id") / f"v{int(version)}.py"

    def tests_path(self, element_id: str, version: int) -> Path:
        return self.code_path(element_id, version).with_suffix(".tests.json")

    def episode_path(self, episode_id: str) -> Path:
        return self.root / "episodes" / f"{_ensure_safe_id(episode_id, field='episode_id')}.json"

    def session_path(self, session_id: str) -> Path:
        return self.root / "sessions" / f"{_ensure_safe_id(session_id, field='session id')}.json"

    def exists(self) -> bool:
        """Whether the project has any element. A damaged model exists: nobody may mistake it for an empty one."""

        try:
            return bool(self.read_index())
        except WorldError:
            return True

    @contextmanager
    def lock(self, timeout: float = DEFAULT_LOCK_TIMEOUT_SECONDS) -> Iterator[None]:
        """Serialize writers across processes. Not reentrant."""

        with exclusive_file_lock(self.root / ".lock", timeout=timeout):
            if not self.manifest_path.exists():
                # The project may have no notes yet; its bucket still needs a manifest to be listed and reconciled.
                if self.memory.read_project_manifest() is None:
                    self.memory.write_project_manifest()
                # An empty index first: from here on a missing one means it was lost, not that nothing was learned.
                if not self.index_path.exists():
                    self.commit_index({})
                _write_json(self.manifest_path, {"format_version": WORLD_FORMAT_VERSION, "updated_at": stamp()})
            yield

    # ----- elements -----

    def read_index(self) -> dict[str, dict[str, Any]]:
        """State of every element by id. A damaged index raises: treating it as empty would erase the model."""

        try:
            data = _read_json(self.index_path)
        except ValueError as exc:
            raise self._damaged(str(exc)) from None
        if data is None:
            if self.manifest_path.exists():
                raise self._damaged("the file is missing")
            return {}
        elements = data.get("elements")
        if not isinstance(elements, dict):
            raise self._damaged("no element table")
        for element_id, entry in elements.items():
            if not isinstance(entry, dict) or not entry.keys() >= _ENTRY_FIELDS:
                raise self._damaged(f"the entry {element_id} is incomplete")
        return elements

    def _damaged(self, detail: str) -> WorldError:
        return WorldError(
            ERR_MODEL_DAMAGED, f"the world model index cannot be read: {detail}",
            f"Nothing was changed. Tell the user: restore {self.index_path} from a backup or "
            "`turbo-memory-mcp migrate --list-snapshots`; the element versions beside it are intact.",
        )

    def commit_index(self, elements: Mapping[str, Mapping[str, Any]]) -> None:
        _write_json(self.index_path, {"elements": dict(elements), "updated_at": stamp()})

    def write_version(self, record: Mapping[str, Any]) -> None:
        _write_json(self.version_path(str(record["id"]), int(record["version"])), record)

    def read_version(self, element_id: str, version: int) -> dict[str, Any]:
        try:
            record = _read_json(self.version_path(element_id, version))
        except OSError:
            record = None  # an absurd version number makes an impossible file name
        except ValueError as exc:
            raise WorldError(
                ERR_MODEL_DAMAGED, f"version {version} of {element_id} cannot be read: {exc}",
                f"Tell the user: restore {self.version_path(element_id, version)} from a backup, or retire the element and create it anew.",
            ) from None
        if record is None:
            raise WorldError(
                ERR_NOT_FOUND, f"{element_id} has no version {version}", "Call get_world_element without a version."
            )
        kind, content = str(record.get("kind")), record.get("content")
        fields = CONTENT_FIELDS.get(kind, {})
        # A field added later has its default in versions written before it existed.
        content = {**OPTIONAL_DEFAULTS.get(kind, {}), **content} if isinstance(content, dict) else {}
        if not fields or record.get("version") != version or not content.keys() >= fields.keys():
            raise WorldError(
                ERR_MODEL_DAMAGED, f"version {version} of {element_id} is incomplete",
                f"Tell the user: restore {self.version_path(element_id, version)} from a backup, or retire the element and create it anew.",
            )
        return {**record, "content": content}

    def current_content(self, elements: Mapping[str, Mapping[str, Any]], element_id: str) -> dict[str, Any]:
        return self.read_version(element_id, int(elements[element_id]["version"]))["content"]

    def resolve(self, elements: Mapping[str, Mapping[str, Any]], ref: str, *, prefer: str = "") -> str:
        """An element id from an id or a key. If several kinds use the key, ``prefer`` and then active ones win."""

        text = str(ref or "").strip().removeprefix("world://")
        if text in elements:
            return text
        matches = [element_id for element_id, entry in elements.items() if entry["key"] == text.lower()]
        for wanted in (
            [item for item in matches if elements[item]["kind"] == prefer],
            matches,
            [item for item in matches if elements[item]["status"] != RETIRED],
        ):
            if len(wanted) == 1:
                return wanted[0]
        if matches:
            raise WorldError(
                ERR_NOT_FOUND, f"key {text!r} is used by several kinds", f"Pass one of the ids: {', '.join(matches)}."
            )
        raise WorldError(
            ERR_NOT_FOUND, f"no world element {text[:120]!r}", "Find it with semantic_search(source_filter='world')."
        )

    def lookup(self, elements: Mapping[str, Mapping[str, Any]], ref: Mapping[str, Any]) -> str:
        """The element an operation names, by ``id`` or by ``kind`` + ``key``."""

        if ref.get("id"):
            return self.resolve(elements, str(ref["id"]))
        if ref.get("kind") and ref.get("key"):
            element_id = element_id_for(normalize_kind(ref["kind"]), normalize_key(ref["key"]))
            if element_id in elements:
                return element_id
            raise WorldError(ERR_NOT_FOUND, f"no {ref['kind']} with key {ref['key']!r}", "Use create for a new element.")
        return self.resolve(elements, str(ref.get("key") or ""))

    def element(self, element_id: str, entry: Mapping[str, Any], version: int | None = None) -> dict[str, Any]:
        """State and content of an element in one record; an older version carries its own content."""

        current = int(entry["version"])
        if version is not None and version > current:
            # A crash before the commit can leave such a file; it was never part of the model.
            raise WorldError(ERR_NOT_FOUND, f"{element_id} has no version {version}", f"The latest is {current}.")
        record = self.read_version(element_id, current if version is None else version)
        return {
            **{name: value for name, value in entry.items() if name != "history"},
            "id": element_id, "version": record["version"], "content": record["content"],
        }

    def active_elements(self) -> list[dict[str, Any]]:
        """Every element that is not retired, with its content. An unreadable version is skipped, not fatal."""

        records = []
        for element_id, entry in self.read_index().items():
            if entry["status"] == RETIRED:
                continue
            try:
                records.append(self.element(element_id, entry))
            except WorldError:
                continue
        return records

    # ----- procedure files -----

    def write_procedure_files(self, element_id: str, version: int, code: str, tests: list[dict[str, Any]]) -> None:
        _write_text(self.code_path(element_id, version), code)
        _write_text(self.tests_path(element_id, version), canonical_json(tests))

    def write_run_log(self, element_id: str, log: Mapping[str, Any]) -> None:
        """Keep the output of the latest run only; it was masked and cut before it got here."""

        _write_json(self.root / "runs" / f"{_ensure_safe_id(element_id, field='element id')}.json", log)

    def read_code(self, element_id: str, version: int) -> bytes:
        return self._read_procedure_file(self.code_path(element_id, version))

    def read_tests(self, element_id: str, version: int) -> bytes:
        return self._read_procedure_file(self.tests_path(element_id, version))

    @staticmethod
    def _read_procedure_file(path: Path) -> bytes:
        try:
            return path.read_bytes()
        except OSError as exc:
            raise WorldError(
                ERR_MODEL_DAMAGED, f"{path.name} of a procedure cannot be read ({type(exc).__name__})",
                f"Restore {path} from a backup, or save the procedure again.",
            ) from None

    # ----- episodes -----

    def read_episode(self, episode_id: str) -> dict[str, Any]:
        try:
            episode = _read_json(self.episode_path(episode_id))
        except (OSError, ValueError) as exc:
            raise WorldError(
                ERR_NOT_FOUND, f"episode {episode_id[:80]!r} cannot be read ({type(exc).__name__})", "Start a new task."
            ) from None
        if episode is None:
            raise WorldError(ERR_NOT_FOUND, f"no episode {episode_id!r}", "Use the episode_id that start_task returned.")
        return episode

    def write_episode(self, episode: Mapping[str, Any]) -> None:
        _write_json(self.episode_path(str(episode["id"])), episode)

    def list_episodes(self) -> list[dict[str, Any]]:
        """All readable episodes, oldest first."""

        episodes = []
        for path in (self.root / "episodes").glob("*.json"):
            try:
                episode = _read_json(path)
            except (OSError, ValueError):
                continue
            if episode is not None:
                episodes.append(episode)
        return sorted(episodes, key=lambda episode: (str(episode["started_at"]), str(episode["id"])))

    # ----- sessions and the derived queue -----

    def read_session(self, session_id: str) -> dict[str, Any]:
        try:
            session = _read_json(self.session_path(session_id))
        except ValueError:
            session = None
        return session or {
            "id": session_id, "client": None, "started_at": stamp(), "calls": 0, "episodes": 0, "learned": 0,
            "due_at_call": None, "stop_asked": [], "given": {}, "open_episode": None,
        }

    def write_session(self, session: Mapping[str, Any]) -> None:
        _write_json(self.session_path(str(session["id"])), session)

    def list_sessions(self) -> list[dict[str, Any]]:
        sessions = []
        for path in (self.root / "sessions").glob("*.json"):
            try:
                session = _read_json(path)
            except (OSError, ValueError):
                continue
            if session is not None:
                sessions.append(session)
        return sessions

    def read_queue(self) -> dict[str, dict[str, Any]]:
        """``open``: last activity by episode id. ``pending``: learning state and close time by episode id."""

        try:
            queue = _read_json(self.queue_path)
        except ValueError:
            queue = None
        if queue is not None and isinstance(queue.get("open"), dict) and isinstance(queue.get("pending"), dict):
            return {"open": queue["open"], "pending": queue["pending"]}
        rebuilt: dict[str, dict[str, Any]] = {"open": {}, "pending": {}}
        for episode in self.list_episodes():
            enqueue(rebuilt, episode)
        return rebuilt

    def write_queue(self, queue: Mapping[str, Any]) -> None:
        _write_json(self.queue_path, {"open": queue["open"], "pending": queue["pending"]})

    def read_note_offers(self) -> dict[str, dict[str, Any]]:
        """How often each earlier note was offered for distillation. Losing it only repeats an offer."""

        try:
            offers = _read_json(self.root / "note_offers.json")
        except (OSError, ValueError):
            offers = None
        return offers or {}

    def write_note_offers(self, offers: Mapping[str, Any]) -> None:
        _write_json(self.root / "note_offers.json", offers)

    def purge_expired(self) -> int:
        """Delete closed episodes past retention unless an element cites them, and old sessions. Caller holds the lock."""

        cutoff = now() - timedelta(days=EPISODE_RETENTION_DAYS)
        cited = {
            ref.removeprefix("episode:")
            for entry in self.read_index().values() for ref in entry["evidence"] if ref.startswith("episode:")
        }
        removed = 0
        for episode in self.list_episodes():
            if episode["status"] == "closed" and episode["id"] not in cited and parse_stamp(episode["closed_at"]) < cutoff:
                self.episode_path(str(episode["id"])).unlink(missing_ok=True)
                removed += 1
        # Rebuilding the queue also finds episodes that a crash left open but unlisted. Only the queue
        # knows of calls that did not touch an episode's own file, so its activity times are kept.
        active = self.read_queue()["open"]
        self.queue_path.unlink(missing_ok=True)
        queue = self.read_queue()
        for episode_id, last in active.items():
            if episode_id in queue["open"]:
                queue["open"][episode_id] = max(last, queue["open"][episode_id])
        self.write_queue(queue)
        for session in self.list_sessions():
            if parse_stamp(session.get("last_call_at") or session["started_at"]) < cutoff:
                self.session_path(str(session["id"])).unlink(missing_ok=True)
        return removed


def enqueue(queue: dict[str, dict[str, Any]], episode: Mapping[str, Any]) -> None:
    """Put one episode where its state says it belongs in the derived queue."""

    episode_id = str(episode["id"])
    queue["open"].pop(episode_id, None)
    queue["pending"].pop(episode_id, None)
    if episode["status"] == "open":
        queue["open"][episode_id] = episode["last_activity_at"]
    elif episode["learning"] in {LEARN_URGENT, LEARN_ROUTINE}:
        queue["pending"][episode_id] = {"state": episode["learning"], "closed_at": episode["closed_at"]}


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def list_world_records(memory: MemoryStore, project_id: str | None = None) -> list[dict[str, Any]]:
    """Searchable world elements of the project; empty without a world model or when its index is damaged."""

    world = WorldStore(memory, project_id)
    if not world.exists():
        return []
    try:
        return world.active_elements()
    except WorldError:
        return []
