"""The one place that defines the world model: kinds, fields, statuses, transitions, limits, errors.

Validation, the MCP tool texts and the documentation tables all derive from
this module. Other modules import names from here and never repeat a value.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator, Mapping, Sequence
from datetime import date
from typing import Any

WORLD_FORMAT_VERSION = 1

KIND_MAP_NODE = "map_node"
KIND_RULE = "rule"
KIND_PROCEDURE = "procedure"
KINDS = (KIND_MAP_NODE, KIND_RULE, KIND_PROCEDURE)

HYPOTHESIS = "hypothesis"
CONFIRMED = "confirmed"
CONTRADICTED = "contradicted"
RETIRED = "retired"
DRAFT = "draft"
VERIFIED = "verified"
DEGRADED = "degraded"

_KNOWLEDGE_TRANSITIONS: dict[str, frozenset[str]] = {
    HYPOTHESIS: frozenset({HYPOTHESIS, CONFIRMED, CONTRADICTED, RETIRED}),
    CONFIRMED: frozenset({HYPOTHESIS, CONFIRMED, CONTRADICTED, RETIRED}),
    CONTRADICTED: frozenset({HYPOTHESIS, CONFIRMED, CONTRADICTED, RETIRED}),
    RETIRED: frozenset({HYPOTHESIS, CONFIRMED}),
}
_PROCEDURE_TRANSITIONS: dict[str, frozenset[str]] = {
    DRAFT: frozenset({DRAFT, VERIFIED, RETIRED}),
    VERIFIED: frozenset({DRAFT, VERIFIED, DEGRADED, RETIRED}),
    DEGRADED: frozenset({DRAFT, VERIFIED, DEGRADED, RETIRED}),
    RETIRED: frozenset({DRAFT}),
}
# Allowed status changes per kind. A new content version may move a knowledge
# element back to ``hypothesis`` and a procedure back to ``draft``; only the
# server moves an element to a trusted status.
TRANSITIONS: dict[str, dict[str, frozenset[str]]] = {
    KIND_MAP_NODE: _KNOWLEDGE_TRANSITIONS,
    KIND_RULE: _KNOWLEDGE_TRANSITIONS,
    KIND_PROCEDURE: _PROCEDURE_TRANSITIONS,
}
TRUSTED_STATUSES = frozenset({CONFIRMED, VERIFIED})

NODE_TYPES = ("screen", "command", "api", "file", "service")

EFFECTS_NONE = "none"
EFFECTS_LOCAL = "local"
EFFECTS_EXTERNAL = "external"
EFFECTS = (EFFECTS_NONE, EFFECTS_LOCAL, EFFECTS_EXTERNAL)

RUN_OK = "ok"
RUN_FAILED = "failed"
RUN_UNAVAILABLE = "unavailable"
RUN_RESULTS = (RUN_OK, RUN_FAILED, RUN_UNAVAILABLE)

OUTCOME_SUCCESS = "success"
OUTCOME_FAILURE = "failure"
OUTCOME_UNKNOWN = "unknown"
OUTCOMES = (OUTCOME_SUCCESS, OUTCOME_FAILURE, OUTCOME_UNKNOWN)
SOURCE_HUMAN = "human"
SOURCE_CHECK = "check"
SOURCE_AGENT = "agent"
OUTCOME_SOURCES = (SOURCE_HUMAN, SOURCE_CHECK, SOURCE_AGENT)
TRUSTED_SOURCES = frozenset({SOURCE_HUMAN, SOURCE_CHECK})

OPS = ("create", "revise", "merge", "confirm", "contradict", "retire")

# Learning state of an episode. ``urgent`` asks for consolidation at once (a
# correction, a failure, a mismatch); ``routine`` waits for LEARNING_BATCH tasks.
LEARN_URGENT = "urgent"
LEARN_ROUTINE = "routine"
LEARN_DONE = "done"
LEARN_NONE = "none"

DEFAULT_BUDGET_TOKENS = 1500
MIN_BUDGET_TOKENS = 100
MAX_BUDGET_TOKENS = 20_000
EPISODE_IDLE_SECONDS = 30 * 60
EPISODE_RETENTION_DAYS = 90
UNCONFIRMED_STALE_DAYS = 90
LEARNING_BATCH = 5
LEARNING_MAX_EPISODES = 3
LEARNING_MAX_TOKENS = 800
LEARNING_MIN_CALL_GAP = 5
REPEATS_FOR_PROCEDURE = 3
PROCEDURE_ASKS = 2
# Notes written before or beside the model. On indexes of 15 and 23 thousand rows, notes about the task
# scored 0.33-0.6 and unrelated ones at most 0.26.
RELATED_NOTE_SCORE = 0.33
NOTES_IN_BRIEF = 5
NOTES_TO_LEARN = 5
NOTES_EVERY_TASKS = 5
NOTE_OFFERS = 2
FAILURES_TO_DEGRADE = 2
DEFAULT_TIMEOUT_S = 60
MAX_TIMEOUT_S = 600
MAX_STREAM_BYTES = 64 * 1024
MAX_CODE_BYTES = 256 * 1024
# A procedure exits with this code (sysexits EX_TEMPFAIL) when an external
# service it needs is unavailable. Such a run is recorded but never counted as
# a failure of the procedure.
EXIT_SERVICE_UNAVAILABLE = 75
MAX_TEXT_CHARS = 4000
MAX_LIST_ITEMS = 50
MAX_KEY_CHARS = 80

ERR_DUPLICATE_KEY = "duplicate_key"
ERR_VERSION_CONFLICT = "version_conflict"
ERR_MISSING_EVIDENCE = "missing_evidence"
ERR_INVALID_SCHEMA = "invalid_schema"
ERR_EPISODE_CLOSED = "episode_closed"
ERR_SECRET_IN_PAYLOAD = "secret_in_payload"
ERR_NOT_FOUND = "not_found"
ERR_MODEL_DAMAGED = "model_damaged"

# Fields of each kind's content. ``text`` is a required non-empty string,
# ``texts`` a list of strings that may be empty.
CONTENT_FIELDS: dict[str, dict[str, str]] = {
    KIND_RULE: {
        "when": "text", "then": "text", "why": "text", "exceptions": "texts", "acceptance": "text",
        "effective_from": "date", "earlier": "earlier",
    },
    KIND_MAP_NODE: {"node_type": "node_type", "purpose": "text", "actions": "actions"},
    KIND_PROCEDURE: {
        "goal": "text", "input_schema": "json_schema", "output_schema": "json_schema",
        "preconditions": "conditions", "postconditions": "conditions", "effects": "effects",
        "secrets": "secret_names", "timeout_s": "timeout", "rule_keys": "keys", "code_sha256": "sha256",
        "tests_sha256": "sha256",
    },
}
# Fields a caller may leave out; everything else in CONTENT_FIELDS is required.
OPTIONAL_DEFAULTS: dict[str, dict[str, Any]] = {
    KIND_RULE: {"exceptions": [], "effective_from": "", "earlier": []},
    KIND_MAP_NODE: {"actions": []},
    KIND_PROCEDURE: {
        "preconditions": [], "postconditions": [], "secrets": [], "timeout_s": DEFAULT_TIMEOUT_S, "rule_keys": [],
    },
}
# What a dated rule said before: work dated before ``until`` still follows ``then``.
# The optional parts are those that differ from the rule as it is now. ``since`` is the first day
# of the oldest text, when that is known; any other text begins where the one before it ends.
EARLIER_PARTS = ("when", "exceptions", "acceptance")
EARLIER_FIELDS = ("until", "since", "then", *EARLIER_PARTS)
ACTION_FIELDS: dict[str, str] = {"trigger": "text", "preconditions": "texts", "expected_effect": "text"}
# What a procedure condition may check. ``note`` is shown to the reader and checks nothing.
CONDITION_KINDS = ("program", "file", "input_file", "output_file", "note")

_KEY_RE = re.compile(r"[a-z0-9][a-z0-9_.-]*")
_SECRET_NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_EVIDENCE_RE = re.compile(r"(episode|note|file):(.+)", re.DOTALL)


class WorldError(ValueError):
    """A refused world-model request, reported to the caller as ``code``, ``message`` and ``hint``."""

    def __init__(self, code: str, message: str, hint: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.details = details

    def payload(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "hint": self.hint, **self.details}


def invalid(message: str, hint: str = "Fix the named field and send the call again.") -> WorldError:
    return WorldError(ERR_INVALID_SCHEMA, message, hint)


def element_id_for(kind: str, key: str) -> str:
    """A stable id: one (kind, key) pair is one element for the life of the project."""

    return f"{kind}-{hashlib.sha256(f'{kind}:{key}'.encode()).hexdigest()[:12]}"


def check_transition(kind: str, current: str, target: str) -> None:
    if target not in TRANSITIONS[kind][current]:
        raise invalid(f"a {kind} cannot go from {current} to {target}")


def normalize_key(value: Any) -> str:
    key = str(value or "").strip().lower()
    if len(key) > MAX_KEY_CHARS or not _KEY_RE.fullmatch(key):
        raise invalid(
            f"key {str(value)[:MAX_KEY_CHARS]!r} is not valid",
            f"Use a short stable latin name: a-z, 0-9, '_', '-', '.', at most {MAX_KEY_CHARS} characters.",
        )
    return key


def normalize_kind(value: Any) -> str:
    kind = str(value or "").strip().lower()
    if kind not in KINDS:
        raise invalid(f"kind must be one of: {', '.join(KINDS)}")
    return kind


def check_unicode(text: str, field: str) -> None:
    if any("\ud800" <= char <= "\udfff" for char in text):
        raise invalid(f"{field} holds half of a character pair", "Send valid Unicode text.")


def text_field(value: Any, field: str, *, required: bool = True) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise invalid(f"{field} must be a string")
    text = value.strip()
    if required and not text:
        raise invalid(f"{field} must not be empty")
    check_unicode(text, field)
    if len(text) > MAX_TEXT_CHARS:
        raise invalid(f"{field} is longer than {MAX_TEXT_CHARS} characters", "Keep one fact per element; shorten it.")
    return text


def _list_field(value: Any, field: str) -> list[Any]:
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise invalid(f"{field} must be a list")
    if len(value) > MAX_LIST_ITEMS:
        raise invalid(f"{field} has more than {MAX_LIST_ITEMS} items")
    return list(value)


def text_list(value: Any, field: str) -> list[str]:
    return [text_field(item, f"{field}[{index}]") for index, item in enumerate(_list_field(value, field))]


def _object(value: Any, field: str, allowed: Sequence[str]) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise invalid(f"{field} must be an object")
    unknown = sorted(str(name) for name in value if name not in allowed)
    if unknown:
        raise invalid(f"{field} has unknown fields: {', '.join(unknown)}", f"Allowed fields: {', '.join(allowed)}.")
    return dict(value)


def _json_schema(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise invalid(f"{field} must be a JSON Schema object")
    schema = dict(value)
    from jsonschema import Draft202012Validator
    from jsonschema.exceptions import SchemaError

    try:
        Draft202012Validator.check_schema(schema)
        remote = any(not str(target).startswith("#") for target in _references(schema))
    except SchemaError as exc:
        raise invalid(f"{field} is not a valid JSON Schema: {exc.message}") from None
    except RecursionError:
        raise invalid(f"{field} is nested too deeply") from None
    if remote:
        raise invalid(f"{field} may only use local '#...' references", "Inline the referenced schema.")
    return schema


def _references(node: Any) -> Iterator[Any]:
    if isinstance(node, Mapping):
        for name, value in node.items():
            if name in {"$ref", "$dynamicRef", "$recursiveRef"} and isinstance(value, str):
                yield value
            yield from _references(value)
    elif isinstance(node, list):
        for item in node:
            yield from _references(item)


def schema_error(schema: Mapping[str, Any], value: Any, *, ignored: Any = None) -> str | None:
    """Why ``value`` does not fit ``schema``, or None. Never fetches a schema from anywhere.

    Parts that equal ``ignored`` stand for something unknown and fit everywhere.
    """

    from jsonschema import Draft202012Validator
    from referencing import Registry
    from referencing.exceptions import Unresolvable

    try:
        errors = Draft202012Validator(dict(schema), registry=Registry()).iter_errors(value)
        error = next((item for item in errors if ignored is None or item.instance != ignored), None)
    except Unresolvable as exc:
        return f"the schema refers to {exc.ref!r}, which it does not define"
    except RecursionError:
        return "the schema or the value is nested without end"
    if error is None:
        return None
    where = "/".join(str(part) for part in error.absolute_path)
    return f"{where + ': ' if where else ''}{error.message}"


def _action(value: Any, field: str) -> dict[str, Any]:
    action = _object(value, field, tuple(ACTION_FIELDS))
    return {
        "trigger": text_field(action.get("trigger"), f"{field}.trigger"),
        "preconditions": text_list(action.get("preconditions", []), f"{field}.preconditions"),
        "expected_effect": text_field(action.get("expected_effect"), f"{field}.expected_effect"),
    }


def _date(value: Any, field: str) -> str:
    try:
        return date.fromisoformat(text_field(value, field)).isoformat()
    except ValueError as exc:
        if isinstance(exc, WorldError):
            raise
        raise invalid(f"{field} must be a date like 2026-08-23") from None


def _earlier(value: Any, field: str) -> dict[str, Any]:
    item = _object(value, field, EARLIER_FIELDS)
    period: dict[str, Any] = {
        "until": _date(item.get("until"), f"{field}.until"), "then": text_field(item.get("then"), f"{field}.then"),
    }
    if item.get("since") is not None:
        period["since"] = _date(item["since"], f"{field}.since")
    for name in EARLIER_PARTS:
        if item.get(name) is not None:
            period[name] = (text_list if name == "exceptions" else text_field)(item[name], f"{field}.{name}")
    return period


def _check_periods(content: Mapping[str, Any]) -> None:
    """Every date must have exactly one text: no overlap and no hole between the periods."""

    ends = [item["until"] for item in content["earlier"]]
    if not ends:
        return
    if any("since" in item for item in content["earlier"][:-1]) or content["earlier"][-1].get("since", "") >= ends[-1]:
        raise invalid("content.earlier: since is the first day of the oldest text only, and comes before its until")
    if len(set(ends)) != len(ends):
        raise invalid("content.earlier has two texts that end on the same date")
    if ends[0] != content["effective_from"]:
        raise invalid(
            f"content.earlier ends on {ends[0]}, but effective_from is {content['effective_from'] or 'not set'}",
            "The newest earlier text must end on the date from which the current one holds.",
        )


def _condition(value: Any, field: str) -> dict[str, str]:
    if isinstance(value, str):
        return {"note": text_field(value, field)}
    condition = _object(value, field, CONDITION_KINDS)
    if len(condition) != 1:
        raise invalid(f"{field} must have exactly one of: {', '.join(CONDITION_KINDS)}")
    name, target = next(iter(condition.items()))
    return {name: text_field(target, f"{field}.{name}")}


def _field(rule: str, value: Any, name: str) -> Any:
    if rule == "text":
        return text_field(value, name)
    if rule == "texts":
        return text_list(value, name)
    if rule == "node_type":
        node_type = text_field(value, name).lower()
        if node_type not in NODE_TYPES:
            raise invalid(f"{name} must be one of: {', '.join(NODE_TYPES)}")
        return node_type
    if rule == "actions":
        return [_action(item, f"{name}[{index}]") for index, item in enumerate(_list_field(value, name))]
    if rule == "date":
        return _date(value, name) if value != "" else ""
    if rule == "earlier":
        return sorted(
            (_earlier(item, f"{name}[{index}]") for index, item in enumerate(_list_field(value, name))),
            key=lambda item: item["until"], reverse=True,
        )
    if rule == "json_schema":
        return _json_schema(value, name)
    if rule == "conditions":
        return [_condition(item, f"{name}[{index}]") for index, item in enumerate(_list_field(value, name))]
    if rule == "effects":
        effects = text_field(value, name).lower()
        if effects not in EFFECTS:
            raise invalid(
                f"{name} must be one of: {', '.join(EFFECTS)}",
                "Use 'external' for anything that sends, publishes, deletes remotely or pays.",
            )
        return effects
    if rule == "secret_names":
        names = text_list(value, name)
        for secret in names:
            if not _SECRET_NAME_RE.fullmatch(secret):
                raise invalid(f"{name}: {secret!r} is not a vault secret name", "List names only, never values.")
        return names
    if rule == "timeout":
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_TIMEOUT_S:
            raise invalid(f"{name} must be a whole number of seconds from 1 to {MAX_TIMEOUT_S}")
        return value
    if rule == "keys":
        return list(dict.fromkeys(normalize_key(item) for item in _list_field(value, name)))
    if rule == "sha256":
        if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
            raise invalid(f"{name} must be a sha256 hex digest")
        return value
    raise AssertionError(f"no validator for field type {rule!r}")


def validate_content(kind: str, content: Any) -> dict[str, Any]:
    """Return the normalized content of one element, or raise ``invalid_schema``."""

    fields = CONTENT_FIELDS[kind]
    given = _object(content, "content", tuple(fields))
    defaults = OPTIONAL_DEFAULTS[kind]
    result: dict[str, Any] = {}
    for name, rule in fields.items():
        value = given.get(name)
        if value is None:
            if name not in defaults:
                raise invalid(
                    f"content.{name} is required for a {kind}", f"A {kind} needs: {', '.join(fields)}."
                )
            value = defaults[name]
        result[name] = _field(rule, value, f"content.{name}")
    if kind == KIND_RULE:
        _check_periods(result)
    return result


def parse_evidence(value: Any) -> tuple[str, str]:
    """Split ``episode:<id>``, ``note:<id>`` or ``file:<relative path>`` (``scheme://`` is accepted too)."""

    match = _EVIDENCE_RE.fullmatch(str(value or "").strip())
    target = match.group(2).removeprefix("//").strip() if match else ""
    if match is None or not target:
        raise WorldError(
            ERR_MISSING_EVIDENCE,
            f"evidence {str(value)[:120]!r} is not a reference",
            "Use episode:<id>, note:<id> or file:<path relative to the project>.",
        )
    return match.group(1), target


def title_of(kind: str, key: str, content: Mapping[str, Any]) -> str:
    summary = {KIND_RULE: "then", KIND_MAP_NODE: "purpose", KIND_PROCEDURE: "goal"}[kind]
    text = " ".join(str(content.get(summary, "")).split())
    return f"{key}: {text[:80].rstrip()}…" if len(text) > 80 else f"{key}: {text}"


def one_line(text: Any, limit: int | None = None) -> str:
    """Text without line breaks, cut to ``limit`` characters: stored text must not add lines to a brief."""

    line = " ".join(str(text).split())
    return line if limit is None or len(line) <= limit else line[: limit - 1].rstrip() + "…"


def estimate_tokens(text: str) -> int:
    """Tokens of a text, estimated on the high side so that a budget holds.

    Measured on 568 tool results read by claude-opus-5-6: 2.25 characters per
    token for ASCII (mostly JSON and identifiers) and 2.74 for Cyrillic.
    """

    ascii_chars = sum(1 for char in text if char.isascii())
    return -(-ascii_chars * 10 // 22) + -(-(len(text) - ascii_chars) * 10 // 26)
