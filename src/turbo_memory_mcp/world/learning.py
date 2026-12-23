"""The learning loop as the client sees it: the ``learning`` block that rides on tool results."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from .brief import append_notes, applied_rules, build_brief, rank, unlearned_corrections
from .command import cli_command
from .earlier_notes import note_lines, notes_to_learn, related_notes
from .episodes import GOAL_FROM_CALL, is_trusted, open_episode, sweep_idle
from .procedures import is_untested
from .schema import (
    DEFAULT_BUDGET_TOKENS,
    DEGRADED,
    DRAFT,
    KIND_PROCEDURE,
    LEARN_DONE,
    LEARN_ROUTINE,
    LEARN_URGENT,
    LEARNING_BATCH,
    LEARNING_MAX_EPISODES,
    LEARNING_MAX_TOKENS,
    LEARNING_MIN_CALL_GAP,
    NOTES_EVERY_TASKS,
    OUTCOME_SUCCESS,
    PROCEDURE_ASKS,
    REPEATS_FOR_PROCEDURE,
    RETIRED,
    WorldError,
    estimate_tokens,
    one_line,
)
from .secret_guard import ensure_no_secrets
from .store import WorldStore, enqueue, now, parse_stamp, stamp

# Memory calls that belong to a task. Status, catalog and vault calls do not open one.
TASK_TOOLS = frozenset(
    {"semantic_search", "hydrate", "recent_context", "remember_note", "get_related_entities", "link_entities"}
)
# World-model calls that may carry a reminder. They never open an episode by themselves.
REMINDER_TOOLS = frozenset(
    {"start_task", "record_observation", "finish_task", "get_world_element", "save_procedure", "world_model_status"}
)
_ATTACH_LOCK_SECONDS = 2.0
# Marks a rule of which a session has seen the name but not the text.
NAMED_ONLY = "named:"
_ASK = (
    "Consolidate these finished tasks with ONE update_world_model(ops, episode_ids) call, before your final answer or "
    "between tasks. Save only what will hold next time. Prefer revise or merge; create only when nothing covers it. "
    "If nothing is worth keeping, pass ops=[]."
)
_PROCEDURE_HINT = (
    "Write it down as a program with save_procedure(manifest, code, tests): code that performs all the mechanical steps "
    "itself (it may run the same project commands you ran, through subprocess) and prints the finished result; rule_keys "
    "of the rules it applies; tests from items already accepted. Choose the input so that you can pass the item as you "
    "received it."
)
_NUMBER_RE = re.compile(r"\d+")
_QUOTED_RE = re.compile(r"\"[^\"]*\"|'[^']*'")


def pending_episodes(world: WorldStore, queue: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Episodes awaiting consolidation: urgent ones first, each group oldest first."""

    ordered = sorted(
        queue["pending"].items(), key=lambda item: (item[1]["state"] != LEARN_URGENT, str(item[1]["closed_at"]))
    )
    episodes = []
    for episode_id, _ in ordered:
        try:
            episodes.append(world.read_episode(episode_id))
        except ValueError:
            continue
    return episodes


def is_due(queue: Mapping[str, Mapping[str, Any]]) -> bool:
    states = [entry["state"] for entry in queue["pending"].values()]
    return LEARN_URGENT in states or states.count(LEARN_ROUTINE) >= LEARNING_BATCH


def due_block(world: WorldStore, queue: Mapping[str, Mapping[str, Any]]) -> dict[str, Any] | None:
    """The ``learning_due`` payload: a few episodes and what to do with them, within its token limit."""

    if not is_due(queue):
        return None
    episodes = pending_episodes(world, queue)[:LEARNING_MAX_EPISODES]
    if not episodes:
        return None
    for text_limit in (600, 300, 150, 80):
        block: dict[str, Any] = {
            "ask": _ASK,
            "episodes": [_episode_card(episode, text_limit) for episode in episodes],
            "waiting": len(queue["pending"]),
        }
        if _size(block) <= LEARNING_MAX_TOKENS:
            return block
    while len(block["episodes"]) > 1 and _size(block) > LEARNING_MAX_TOKENS:
        block["episodes"].pop()
    return block


def _size(block: Mapping[str, Any]) -> int:
    return estimate_tokens(json.dumps(block, ensure_ascii=False))


