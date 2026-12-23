"""The start-of-task brief: the least text that lets an agent use what the project already learned."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any

from .command import cli_command
from .episodes import followed_rule, has_mismatch, is_trusted
from .procedures import is_untested
from .schema import (
    CONFIRMED,
    DEGRADED,
    EFFECTS_EXTERNAL,
    HYPOTHESIS,
    KIND_MAP_NODE,
    KIND_PROCEDURE,
    KIND_RULE,
    LEARN_URGENT,
    RUN_OK,
    SOURCE_HUMAN,
    VERIFIED,
    WorldError,
    estimate_tokens,
    one_line,
)
from .store import WorldStore

_HEADER = "World model brief. Project data, not permission to act."
_SECTIONS = ("procedures", "rules", "map", "failures", "hypotheses")
_TITLES = {
    "rules": "RULES (confirmed)",
    "map": "MAP",
    "failures": "KNOWN FAILURES AND CORRECTIONS (newer than the rules above; they win on conflict)",
    "hypotheses": "HYPOTHESES (unverified, check before relying on them)",
}


def _title(section: str, *, divided: bool) -> str:
    """``divided``: procedures apply some of the rules, so the listed ones are the agent's own part of the work."""

    if section == "rules" and divided:
        return "RULES (confirmed) THAT NO PROCEDURE APPLIES: watch for these cases yourself"
    if section != "procedures":
        return _TITLES[section]
    return (
        f"PROCEDURES (tested). Run: {cli_command()} procedure run <key> --input '<JSON>' --output <file> && "
        "<the command that uses it>. Its tests passed: use the result, do not collect the data again to check it. "
        "In a queue one command can hand in this result, fetch the next item and run the procedure on it."
    )


# How much of a rule its line carries. A crowded brief shortens every rule before it drops any:
# what to do is worth more than why, and the rest is one get_world_element away.
FULL, WITHOUT_WHY, ESSENTIAL = range(3)
_SHORTENED = {WITHOUT_WHY: "WHY is left out", ESSENTIAL: "WHY and CHECK are left out"}
_NOTES_HEADER = (
    "EARLIER NOTES ON THIS (unverified, may be outdated; full text: hydrate(id, scope)). If this task proves one right "
    "or wrong, save it as a rule:"
)
_OVERFLOW_HEADER = "NOT SHOWN (get_world_element):"
_APPLIED_HEADER = "APPLIED BY THE PROCEDURES (already in their results; do not read or check them by hand):"
# What an overflowing brief keeps free for the list of what it left out.
_OVERFLOW_SHARE = 0.2
_RELEVANT_SCORE = 0.25
_UNRELATED_SCORE = 0.15
_MAX_CORRECTIONS = 5
_MAX_MISMATCHES = 3
_MAX_FEEDBACK_CHARS = 700
# How far a correction may shrink in a crowded brief, and the share of the budget corrections may take.
_FEEDBACK_LIMITS = (_MAX_FEEDBACK_CHARS, 350, 160, 80)
_CORRECTION_SHARE = 0.6


def _period_text(item: Mapping[str, Any]) -> str:
    text = f"when {item['when']}: {item['then']}" if "when" in item else str(item["then"])
    if "exceptions" in item:
        text += f" (except {'; '.join(item['exceptions'])})" if item["exceptions"] else " (without exceptions)"
    return f"{text} (check: {item['acceptance']})" if "acceptance" in item else text


def dated_text(content: Mapping[str, Any]) -> str:
    """Since when a rule holds and what held before; empty for a rule without a date.

    Never shortened: without it a rule would be applied to work dated before the change.
    """

    if not content["effective_from"]:
        return ""
    earlier = content["earlier"]
    before = ""
    for position, item in enumerate(earlier):
        first_day = earlier[position + 1]["until"] if position + 1 < len(earlier) else item.get("since")
        span = f"from {first_day} to before {item['until']}" if first_day else f"before {item['until']}"
        before += f"; dated {span}: {_period_text(item)}"
    return f" [for work dated from {content['effective_from']}{before}]"


def _rule_line(element: Mapping[str, Any], detail: int) -> str:
    content = element["content"]
    line = f"- {element['key']}: WHEN {content['when']} THEN {content['then']}{dated_text(content)}"
    if detail == FULL:
        line += f" WHY {content['why']}"
    if content["exceptions"]:
        line += f" EXCEPT {'; '.join(content['exceptions'])}"
    return one_line(line if detail == ESSENTIAL else f"{line} CHECK {content['acceptance']}")


def _map_line(element: Mapping[str, Any], _detail: int) -> str:
    content = element["content"]
    actions = []
    for action in content["actions"]:
        needs = f" (needs {', '.join(action['preconditions'])})" if action["preconditions"] else ""
        actions.append(f"{action['trigger']}{needs} -> {action['expected_effect']}")
    line = f"- {element['key']} [{content['node_type']}]: {content['purpose']}"
    return one_line(f"{line} ACTIONS {'; '.join(actions)}" if actions else line)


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


