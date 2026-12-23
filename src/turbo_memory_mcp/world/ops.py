"""Applying a batch of changes to the world model: all of it, or none of it."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .episodes import is_trusted, set_status
from .schema import (
    CONFIRMED,
    CONTRADICTED,
    DEGRADED,
    DRAFT,
    ERR_DUPLICATE_KEY,
    ERR_MISSING_EVIDENCE,
    ERR_NOT_FOUND,
    ERR_VERSION_CONFLICT,
    HYPOTHESIS,
    KIND_PROCEDURE,
    KIND_RULE,
    MAX_LIST_ITEMS,
    OPS,
    RETIRED,
    VERIFIED,
    WorldError,
    check_transition,
    element_id_for,
    invalid,
    normalize_key,
    normalize_kind,
    parse_evidence,
    text_field,
    title_of,
    validate_content,
)
from .store import HISTORY_LIMIT, WorldStore, stamp

_COMMON = ("op", "id", "kind", "key", "evidence", "reason")
_OP_FIELDS: dict[str, tuple[str, ...]] = {
    "create": (*_COMMON, "content"),
    "revise": (*_COMMON, "content", "expected_version", "restore_version"),
    "merge": (*_COMMON, "content", "expected_version", "sources"),
    "confirm": _COMMON,
    "contradict": _COMMON,
    "retire": _COMMON,
}


class Batch:
    """Changes staged in memory. ``commit`` writes version files, then the index once."""

    def __init__(self, world: WorldStore) -> None:
        self.world = world
        self.elements = copy.deepcopy(world.read_index())
        self.versions: list[dict[str, Any]] = []
        self.applied: list[dict[str, Any]] = []
        self.drafted: list[str] = []
        self.relations: list[tuple[str, str, str]] = []

    # ----- evidence -----

    def evidence(self, op: Mapping[str, Any], episode_ids: Sequence[str]) -> tuple[list[str], bool]:
        """Checked references for one operation, and whether they carry a human or check verdict.

        Without its own ``evidence`` an operation rests on the whole batch of
        episodes; then it is trusted only if every one of them is, because the
        server cannot tell which of them speaks for this element.
        """

        given = op.get("evidence")
        if isinstance(given, str):
            given = [given]
        if given is not None and not isinstance(given, Sequence):
            raise invalid("evidence must be a list of references")
        refs = list(given) if given else [f"episode:{episode_id}" for episode_id in episode_ids]
        if not refs:
            raise WorldError(
                ERR_MISSING_EVIDENCE, "an element needs evidence",
                "Pass episode_ids, or evidence=['episode:<id>' | 'note:<id>' | 'file:<path>'].",
            )
        if len(refs) > MAX_LIST_ITEMS:
            raise invalid(f"evidence has more than {MAX_LIST_ITEMS} references")
        verdicts: list[bool] = []
        checked: list[str] = []
        for ref in refs:
            kind, target = parse_evidence(ref)
            verdicts.append(self.check_reference(kind, target))
            checked.append(f"{kind}:{target}")
        return list(dict.fromkeys(checked)), any(verdicts) if given else all(verdicts)

    def check_reference(self, kind: str, target: str) -> bool:
        """Raise unless the reference exists; returns whether it is a trusted episode."""

        memory = self.world.memory
        try:
            if kind == "episode":
                return is_trusted(self.world.read_episode(target))
            if kind == "note":
                if not memory.project_note_path(target).exists():
                    raise FileNotFoundError(target)
                return False
            root = memory.project.project_root.resolve()
            path = (root / Path(target)).resolve()
            if not path.is_relative_to(root) or not path.is_file():
                raise FileNotFoundError(target)
        except (OSError, ValueError) as exc:
            raise WorldError(
                ERR_MISSING_EVIDENCE, f"evidence {kind}:{target[:120]} does not exist in this project",
                "Refer to an existing episode, project note or file inside the project folder.",
            ) from exc
        return False

    # ----- writing versions -----

    def put_version(
        self, kind: str, key: str, content: Mapping[str, Any], evidence: Sequence[str], *, op: str, status: str,
        reason: str = "",
    ) -> dict[str, Any]:
        """Stage the next version of an element and return its state entry."""

        element_id = element_id_for(kind, key)
        moment = stamp()
        previous = self.elements.get(element_id)
        if previous is None:
            entry: dict[str, Any] = {
                "kind": kind, "key": key, "version": 1, "status": status, "evidence": [], "task_types": [],
                "confirmations": 0, "contradictions": 0, "last_confirmed_at": None, "created_at": moment, "history": [],
            }
            version = 1
        else:
            check_transition(kind, previous["status"], status)
            entry = previous
            version = self._last_version(element_id, int(previous["version"])) + 1
        entry.update(
            version=version, status=status, title=title_of(kind, key, content), updated_at=moment,
            evidence=list(evidence) if op == "create" else list(dict.fromkeys([*entry["evidence"], *evidence])),
        )
        entry.pop("merged_into", None)
        if kind == KIND_PROCEDURE:
            entry.update(approval=None, consecutive_failures=0)
            entry.setdefault("runs", {"ok": 0, "failed": 0, "unavailable": 0})
        entry["history"] = [
            *entry["history"], {"version": version, "status": status, "at": moment, "reason": reason or op},
        ][-HISTORY_LIMIT:]
        self.elements[element_id] = entry
        self._add_task_types(entry, evidence)
        self.versions.append(
            {"id": element_id, "kind": kind, "key": key, "version": version, "content": dict(content),
             "evidence": list(evidence), "op": op, "created_at": moment}
        )
        uri = f"world://{element_id}"
        for ref in evidence:
            scheme, target = parse_evidence(ref)
            if scheme != "episode":
                self.relations.append((uri, f"{scheme}://{target}", "evidence"))
        return entry

    def _last_version(self, element_id: str, committed: int) -> int:
        staged = [record["version"] for record in self.versions if record["id"] == element_id]
        return max([committed, *staged])

    def _add_task_types(self, entry: dict[str, Any], evidence: Sequence[str]) -> None:
        for ref in evidence:
            kind, target = parse_evidence(ref)
            if kind != "episode":
                continue
            task_type = self.world.read_episode(target)["task_type"]
            if task_type and task_type not in entry["task_types"]:
                entry["task_types"].append(task_type)

    def content_of(self, element_id: str) -> dict[str, Any]:
        """Current content, including a version staged earlier in this batch."""

        for record in reversed(self.versions):
            if record["id"] == element_id:
                return record["content"]
        return self.world.read_version(element_id, int(self.elements[element_id]["version"]))["content"]

    def draft_dependents(self, rule_key: str) -> None:
        """A procedure carries out the rules it lists; once one changes, its tests prove nothing."""

        for element_id, entry in self.elements.items():
            if entry["kind"] != KIND_PROCEDURE or entry["status"] not in {VERIFIED, DEGRADED}:
                continue
            if rule_key in self.content_of(element_id)["rule_keys"]:
                set_status(entry, DRAFT, reason=f"rule {rule_key} changed")
                self.drafted.append(element_id)

    # ----- operations -----

    def apply(self, op: Mapping[str, Any], episode_ids: Sequence[str]) -> None:
        name = str(op.get("op") or "").strip().lower()
        if name not in OPS:
            raise invalid(f"op must be one of: {', '.join(OPS)}")
        unknown = sorted(str(field) for field in op if field not in _OP_FIELDS[name])
        if unknown:
            raise invalid(f"{name} has unknown fields: {', '.join(unknown)}", f"Allowed: {', '.join(_OP_FIELDS[name])}.")
        evidence, trusted = self.evidence(op, episode_ids)
        reason = text_field(op.get("reason"), "reason", required=False)
        if name == "create":
            element_id = self._create(op, evidence, trusted)
        elif name == "revise":
            element_id = self._revise(op, evidence, trusted, reason)
        elif name == "merge":
            element_id = self._merge(op, evidence, trusted)
        else:
            element_id = self._judge(name, op, evidence, trusted, reason)
        entry = self.elements[element_id]
        self.applied.append(
            {"op": name, "id": element_id, "key": entry["key"], "version": entry["version"], "status": entry["status"]}
        )

    @staticmethod
    def _knowledge_status(trusted: bool) -> str:
        return CONFIRMED if trusted else HYPOTHESIS

    @staticmethod
    def _refuse_procedure(kind: str, name: str) -> None:
        if kind == KIND_PROCEDURE:
            raise invalid(f"{name} does not write procedures", "Use save_procedure: it carries the code and tests.")

    def _create(self, op: Mapping[str, Any], evidence: list[str], trusted: bool) -> str:
        kind, key = normalize_kind(op.get("kind")), normalize_key(op.get("key"))
        self._refuse_procedure(kind, "create")
        content = validate_content(kind, op.get("content"))
        ensure_key_is_free(self, kind, key)
        entry = self.put_version(kind, key, content, evidence, op="create", status=self._knowledge_status(trusted))
        self._note_confirmation(entry, trusted, fresh=True)
        if kind == KIND_RULE:
            self.draft_dependents(key)
        return element_id_for(kind, key)

    def _active(self, ref: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
        element_id = self.world.lookup(self.elements, ref)
        entry = self.elements[element_id]
        if entry["status"] == RETIRED:
            raise WorldError(ERR_NOT_FOUND, f"{entry['key']} is retired", "Use create to bring the key back.")
        return element_id, entry

    def _check_version(self, op: Mapping[str, Any], element_id: str, entry: Mapping[str, Any], name: str) -> None:
        expected = op.get("expected_version")
        if isinstance(expected, bool) or not isinstance(expected, int):
            raise invalid(
                f"{name} needs expected_version", f"Read the element first; its current version is {entry['version']}."
            )
        if expected != entry["version"]:
            raise version_conflict(self, element_id, expected)

    def _revise(self, op: Mapping[str, Any], evidence: list[str], trusted: bool, reason: str) -> str:
        element_id, entry = self._active(op)
        kind, key = entry["kind"], entry["key"]
        self._refuse_procedure(kind, "revise")
        self._check_version(op, element_id, entry, "revise")
        restore = op.get("restore_version")
        if restore is not None:
            if op.get("content") is not None:
                raise invalid("pass either content or restore_version, not both")
            if isinstance(restore, bool) or not isinstance(restore, int) or not 1 <= restore <= entry["version"]:
                raise invalid(f"restore_version must be a version number from 1 to {entry['version']}")
            changes: Any = self.world.read_version(element_id, restore)["content"]
        else:
            changes = op.get("content")
            if not isinstance(changes, Mapping):
                raise invalid("content must be an object")
        # A revision names only what changes; the other fields keep their value.
        current = self.content_of(element_id)
        content = validate_content(kind, {**current, **changes})
        if kind == KIND_RULE and restore is None and "earlier" not in changes:
            content["earlier"] = _with_replaced_text(current, content)
        self.put_version(
            kind, key, content, evidence, op="revise", status=self._knowledge_status(trusted),
            reason=reason or (f"restored version {restore}" if restore is not None else ""),
        )
        self._note_confirmation(entry, trusted, fresh=True)
        if kind == KIND_RULE:
            self.draft_dependents(key)
        return element_id

    def _merge(self, op: Mapping[str, Any], evidence: list[str], trusted: bool) -> str:
        raw = op.get("sources")
        if isinstance(raw, str) or not isinstance(raw, Sequence) or not raw:
            raise invalid("merge needs sources: ids or keys of the elements to fold in")
        kind, key = normalize_kind(op.get("kind") or KIND_RULE), normalize_key(op.get("key"))
        self._refuse_procedure(kind, "merge")
        target_id = element_id_for(kind, key)
        sources = []
        for ref in raw:
            source_id, source = self._active({"id": ref})
            if source["kind"] != kind:
                raise invalid(f"{source['key']} is a {source['kind']}, not a {kind}")
            if source_id != target_id:
                sources.append(source_id)
        if not sources:
            raise invalid("merge needs at least one source other than its target")
        target = self.elements.get(target_id)
        if target is not None and target["status"] != RETIRED:
            self._check_version(op, target_id, target, "merge")
        content = validate_content(kind, op.get("content"))
        inherited = [ref for source_id in sources for ref in self.elements[source_id]["evidence"]]
        # The merged text is new, so only this operation's own evidence can confirm it.
        entry = self.put_version(
            kind, key, content, list(dict.fromkeys([*evidence, *inherited]))[:MAX_LIST_ITEMS],
            op="merge", status=self._knowledge_status(trusted),
        )
        self._note_confirmation(entry, trusted, fresh=True)
        for source_id in sources:
            source = self.elements[source_id]
            set_status(source, RETIRED, reason=f"merged into {target_id}")
            source["merged_into"] = target_id
            self.relations.append((f"world://{target_id}", f"world://{source_id}", "supersedes"))
            if kind == KIND_RULE:
                self.draft_dependents(source["key"])
        if kind == KIND_RULE:
            self.draft_dependents(key)
        return target_id

    def _judge(self, name: str, op: Mapping[str, Any], evidence: list[str], trusted: bool, reason: str) -> str:
        element_id, entry = self._active(op)
        kind = entry["kind"]
        is_news = not set(evidence) <= set(entry["evidence"])  # the same verdict cited again adds no weight
        entry["evidence"] = list(dict.fromkeys([*entry["evidence"], *evidence]))
        entry["updated_at"] = stamp()
        self._add_task_types(entry, evidence)
        if name == "retire":
            set_status(entry, RETIRED, reason=reason or "retired")
            if kind == KIND_RULE:
                self.draft_dependents(entry["key"])
            return element_id
        self._refuse_procedure(kind, name)
        if name == "confirm":
            if not trusted:
                raise WorldError(
                    ERR_MISSING_EVIDENCE, "confirm needs an episode judged by a person or a check",
                    "Your own judgement cannot confirm an element. Cite an episode with outcome_source human or check.",
                )
            if is_news:
                self._note_confirmation(entry, trusted, fresh=False)
            if entry["status"] != CONFIRMED:
                set_status(entry, CONFIRMED, reason=reason or "confirmed")
            return element_id
        entry["contradictions"] = int(entry["contradictions"]) + is_news
        # An untrusted objection is counted and shown, but does not hide a rule a person confirmed.
        if (trusted or entry["status"] == HYPOTHESIS) and entry["status"] != CONTRADICTED:
            set_status(entry, CONTRADICTED, reason=reason or "contradicted")
            if kind == KIND_RULE:
                self.draft_dependents(entry["key"])
        return element_id

    @staticmethod
    def _note_confirmation(entry: dict[str, Any], trusted: bool, *, fresh: bool) -> None:
        if fresh:  # the counters describe the current text, not the one it replaced
            entry["confirmations"] = entry["contradictions"] = 0
        if trusted:
            entry["confirmations"] = int(entry["confirmations"]) + 1
            entry["last_confirmed_at"] = stamp()

    def retired(self) -> list[str]:
        """Elements folded away by a merge in this batch."""

        return [target.removeprefix("world://") for _, target, relation in self.relations if relation == "supersedes"]

    def commit(self) -> None:
        for record in self.versions:
            self.world.write_version(record)
        self.world.commit_index(self.elements)
        for source, target, relation in self.relations:
            try:
                self.world.memory.add_relation(source, target, relation)
            except (OSError, ValueError):
                # The graph is an aid for browsing; the evidence itself is in the committed element.
                continue


def _with_replaced_text(current: Mapping[str, Any], content: Mapping[str, Any]) -> list[dict[str, str]]:
    """``earlier`` of a revised rule: a change that starts on a date leaves the old text in force before it.

    Without a later date the revision is a correction: the old text was wrong and is not kept in the rule.
    """

    start = content["effective_from"]
    if start <= current["effective_from"] or content["then"] == current["then"]:
        return list(content["earlier"])
    return [{"until": start, "then": current["then"]}, *content["earlier"]][:MAX_LIST_ITEMS]


def ensure_key_is_free(batch: Batch, kind: str, key: str) -> None:
    element_id = element_id_for(kind, key)
    entry = batch.elements.get(element_id)
    if entry is None or entry["status"] == RETIRED:
        return
    raise WorldError(
        ERR_DUPLICATE_KEY, f"{kind} {key!r} already exists",
        f"Use revise with expected_version={entry['version']}, or merge.",
        element={"id": element_id, "version": entry["version"], "status": entry["status"],
                 "content": batch.content_of(element_id)},
    )


def version_conflict(batch: Batch, element_id: str, expected: int) -> WorldError:
    entry = batch.elements[element_id]
    return WorldError(
        ERR_VERSION_CONFLICT, f"{entry['key']} is at version {entry['version']}, not {expected}",
        "Another session changed it. Re-apply your change to the content below and retry.",
        element={"id": element_id, "version": entry["version"], "status": entry["status"],
                 "content": batch.content_of(element_id)},
    )




__all__ = ["Batch", "ensure_key_is_free", "version_conflict"]