def _episode_card(episode: Mapping[str, Any], text_limit: int) -> dict[str, Any]:
    card: dict[str, Any] = {
        "episode_id": episode["id"], "goal": one_line(episode["goal"], min(text_limit, 160)),
        "outcome": episode["outcome"], "source": episode["outcome_source"],
    }
    if episode["feedback"]:
        card["feedback"] = one_line(episode["feedback"], text_limit)
    mismatches = [
        f"{item['element_id'] or 'no element'}: expected {one_line(item['expected'], text_limit // 2)}, "
        f"got {one_line(item['actual'], text_limit // 2)}"
        for item in episode["observations"] if not item["match"]
    ]
    if mismatches:
        card["mismatches"] = mismatches[:3]
    return card


def _step_signature(steps: Sequence[str]) -> tuple[str, ...]:
    """Steps with their data removed, so the same work on another item gives the same signature."""

    return tuple(_NUMBER_RE.sub("#", _QUOTED_RE.sub("*", " ".join(step.casefold().split()))) for step in steps)


def repeated_work(world: WorldStore) -> list[dict[str, Any]]:
    """Work done by hand that keeps succeeding and that no procedure covers yet.

    Two signs count: one sequence of steps that succeeded REPEATS_FOR_PROCEDURE
    times, and as many tasks of one type that a person or a check accepted,
    whatever steps they report. A rejection starts the count of its type again:
    while reviewers still correct the work, a program would be outdated at once.
    """

    groups: dict[tuple[str, tuple[str, ...]], list[dict[str, Any]]] = {}
    for episode in sorted(world.list_episodes(), key=lambda item: str(item["closed_at"] or item["last_activity_at"])):
        task_type, trusted = episode["task_type"], is_trusted(episode)
        if episode["outcome"] != OUTCOME_SUCCESS:
            if trusted:
                groups = {signature: done for signature, done in groups.items() if signature[0] != task_type}
            continue
        if episode.get("procedures_run"):
            continue
        if episode["steps"]:
            groups.setdefault((task_type, _step_signature(episode["steps"])), []).append(episode)
        if task_type and trusted:
            groups.setdefault((task_type, ()), []).append(episode)
    procedures = [
        entry for entry in world.read_index().values() if entry["kind"] == KIND_PROCEDURE and entry["status"] != RETIRED
    ]
    covered = {task_type for entry in procedures for task_type in entry["task_types"]}
    cited = {reference for entry in procedures for reference in entry["evidence"]}
    candidates: list[dict[str, Any]] = []
    named: set[str] = set()
    # A known sequence says more than a count, so it speaks for its task type.
    for (task_type, sequence), done in sorted(groups.items(), key=lambda item: (not item[0][1], -len(item[1]))):
        if len(done) < REPEATS_FOR_PROCEDURE or task_type in covered or task_type in named:
            continue
        if cited & {f"episode:{episode['id']}" for episode in done}:
            continue
        candidate: dict[str, Any] = {
            "task_type": task_type, "times": len(done), "accepted": all(is_trusted(episode) for episode in done),
            "hint": _PROCEDURE_HINT,
        }
        if sequence:
            candidate["steps"] = [one_line(step, 160) for step in done[-1]["steps"][:12]]
        if task_type:
            named.add(task_type)
        candidates.append(candidate)
    return candidates


def procedure_request(world: WorldStore, session: dict[str, Any], task_type: str) -> str | None:
    """What to do about a procedure before starting one more task of this kind, or None.

    It belongs to the start of a task: that is when the agent decides how to do
    the work. Asked at most PROCEDURE_ASKS times per session, so an agent that
    judged the work unfit for a program is left alone. Changes ``session``.
    """

    if not task_type:
        return None
    asked = session.setdefault("procedure_asked", {})
    drafts = sorted(
        entry["key"] for entry in world.read_index().values()
        if entry["kind"] == KIND_PROCEDURE and entry["status"] in {DRAFT, DEGRADED} and not is_untested(entry) and task_type in entry["task_types"]
    )
    if drafts:
        subject = f"draft:{','.join(drafts)}"
        request = (
            f"Procedure {', '.join(drafts)} does this work but cannot run until its tests pass. Before this task: read it "
            "with get_world_element(full=true), bring its code and tests in line with the current rules "
            "(save_procedure with expected_version, edits, add_tests); the next `procedure run` tests it."
        )
    else:
        work = next((item for item in repeated_work(world) if item["task_type"] == task_type), None)
        if work is None:
            return None
        subject = f"new:{task_type}"
        request = (
            f"The last {work['times']} tasks of this type were done by hand and "
            f"{'accepted' if work['accepted'] else 'went the same way'}. Before you do one more by hand: "
            f"{work['hint']} Then do this task with one command: `{cli_command()} procedure run <key> --input '<JSON>' --output <file>`, "
            "chained with && to the command that uses the file. Skip this only if the steps need judgement "
            "that code cannot make."
        )
    if int(asked.get(subject, 0)) >= PROCEDURE_ASKS:
        return None
    asked[subject] = int(asked.get(subject, 0)) + 1
    return request