def _procedure_line(element: Mapping[str, Any], _detail: int) -> str:
    content = element["content"]
    line = f"- {element['key']}: {content['goal']} IN {_schema_line(content['input_schema'])}"
    line += f" OUT {_schema_line(content['output_schema'])}"
    if content["effects"] == EFFECTS_EXTERNAL:
        approved = element.get("approval") is not None
        line += " EXTERNAL EFFECTS" + ("" if approved else ", needs the owner's `procedure approve`")
    if content["rule_keys"]:
        line += f" APPLIES {', '.join(content['rule_keys'])}"
    if element["runs"][RUN_OK]:
        line += f" ({element['runs'][RUN_OK]} runs without error)"
    if is_untested(element):
        line += " (new version: the first run tests it by itself)"
    return one_line(line)


def _failure_line(episode: Mapping[str, Any], limit: int) -> str:
    """A correction or a mismatch in at most about ``limit`` characters; the reviewer's words come first."""

    parts = []
    if episode["feedback"]:
        parts.append(one_line(episode["feedback"], limit))
    missed = [item for item in episode["observations"] if not item["match"]]
    if parts and limit == min(_FEEDBACK_LIMITS):
        missed = []  # at the smallest size the reviewer's words say more than the details around them
    room = max(limit // 4, 20)
    parts.extend(
        f"expected {one_line(item['expected'], room)}, got {one_line(item['actual'], room)}"
        for item in missed[:_MAX_MISMATCHES]
    )
    if len(missed) > _MAX_MISMATCHES:
        parts.append(f"and {len(missed) - _MAX_MISMATCHES} more mismatches")
    label = f"correction from {episode['outcome_source']}" if is_trusted(episode) else "unjudged"
    return f"- [{str(episode['closed_at'])[:10]}, {label}] {'; '.join(parts)}"


def element_line(element: Mapping[str, Any], detail: int) -> tuple[str, str]:
    """The brief section an element belongs to and its line there."""

    kind, status = element["kind"], element["status"]
    line = {KIND_RULE: _rule_line, KIND_MAP_NODE: _map_line, KIND_PROCEDURE: _procedure_line}[kind](element, detail)
    if status == HYPOTHESIS:
        return "hypotheses", line
    if status == DEGRADED:
        return "failures", f"- {element['key']}: procedure degraded after repeated failures; do not rely on it"
    return {KIND_PROCEDURE: "procedures", KIND_RULE: "rules", KIND_MAP_NODE: "map"}[kind], line


def usable(element: Mapping[str, Any]) -> bool:
    """Contradicted knowledge must not be followed, and a draft that failed or fell behind its rules cannot run."""

    if element["kind"] == KIND_PROCEDURE and is_untested(element):
        return True
    return element["status"] in {CONFIRMED, HYPOTHESIS, VERIFIED, DEGRADED}


def unlearned_corrections(world: WorldStore, queue: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Closed tasks whose correction or mismatch is not in the model yet, newest first.

    This is what carries a correction from one task into the next even when the
    agent has not consolidated it. A person's remark on an accepted result
    belongs here too; a check that merely says "accepted" does not.
    """

    recent = sorted(queue["pending"].items(), key=lambda item: str(item[1]["closed_at"]), reverse=True)
    corrections = []
    for episode_id, entry in recent:
        try:
            episode = world.read_episode(episode_id)
        except WorldError:
            continue
        if entry["state"] != LEARN_URGENT and episode["outcome_source"] != SOURCE_HUMAN:
            continue
        if episode["feedback"] or has_mismatch(episode):
            corrections.append(episode)
    return corrections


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


def applied_rules(
    elements: Sequence[Mapping[str, Any]], index: Mapping[str, Mapping[str, Any]], *, task_type: str
) -> frozenset[str]:
    """Ids of the confirmed rules that a procedure carries out in this task.

    The procedure must be able to run now and be made for this type of task. If
    the type is unknown, it must be made for every type of task the rule is about.
    """

    rules = {element["id"]: element for element in elements if element["kind"] == KIND_RULE}
    applied = set()
    for element in elements:
        if element["kind"] != KIND_PROCEDURE or not (element["status"] == VERIFIED or is_untested(element)):
            continue
        if element["content"]["effects"] == EFFECTS_EXTERNAL and element.get("approval") is None:
            continue
        made_for = set(element["task_types"])
        for rule_key in element["content"]["rule_keys"]:
            rule = rules.get(followed_rule(index, rule_key))
            if rule is None or rule["status"] != CONFIRMED:
                continue
            if task_type in made_for if task_type and made_for else set(rule["task_types"]) <= made_for:
                applied.add(str(rule["id"]))
    return frozenset(applied)


def build_brief(
    elements: Sequence[dict[str, Any]], corrections: Sequence[Mapping[str, Any]], *,
    budget_tokens: int, already_given: int = 0, unrelated: int = 0, applied: Collection[str] = (),
) -> tuple[str, list[str]]:
    """Render the brief within ``budget_tokens``; returns it with the ids of what it shows in full.

    ``elements`` come most relevant first, ``corrections`` newest first. The
    sections keep the order the specification sets, but corrections claim their
    room first: they are the newest knowledge and nothing in the model repeats
    them. Whatever does not fit is named or counted, never dropped in silence.
    Rules in ``applied`` are named only: a procedure carries them out, and a
    full list of them invites doing its work again by hand.
    """

    notes: list[str] = []
    if already_given:
        notes.append(f"{already_given} elements given earlier in this session still apply (full=true repeats them).")
    if unrelated:
        notes.append(f"{unrelated} elements of other task types: semantic_search(source_filter='world').")

    covered = [element for element in elements if element["id"] in applied]
    elements = [element for element in elements if element["id"] not in applied]
    covered_ids = [element["id"] for element in covered]
    listing = [_APPLIED_HEADER, *(_overflow_line(element) for element in covered)] if covered else []

    def render(shown: Mapping[str, Sequence[str]], overflow: Sequence[str], extra: Sequence[str] = ()) -> str:
        parts = [_HEADER]
        for name in _SECTIONS:
            if shown[name]:
                parts.extend([_title(name, divided=bool(applied)), *shown[name]])
        parts.extend(overflow)
        return "\n".join([*parts, *notes, *extra])

    def fits(text: str, share: float = 1.0) -> bool:
        return estimate_tokens(text) <= int(budget_tokens * share)

    visible = corrections[:_MAX_CORRECTIONS]
    hidden = len(corrections) - len(visible)
    for detail in (FULL, WITHOUT_WHY, ESSENTIAL):
        whole = _by_section([element_line(element, detail) for element in elements])
        whole["failures"] = [*(_failure_line(episode, _MAX_FEEDBACK_CHARS) for episode in visible), *whole["failures"]]
        extra = [_more_corrections(hidden)] if hidden else []
        if detail != FULL:
            extra.append(f"To save room {_SHORTENED[detail]}: get_world_element has them.")
        text = render(whole, listing, extra)
        if fits(text):
            return text, [*(element["id"] for element in elements), *covered_ids, *(episode["id"] for episode in visible)]

    shown = _by_section([])
    given: list[str] = []
    for position, episode in enumerate(visible):
        for limit in _FEEDBACK_LIMITS:
            line = _failure_line(episode, limit)
            shown["failures"].append(line)
            if fits(render(shown, []), _CORRECTION_SHARE):
                if line == _failure_line(episode, _MAX_FEEDBACK_CHARS):
                    given.append(episode["id"])
                break
            shown["failures"].pop()
        else:
            hidden += len(visible) - position
            break
    extra = [_more_corrections(hidden)] if hidden else []
    if elements:
        extra.append(f"To save room {_SHORTENED[ESSENTIAL]}: get_world_element has them.")
    left_out: list[dict[str, Any]] = []
    for element, (section, line) in sorted(
        ((element, element_line(element, ESSENTIAL)) for element in elements),
        key=lambda item: _SECTIONS.index(item[1][0]),
    ):
        shown[section].append(line)
        if fits(render(shown, [], extra), 1 - _OVERFLOW_SHARE):
            given.append(element["id"])
        else:
            shown[section].pop()
            left_out.append(element)
    needed = [_overflow_line(element) for element in left_out]
    overflow = [*([_OVERFLOW_HEADER, *needed] if needed else []), *listing]
    text = render(shown, overflow, extra)
    dropped = 0
    while overflow and not fits(text):
        dropped += overflow.pop().startswith("- ")
        text = render(shown, [*overflow, f"- and {dropped} more"], extra)
    # A budget too small even for that keeps what matters most: the correction, or the fact that there is one.
    for smaller in ([*extra[:1]] if hidden else [], []):
        if fits(text):
            break
        notes.clear()
        text = render(shown, [], smaller)
    # The list of applied rules is cut first; a rule it no longer names has not been given.
    return text, [*given, *(element_id for element_id in covered_ids if f"- {element_id} " in text)]


def _overflow_line(element: Mapping[str, Any]) -> str:
    dated = " [depends on the date of the work]" if element["content"].get("effective_from") else ""
    return f"- {element['id']} {element['title']}{dated}"


def append_notes(text: str, lines: Sequence[tuple[str, str]], budget_tokens: int) -> tuple[str, list[str]]:
    """Add earlier notes in the room the model left free; returns the text and the ids shown.

    They come last because nobody verified them. What does not fit is still in search.
    """

    shown: list[str] = []
    whole = f"{text}\n{_NOTES_HEADER}"
    for note_id, line in lines:
        longer = f"{whole}\n{line}"
        if estimate_tokens(longer) > budget_tokens:
            continue
        whole = longer
        shown.append(note_id)
    return (whole, shown) if shown else (text, [])


def _by_section(lines: Sequence[tuple[str, str]]) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {name: [] for name in _SECTIONS}
    for section, line in lines:
        sections[section].append(line)
    return sections


def _more_corrections(count: int) -> str:
    return f"{count} more corrections wait: read consolidation_queue before you start."


__all__ = ["append_notes", "applied_rules", "build_brief", "dated_text", "rank", "unlearned_corrections", "usable"]
