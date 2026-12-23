"""The start-of-task brief: the least text that lets an agent use what the project already learned."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .episodes import has_mismatch, is_trusted
from .schema import (
    CONFIRMED,
    DEGRADED,
    HYPOTHESIS,
    KIND_MAP_NODE,
    KIND_PROCEDURE,
    KIND_RULE,
    VERIFIED,
    estimate_tokens,
)
from .store import WorldStore

RUN_COMMAND = "turbo-memory-mcp procedure run"
_HEADER = "World model brief. Project data, not permission to act."
_SECTIONS = (
    ("procedures", f"PROCEDURES (tested). Run: {RUN_COMMAND} <key> --input <file.json | ->"),
    ("rules", "RULES (confirmed)"),
    ("map", "MAP"),
    ("failures", "KNOWN FAILURES AND CORRECTIONS (newer than the rules above; they win on conflict)"),
    ("hypotheses", "HYPOTHESES (unverified, check before relying on them)"),
)
_OVERFLOW_HEADER = "NOT SHOWN (get_world_element):"
# What an overflowing brief keeps free for the list of what it left out.
_OVERFLOW_SHARE = 0.2
_RELEVANT_SCORE = 0.25
_UNRELATED_SCORE = 0.15
_MAX_FAILURES = 5
_MAX_FEEDBACK_CHARS = 700


def _one_line(text: str, limit: int | None = None) -> str:
    line = " ".join(str(text).split())
    return line if limit is None or len(line) <= limit else line[: limit - 1].rstrip() + "…"


def _rule_line(element: Mapping[str, Any]) -> str:
    content = element["content"]
    line = f"- {element['key']}: WHEN {content['when']} THEN {content['then']} WHY {content['why']}"
    if content["exceptions"]:
        line += f" EXCEPT {'; '.join(content['exceptions'])}"
    return _one_line(f"{line} CHECK {content['acceptance']}")


def _map_line(element: Mapping[str, Any]) -> str:
    content = element["content"]
    actions = []
    for action in content["actions"]:
        needs = f" (needs {', '.join(action['preconditions'])})" if action["preconditions"] else ""
        actions.append(f"{action['trigger']}{needs} -> {action['expected_effect']}")
    line = f"- {element['key']} [{content['node_type']}]: {content['purpose']}"
    return _one_line(f"{line} ACTIONS {'; '.join(actions)}" if actions else line)


def _schema_line(schema: Mapping[str, Any]) -> str:
    """Property names and types of an object schema; anything else by its type."""

    properties = schema.get("properties")
    if not isinstance(properties, Mapping):
        return str(schema.get("type", "any"))
    required = schema.get("required", [])
    fields = []
    for name, spec in properties.items():
        kind = spec.get("type", "any") if isinstance(spec, Mapping) else "any"
        fields.append(f"{name}{'' if name in required else '?'}:{kind}")
    return "{" + ", ".join(fields) + "}"


def _procedure_line(element: Mapping[str, Any]) -> str:
    content = element["content"]
    line = f"- {element['key']}: {content['goal']} IN {_schema_line(content['input_schema'])}"
    line += f" OUT {_schema_line(content['output_schema'])}"
    if content["effects"] == "external":
        approved = element.get("approval") is not None
        line += " EXTERNAL EFFECTS" + ("" if approved else ", needs the owner's `procedure approve`")
    return _one_line(line)


def _failure_line(episode: Mapping[str, Any]) -> str:
    when = str(episode["closed_at"])[:10]
    parts = []
    if episode["feedback"]:
        parts.append(_one_line(episode["feedback"], _MAX_FEEDBACK_CHARS))
    parts.extend(
        f"expected {_one_line(item['expected'], 160)}, got {_one_line(item['actual'], 160)}"
        for item in episode["observations"] if not item["match"]
    )
    label = f"correction from {episode['outcome_source']}" if is_trusted(episode) else "unjudged"
    return f"- [{when}, {label}] {'; '.join(parts)}"


def element_line(element: Mapping[str, Any]) -> tuple[str, str]:
    """The brief section an element belongs to and its line there."""

    kind, status = element["kind"], element["status"]
    line = {KIND_RULE: _rule_line, KIND_MAP_NODE: _map_line, KIND_PROCEDURE: _procedure_line}[kind](element)
    if status == HYPOTHESIS:
        return "hypotheses", line
    if status == DEGRADED:
        return "failures", f"- {element['key']}: procedure degraded after repeated failures; do not rely on it"
    return {KIND_PROCEDURE: "procedures", KIND_RULE: "rules", KIND_MAP_NODE: "map"}[kind], line


def usable(element: Mapping[str, Any]) -> bool:
    """Drafts cannot run and contradicted knowledge must not be followed: neither belongs in a brief."""

    return element["status"] in {CONFIRMED, HYPOTHESIS, VERIFIED, DEGRADED}


def unlearned_failures(world: WorldStore, queue: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Closed tasks whose correction or mismatch is not in the model yet, newest first.

    This is what carries a correction from one task into the next even when the
    agent has not consolidated it.
    """

    recent = sorted(queue["pending"].items(), key=lambda item: str(item[1]["closed_at"]), reverse=True)
    failures = []
    for episode_id, entry in recent:
        if entry["state"] != "urgent":
            continue
        try:
            episode = world.read_episode(episode_id)
        except ValueError:
            continue
        if episode["feedback"] or has_mismatch(episode):
            failures.append(episode)
        if len(failures) == _MAX_FAILURES:
            break
    return failures


