"""Procedures in the model: saving a version, approving it and recording what its runs proved.

Nothing here executes code. The ``procedure`` command runs it in a separate
process and reports the result through the handlers of ``tools.world``; those
are not in the MCP catalog, so an agent cannot simply claim that a test passed.
"""

from __future__ import annotations

import ast
import json
import re
import sys
from collections.abc import Mapping, Sequence
from typing import Any

from .episodes import followed_rule, mark_used, set_status
from .ops import Batch, ensure_key_is_free, version_conflict
from .schema import (
    CONFIRMED,
    DEGRADED,
    DRAFT,
    EFFECTS_EXTERNAL,
    ERR_NOT_FOUND,
    ERR_VERSION_CONFLICT,
    FAILURES_TO_DEGRADE,
    KIND_PROCEDURE,
    KIND_RULE,
    MAX_CODE_BYTES,
    MAX_LIST_ITEMS,
    RETIRED,
    RUN_FAILED,
    RUN_OK,
    RUN_RESULTS,
    VERIFIED,
    WorldError,
    check_unicode,
    element_id_for,
    invalid,
    normalize_key,
    schema_error,
    text_field,
    validate_content,
)
from .secret_guard import MASK, ensure_no_secrets
from .store import WorldStore, canonical_json, enqueue, sha256_hex, stamp

_MANIFEST_EXTRAS = ("key", "evidence", "expected_version")
_COMPUTED = ("code_sha256", "tests_sha256")


def check_code(code: Any) -> str:
    """The code of a procedure: valid Python that imports only the standard library."""

    if not isinstance(code, str) or not code.strip():
        raise invalid("code must be Python source text")
    check_unicode(code, "code")
    if len(code.encode("utf-8")) > MAX_CODE_BYTES:
        raise invalid(f"code is larger than {MAX_CODE_BYTES} bytes")
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, MemoryError, RecursionError) as exc:
        raise invalid(f"code is not valid Python: {exc}") from None
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add("." if node.level else str(node.module).split(".")[0])
    foreign = sorted(name for name in imported if name not in sys.stdlib_module_names)
    if foreign:
        raise invalid(
            f"code imports modules outside the standard library: {', '.join(foreign)}",
            "Use the standard library. Call an external program through subprocess and list it in preconditions.",
        )
    return code