def relevance_scores(world: WorldStore, goal: str) -> dict[str, float]:
    """Similarity of each indexed element to the goal. Empty when the index is not ready: ranking then uses words."""

    from ..retrieval_index import RetrievalIndex
    from ..store import PROJECT_SCOPE, WORLD_SOURCE_KIND

    if not goal.strip():
        return {}
    try:
        rows = RetrievalIndex(world.memory).search(goal, PROJECT_SCOPE, limit=200, source_kinds=(WORLD_SOURCE_KIND,))
    except Exception:
        return {}
    return {
        str(row["item_id"]): max(0.0, 1.0 - float(row.get("_distance", 1.0)))
        for row in rows if row.get("source_kind") == WORLD_SOURCE_KIND
    }


def compose_brief(
    world: WorldStore, queue: Mapping[str, Mapping[str, Any]], session: dict[str, Any], *,
    goal: str, task_type: str, budget_tokens: int, full: bool, notes: Sequence[Mapping[str, Any]] = (),
) -> tuple[str, int]:
    """The brief for a task, leaving out what this session already has. Records what was given in ``session``.

    Returns the text and how many new facts it holds.
    """

    elements = world.active_elements()
    ranked, unrelated = rank(elements, relevance_scores(world, goal) if elements else {}, goal=goal, task_type=task_type)
    given: dict[str, str] = {} if full else dict(session["given"])
    applied = applied_rules(ranked, world.read_index(), task_type=task_type)
    # A rule that was only named counts as given while a procedure applies it. Once none does, its text is due.
    fresh = [
        element for element in ranked if given.get(element["id"]) not in (
            {_state_mark(element), NAMED_ONLY + _state_mark(element)} if element["id"] in applied else {_state_mark(element)}
        )
    ]
    corrections = [episode for episode in unlearned_corrections(world, queue) if full or episode["id"] not in given]
    text, shown = build_brief(
        fresh, corrections, budget_tokens=budget_tokens, already_given=len(ranked) - len(fresh), unrelated=unrelated,
        applied=applied,
    )
    marks = {
        element["id"]: (NAMED_ONLY if element["id"] in applied else "") + _state_mark(element) for element in fresh
    }
    text, noted = append_notes(text, note_lines(notes, given), budget_tokens)
    given.update({shown_id: marks.get(shown_id, "seen") for shown_id in [*shown, *noted]})
    session["given"] = given
    return text, len(fresh) + len(corrections) + len(noted)


def _state_mark(element: Mapping[str, Any]) -> str:
    return f"{element['version']}:{element['status']}"


def attach(
    world: WorldStore, tool: str, kwargs: Mapping[str, Any], result: Any, context: Mapping[str, Any]
) -> Any:
    """Add the ``learning`` block to one tool result, opening an episode on the first call of a task.

    ``context`` identifies the client session. Text results get trailing lines.
    A hook payload is left alone: its shape belongs to the client. Any call
    keeps the session's open task alive.
    """

    learning = bool(context.get("learning", True))
    opens = learning and tool in TASK_TOOLS
    if not opens and not world.manifest_path.exists():
        return result
    carries = isinstance(result, str) or (isinstance(result, dict) and "hookSpecificOutput" not in result)
    block: dict[str, Any] = {}
    # Searched before the lock is taken: other sessions must not wait for it.
    notes = _notes_after(world, result, context) if learning and tool == "finish_task" else []
    # A short wait: the result is ready, and whoever hangs on the lock must not hold it back.
    with world.lock(timeout=_ATTACH_LOCK_SECONDS):
        session = begin_call(world, context)
        queue = world.read_queue()
        sweep_idle(world, queue)
        if session["open_episode"] in queue["open"]:
            queue["open"][session["open_episode"]] = stamp()
        elif opens and carries:
            goal = _safe_goal(world, kwargs.get("query") or kwargs.get("title") or "")
            text, facts = compose_brief(
                world, queue, session, goal=goal, task_type="", budget_tokens=DEFAULT_BUDGET_TOKENS, full=False,
            )
            episode = open_episode(world, queue, goal=goal, task_type="", goal_source=GOAL_FROM_CALL, session=session)
            if facts:
                block.update(episode_id=episode["id"], brief=text)
        if learning and carries and tool in (TASK_TOOLS | REMINDER_TOOLS):
            _add_reminder(world, queue, session, block)
            if notes and "learning_due" not in block:
                offer = notes_to_learn(world, notes)
                if offer is not None:
                    block["notes_to_learn"] = offer
                    session["notes_asked_at"] = session["episodes"]
        world.write_queue(queue)
        world.write_session(session)
    if not block:
        return result
    if isinstance(result, str):
        return f"{result}\n\n{render_block(block)}"
    return {**result, "learning": block}