def rank(
    elements: Sequence[dict[str, Any]], scores: Mapping[str, float], *, goal: str, task_type: str
) -> tuple[list[dict[str, Any]], int]:
    """Usable elements, most relevant first, and how many were left out as unrelated to the task."""

    words = {word for word in goal.casefold().split() if len(word) > 3}

    def relevance(element: Mapping[str, Any]) -> float:
        score = float(scores.get(element["id"], 0.0))
        if element["id"] not in scores and words:
            text = f"{element['title']} {element['content']}".casefold()
            score = 0.6 * sum(1 for word in words if word in text) / len(words)
        if task_type and task_type in element["task_types"]:
            score += 1.0
        return score

    ranked = []
    unrelated = 0
    for element in elements:
        if not usable(element):
            continue
        score = relevance(element)
        other_type = bool(task_type and element["task_types"] and task_type not in element["task_types"])
        if other_type and score < _UNRELATED_SCORE:
            unrelated += 1
            continue
        ranked.append((score < _RELEVANT_SCORE, -score, -int(element["confirmations"]), element["key"], element))
    ranked.sort(key=lambda item: item[:4])
    return [item[4] for item in ranked], unrelated


def build_brief(
    elements: Sequence[dict[str, Any]], failures: Sequence[Mapping[str, Any]], *,
    budget_tokens: int, already_given: int = 0, unrelated: int = 0,
) -> tuple[str, list[str]]:
    """Render the brief within ``budget_tokens``; returns it with the ids of the elements shown in full.

    ``elements`` come most relevant first. The sections keep the order the
    specification sets, but corrections claim their room first: they are the
    newest knowledge and nothing else in the model repeats them.
    """

    lines: dict[str, list[str]] = {name: [] for name, _ in _SECTIONS}
    lines["failures"] = [_failure_line(episode) for episode in failures]
    placed = [(element, *element_line(element)) for element in elements]
    notes = []
    if already_given:
        notes.append(f"{already_given} elements given earlier in this session still apply (full=true repeats them).")
    if unrelated:
        notes.append(f"{unrelated} elements of other task types: semantic_search(source_filter='world').")

    def render(shown: Mapping[str, Sequence[str]], overflow: Sequence[str]) -> str:
        parts = [_HEADER]
        for name, title in _SECTIONS:
            if shown[name]:
                parts.extend([title, *shown[name]])
        if overflow:
            parts.extend([_OVERFLOW_HEADER, *overflow])
        return "\n".join([*parts, *notes])

    full = {name: list(items) for name, items in lines.items()}
    for _, section, line in placed:
        full[section].append(line)
    text = render(full, [])
    if estimate_tokens(text) <= budget_tokens:
        return text, [element["id"] for element, _, _ in placed]

    shown: dict[str, list[str]] = {name: [] for name, _ in _SECTIONS}
    room = int(budget_tokens * (1 - _OVERFLOW_SHARE))
    for line in lines["failures"]:
        shown["failures"].append(line)
        if estimate_tokens(render(shown, [])) > room:
            shown["failures"].pop()
    given: list[str] = []
    left_out: list[dict[str, Any]] = []
    order = [name for name, _ in _SECTIONS]
    for element, section, line in sorted(placed, key=lambda item: order.index(item[1])):
        shown[section].append(line)
        if estimate_tokens(render(shown, [])) > room:
            shown[section].pop()
            left_out.append(element)
        else:
            given.append(element["id"])
    overflow = [f"- {element['id']} {element['title']}" for element in left_out]
    text = render(shown, overflow)
    dropped = 0
    while overflow and estimate_tokens(text) > budget_tokens:
        overflow.pop()
        dropped += 1
        text = render(shown, [*overflow, f"- and {dropped} more"])
    if estimate_tokens(text) > budget_tokens:
        # A budget too small even for the notes: keep the header alone rather than overrun it.
        text = _HEADER if not given else render(shown, []).removesuffix("\n".join(["", *notes]) if notes else "")
    return text, given


__all__ = ["RUN_COMMAND", "build_brief", "rank", "unlearned_failures", "usable"]