def check_tests(tests: Any) -> list[dict[str, Any]]:
    """Test cases: an input and the exact output it must give. At least one, or nothing could be verified."""

    if isinstance(tests, (str, Mapping)) or not isinstance(tests, Sequence) or not tests:
        raise invalid("tests must be a non-empty list of {input, expected_output}")
    if len(tests) > MAX_LIST_ITEMS:
        raise invalid(f"a procedure holds at most {MAX_LIST_ITEMS} tests")
    cases = []
    for position, case in enumerate(tests):
        if not isinstance(case, Mapping) or not {"input", "expected_output"} <= set(case) <= {
            "name", "input", "expected_output"
        }:
            raise invalid(f"tests[{position}] must have input and expected_output, and may have a name")
        name = text_field(case.get("name"), f"tests[{position}].name", required=False) or f"test {position + 1}"
        cases.append({"name": name, "input": case["input"], "expected_output": case["expected_output"]})
    try:
        json.dumps(cases, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise invalid(f"tests must be plain JSON values: {exc}") from None
    return cases


def save(
    world: WorldStore, manifest: Any, code: Any, tests: Any, *, edits: Any = None, add_tests: Any = None,
) -> tuple[Batch, str]:
    """Stage a new draft version. The caller holds the lock and commits the batch.

    With ``expected_version`` everything left out keeps its value, and ``edits``
    change the stored code in place: resending a whole program to alter one
    line would cost more than the procedure saves. The code and test files are
    written before the batch commits; until then no index entry refers to them.
    """

    if not isinstance(manifest, Mapping):
        raise invalid("manifest must be an object")
    given = {name: value for name, value in manifest.items() if name not in _MANIFEST_EXTRAS}
    if any(name in given for name in _COMPUTED):
        raise invalid(f"{' and '.join(_COMPUTED)} are computed by the server; leave them out")
    batch = Batch(world)
    evidence, _ = batch.evidence({"evidence": manifest.get("evidence")}, [])
    key = normalize_key(manifest.get("key"))
    element_id = element_id_for(KIND_PROCEDURE, key)
    entry = batch.elements.get(element_id)
    expected = manifest.get("expected_version")
    if expected is None:
        ensure_key_is_free(batch, KIND_PROCEDURE, key)
        if edits or add_tests:
            raise invalid("edits and add_tests change a saved procedure", "Pass expected_version, or code and tests.")
    elif entry is None or entry["status"] == RETIRED:
        raise WorldError(ERR_NOT_FOUND, f"no active procedure {key!r} to update", "Leave expected_version out.")
    elif expected != entry["version"] or isinstance(expected, bool):
        raise version_conflict(batch, element_id, expected)
    else:
        given = {**batch.content_of(element_id), **given}
        if code is None:
            code = _edited(world.read_code(element_id, expected).decode("utf-8", errors="replace"), edits)
        elif edits:
            raise invalid("pass either code or edits, not both")
        if tests is None:
            try:
                tests = json.loads(world.read_tests(element_id, expected))
            except ValueError:
                raise invalid("the stored tests cannot be read", "Pass the whole list in tests.") from None
        if add_tests:
            check_tests(add_tests)
            tests = [*check_tests(tests), *add_tests]  # numbered together, so that no two get the same name
    source, cases = check_code(code), check_tests(tests)
    ensure_no_secrets(world, [source, cases])  # an edit can complete a secret that its parts did not show
    content = validate_content(
        KIND_PROCEDURE,
        {**given, "code_sha256": sha256_hex(source.encode("utf-8")),
         "tests_sha256": sha256_hex(canonical_json(cases).encode("utf-8"))},
    )
    _check_cases_fit(content, cases)
    _stage(world, batch, key, content, evidence, source, cases, op="create" if expected is None else "revise")
    return batch, element_id


def _edited(source: str, edits: Any) -> str:
    """Apply ``[{old, new}]`` in order; each ``old`` must occur exactly once, or the wrong place could change."""

    if edits is None:
        return source
    if isinstance(edits, (str, Mapping)) or not isinstance(edits, Sequence):
        raise invalid("edits must be a list of {old, new}")
    for position, edit in enumerate(edits):
        if not isinstance(edit, Mapping) or set(edit) != {"old", "new"} or not all(
            isinstance(part, str) for part in edit.values()
        ):
            raise invalid(f"edits[{position}] must have old and new, both strings")
        found = len(re.findall(f"(?={re.escape(edit['old'])})", source)) if edit["old"] else 0
        if found != 1:
            raise invalid(
                f"edits[{position}].old occurs {found} times in the code, not once",
                "Quote more of the surrounding code. get_world_element(id, full=true) shows it.",
            )
        source = source.replace(edit["old"], edit["new"])
    return source


def _check_cases_fit(content: Mapping[str, Any], cases: Sequence[Mapping[str, Any]]) -> None:
    """Refuse a procedure whose own tests contradict its schemas; it could never pass."""

    for case in cases:
        for part, schema in (("input", "input_schema"), ("expected_output", "output_schema")):
            if part == "expected_output" and MASK in json.dumps(case[part]):
                continue  # what the mask stands for may have any type; the run checks the real answer
            problem = schema_error(content[schema], case[part])
            if problem is not None:
                raise invalid(f"{case['name']}: {part} does not fit {schema}: {problem}")


def _stage(
    world: WorldStore, batch: Batch, key: str, content: dict[str, Any], evidence: list[str],
    source: str, cases: list[dict[str, Any]], *, op: str, reason: str = "",
) -> None:
    rules = {rule_key: batch.elements.get(followed_rule(batch.elements, rule_key)) for rule_key in content["rule_keys"]}
    for rule_key, rule in rules.items():
        if rule is None or rule["status"] == RETIRED:
            raise WorldError(
                ERR_NOT_FOUND, f"rule_keys names {rule_key!r}, which is not an active rule",
                "List keys of existing rules, or create the rule first.",
            )
    # A rule merged into another one is applied through that one from now on.
    content = {**content, "rule_keys": list(dict.fromkeys(rule["key"] for rule in rules.values() if rule is not None))}
    entry = batch.put_version(KIND_PROCEDURE, key, content, evidence, op=op, status=DRAFT, reason=reason)
    element_id = element_id_for(KIND_PROCEDURE, key)
    world.write_procedure_files(element_id, int(entry["version"]), source, cases)
    batch.relations.extend(
        (f"world://{element_id}", f"world://{element_id_for(KIND_RULE, rule_key)}", "implements")
        for rule_key in content["rule_keys"]
    )


def adopt_edited_code(world: WorldStore, element_id: str) -> Batch | None:
    """Turn code edited on disk into a new draft version, so a test judges exactly what would run.

    Returns None when the files still match the current version.
    """

    batch = Batch(world)
    entry = _procedure_entry(batch.elements, element_id)
    content = batch.content_of(element_id)
    version = int(entry["version"])
    code, tests = world.read_code(element_id, version), world.read_tests(element_id, version)
    if is_intact(content, code, tests):
        return None
    try:
        source, raw_cases = code.decode("utf-8"), json.loads(tests)
    except ValueError as exc:
        raise invalid(f"the edited files are not readable: {exc}") from None
    cases = check_tests(raw_cases)
    ensure_no_secrets(world, [source, cases])
    updated = {
        **content, "code_sha256": sha256_hex(check_code(source).encode("utf-8")),
        "tests_sha256": sha256_hex(canonical_json(cases).encode("utf-8")),
    }
    _stage(world, batch, entry["key"], updated, [], source, cases, op="revise", reason="code edited on disk")
    return batch


def _procedure_entry(elements: Mapping[str, dict[str, Any]], element_id: str) -> dict[str, Any]:
    entry = elements[element_id]
    if entry["kind"] != KIND_PROCEDURE:
        raise invalid(f"{entry['key']} is a {entry['kind']}, not a procedure")
    if entry["status"] == RETIRED:
        raise WorldError(ERR_NOT_FOUND, f"procedure {entry['key']} is retired", "Save it again to bring it back.")
    return entry


def basis_of(elements: Mapping[str, Mapping[str, Any]], element_id: str, content: Mapping[str, Any]) -> str:
    """What a test result speaks for: this version of the procedure and of every rule it carries out."""

    rules = {}
    for rule_key in content["rule_keys"]:
        rule_id = followed_rule(elements, rule_key)
        rule = elements.get(rule_id)
        rules[rule_key] = None if rule is None else [rule_id, rule["version"], rule["status"]]
    return sha256_hex(canonical_json([elements[element_id]["version"], rules]).encode("utf-8"))


def approval_hash(element_id: str, version: int, content: Mapping[str, Any]) -> str:
    """The owner approves one exact version: manifest, code and tests."""

    return sha256_hex(canonical_json([element_id, version, dict(content)]).encode("utf-8"))


def is_intact(content: Mapping[str, Any], code: bytes, tests: bytes) -> bool:
    """Whether the files on disk are the ones this version was saved with."""

    return sha256_hex(code) == content["code_sha256"] and sha256_hex(tests) == content["tests_sha256"]


def is_approved(element_id: str, entry: Mapping[str, Any], content: Mapping[str, Any]) -> bool:
    if content["effects"] != EFFECTS_EXTERNAL:
        return True
    approval = entry.get("approval") or {}
    return approval.get("hash") == approval_hash(element_id, int(entry["version"]), content)


def rules_left_out(elements: Mapping[str, Mapping[str, Any]], element_id: str, content: Mapping[str, Any]) -> list[str]:
    """Confirmed rules learned from the same type of tasks that the procedure does not list."""

    task_types = set(elements[element_id]["task_types"])
    applied = {followed_rule(elements, rule_key) for rule_key in content["rule_keys"]}
    return sorted(
        entry["key"] for rule_id, entry in elements.items()
        if entry["kind"] == KIND_RULE and entry["status"] == CONFIRMED
        and task_types & set(entry["task_types"]) and rule_id not in applied
    )


def is_untested(entry: Mapping[str, Any]) -> bool:
    """A draft whose current version has no verdict yet. A rule changed since then needs a new version, not a new try.

    A run that found an outside service unavailable is no verdict.
    """

    judged = entry["runs"][RUN_OK] or entry["runs"][RUN_FAILED]
    return entry["status"] == DRAFT and not entry.get("outdated_by") and not judged


def load(world: WorldStore, ref: str) -> dict[str, Any]:
    """Everything the runner needs to check and execute one procedure."""

    elements = world.read_index()
    element_id = world.resolve(elements, ref, prefer=KIND_PROCEDURE)
    entry = _procedure_entry(elements, element_id)
    version = int(entry["version"])
    content = world.current_content(elements, element_id)
    return {
        "id": element_id, "key": entry["key"], "version": version, "status": entry["status"], "content": content,
        "approved": is_approved(element_id, entry, content), "basis": basis_of(elements, element_id, content),
        "approval_hash": approval_hash(element_id, version, content), "untested": is_untested(entry),
        "code": world.read_code(element_id, version), "tests": world.read_tests(element_id, version),
    }


def approve(world: WorldStore, element_id: str, version: int, shown: str) -> dict[str, Any]:
    """Record the owner's approval of what the screen showed, named by its ``approval_hash``. The caller holds the lock."""

    elements = world.read_index()
    entry = _procedure_entry(elements, element_id)
    if int(entry["version"]) != version:
        raise WorldError(ERR_VERSION_CONFLICT, f"{entry['key']} changed while you were reading it", "Review it again.")
    content = world.current_content(elements, element_id)
    intact = is_intact(content, world.read_code(element_id, version), world.read_tests(element_id, version))
    if not intact or approval_hash(element_id, version, content) != shown:
        raise WorldError(ERR_VERSION_CONFLICT, f"the files of {entry['key']} were edited", "Test it, then review it again.")
    entry["approval"] = {"hash": shown, "at": stamp()}
    entry["updated_at"] = stamp()
    world.commit_index(elements)
    return {"id": element_id, "key": entry["key"], "version": version, "status": entry["status"]}


def record(
    world: WorldStore, queue: dict[str, dict[str, Any]], *, element_id: str, basis: str, is_test: bool, result: str,
    detail: str, duration_ms: int,
) -> dict[str, Any]:
    """Apply the result of a finished run or test to the procedure. The caller holds the lock."""

    if result not in RUN_RESULTS:
        raise invalid(f"result must be one of: {', '.join(RUN_RESULTS)}")
    elements = world.read_index()
    entry = elements[element_id]
    content = world.current_content(elements, element_id)
    if entry["status"] == RETIRED or basis_of(elements, element_id, content) != basis:
        # The procedure or one of its rules changed meanwhile: the result is about something else.
        return {"recorded": False, "status": entry["status"], "reason": "the procedure or its rules changed during the run"}
    entry["runs"][result] = int(entry["runs"][result]) + 1
    entry["last_run"] = {
        "at": stamp(), "test": is_test, "result": result, "duration_ms": duration_ms, "detail": detail[:500],
    }
    name = "test" if is_test else "run"
    if result == RUN_OK:
        entry["consecutive_failures"] = 0
        entry["last_confirmed_at"] = stamp()
        if is_test:
            entry.pop("outdated_by", None)  # tested with the rules as they are, so their next change counts again
        if is_test and entry["status"] != VERIFIED:
            set_status(entry, VERIFIED, reason="tests passed")
    elif result == RUN_FAILED:
        entry["consecutive_failures"] = int(entry["consecutive_failures"]) + 1
        if is_test and entry["status"] == VERIFIED:
            set_status(entry, DEGRADED, reason="tests failed")
        elif entry["status"] == VERIFIED and entry["consecutive_failures"] >= FAILURES_TO_DEGRADE:
            set_status(entry, DEGRADED, reason=f"{FAILURES_TO_DEGRADE} {name}s failed in a row")
    world.commit_index(elements)
    if not is_test:
        _note_in_episode(world, queue, element_id, entry, result, detail)
    return {"recorded": True, "status": entry["status"], "consecutive_failures": entry["consecutive_failures"]}


def _note_in_episode(
    world: WorldStore, queue: dict[str, dict[str, Any]], element_id: str, entry: Mapping[str, Any],
    result: str, detail: str,
) -> None:
    """Credit a run to the task in progress, when it is clear which one that is."""

    if len(queue["open"]) != 1:
        return
    episode = world.read_episode(next(iter(queue["open"])))
    mark_used(episode, element_id)
    if element_id not in episode.setdefault("procedures_run", []):
        episode["procedures_run"].append(element_id)
    if result == RUN_FAILED:
        episode["observations"].append(
            {"element_id": element_id, "version": entry["version"], "expected": f"{entry['key']} succeeds", "actual": detail[:500] or "failed",
             "match": False, "at": stamp()}
        )
    episode["last_activity_at"] = stamp()
    world.write_episode(episode)
    enqueue(queue, episode)


__all__ = [
    "adopt_edited_code",
    "approve",
    "load",
    "record",
    "rules_left_out",
    "save",
]