def _notes_after(world: WorldStore, result: Any, context: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Earlier notes about the task that was just finished, once per NOTES_EVERY_TASKS tasks of a session."""

    if not isinstance(result, dict) or result.get("status") != "ok":
        return []
    session = world.read_session(str(context["session"]))
    asked_at = session.get("notes_asked_at")
    if asked_at is not None and int(session["episodes"]) - int(asked_at) < NOTES_EVERY_TASKS:
        return []
    return related_notes(world, str(world.read_episode(str(result["episode_id"]))["goal"]))


def _add_reminder(
    world: WorldStore, queue: Mapping[str, Mapping[str, Any]], session: dict[str, Any], block: dict[str, Any]
) -> None:
    if not reminder_allowed(session):
        return
    due = due_block(world, queue)
    if due is not None:
        block["learning_due"] = due
        session["due_at_call"] = session["calls"]


def _safe_goal(world: WorldStore, text: Any) -> str:
    """The goal of a task nobody named, from the call that opened it; empty if it holds a credential."""

    try:
        ensure_no_secrets(world, str(text))  # before the cut, which could leave most of a credential unrecognized
    except WorldError:
        return ""
    return one_line(str(text), 600)


def begin_call(world: WorldStore, context: Mapping[str, Any]) -> dict[str, Any]:
    """Count one call of a client session. The caller holds the lock and writes the session back."""

    session = world.read_session(str(context["session"]))
    session["client"] = context.get("client") or session["client"]
    session["calls"] = int(session["calls"]) + 1
    session["last_call_at"] = stamp()
    return session


def reminder_allowed(session: Mapping[str, Any]) -> bool:
    last = session["due_at_call"]
    return last is None or int(session["calls"]) - int(last) >= LEARNING_MIN_CALL_GAP


def render_block(block: Mapping[str, Any]) -> str:
    """The learning block as text, for results that are not JSON and for hooks."""

    parts = []
    if block.get("brief"):
        parts.append(f"[learning] episode {block['episode_id']}\n{block['brief']}")
    due = block.get("learning_due")
    if due is not None:
        lines = [f"[learning_due] {due['ask']}"]
        for card in due["episodes"]:
            detail = "; ".join(filter(None, [card.get("feedback", ""), *card.get("mismatches", [])]))
            lines.append(f"- {card['episode_id']} ({card['outcome']}, {card['source'] or 'unjudged'}) {card['goal']} {detail}")
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def mark_learned(world: WorldStore, queue: dict[str, dict[str, Any]], episode_ids: Sequence[str]) -> int:
    """Take processed episodes off the queue."""

    learned = 0
    for episode_id in episode_ids:
        episode = world.read_episode(episode_id)
        if episode["status"] != "closed" or episode["learning"] == LEARN_DONE:
            continue
        episode["learning"] = LEARN_DONE
        world.write_episode(episode)
        enqueue(queue, episode)
        learned += 1
    return learned


def purge_is_due(world: WorldStore) -> bool:
    """True at most once a day, tracked by the age of a marker file."""

    marker = world.root / ".purged"
    try:
        last = marker.read_text(encoding="utf-8")
    except OSError:
        last = ""
    if last and (now() - parse_stamp(last)).days < 1:
        return False
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(stamp(), encoding="utf-8")
    return True


__all__ = [
    "NAMED_ONLY",
    "attach",
    "begin_call",
    "compose_brief",
    "due_block",
    "is_due",
    "mark_learned",
    "pending_episodes",
    "procedure_request",
    "purge_is_due",
    "relevance_scores",
    "reminder_allowed",
    "render_block",
    "repeated_work",
]
