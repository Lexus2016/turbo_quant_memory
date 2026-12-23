"""The life of an episode: opened by the first call of a task, closed by a verdict, an exit or silence."""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping
from datetime import timedelta
from typing import Any

from .schema import (
    CONFIRMED,
    CONTRADICTED,
    EPISODE_IDLE_SECONDS,
    ERR_EPISODE_CLOSED,
    HYPOTHESIS,
    KIND_PROCEDURE,
    LEARN_NONE,
    LEARN_ROUTINE,
    LEARN_URGENT,
    OUTCOME_FAILURE,
    OUTCOME_SOURCES,
    OUTCOME_UNKNOWN,
    OUTCOMES,
    TRUSTED_SOURCES,
    WorldError,
    check_transition,
    invalid,
    text_field,
    text_list,
)
from .store import HISTORY_LIMIT, WorldStore, enqueue, new_episode_id, now, parse_stamp, stamp

GOAL_FROM_CALL = "call"
GOAL_FROM_PROMPT = "prompt"
GOAL_EXPLICIT = "task"


def is_trusted(episode: Mapping[str, Any]) -> bool:
    """Whether a person or an automatic check judged this task. The agent's own verdict never counts."""

    return episode["status"] == "closed" and episode["outcome_source"] in TRUSTED_SOURCES


def has_mismatch(episode: Mapping[str, Any]) -> bool:
    return any(not observation["match"] for observation in episode["observations"])


def open_episode(
    world: WorldStore, queue: dict[str, dict[str, Any]], *,
    goal: str, task_type: str, goal_source: str, session: dict[str, Any],
) -> dict[str, Any]:
    """Create and register an open episode. The caller holds the world lock and writes queue and session."""

    moment = stamp()
    episode: dict[str, Any] = {
        "id": new_episode_id(), "goal": goal, "goal_source": goal_source, "task_type": task_type,
        "status": "open", "session_id": session["id"], "client": session.get("client"),
        "used_elements": [], "observations": [], "steps": [],
        "outcome": None, "outcome_source": None, "feedback": "", "usage": {},
        "learning": LEARN_NONE, "started_at": moment, "last_activity_at": moment, "closed_at": None,
    }
    world.write_episode(episode)
    enqueue(queue, episode)
    session["open_episode"] = episode["id"]
    session["episodes"] = int(session["episodes"]) + 1
    return episode


def close_as_unknown(world: WorldStore, queue: dict[str, dict[str, Any]], episode: dict[str, Any]) -> None:
    """Close an episode nobody judged. A mismatch it recorded is still worth learning from."""

    episode.update(
        status="closed", outcome=OUTCOME_UNKNOWN, outcome_source=None, closed_at=stamp(),
        learning=LEARN_URGENT if has_mismatch(episode) else LEARN_NONE,
    )
    world.write_episode(episode)
    enqueue(queue, episode)


def sweep_idle(world: WorldStore, queue: dict[str, dict[str, Any]]) -> int:
    """Close episodes without a call for EPISODE_IDLE_SECONDS. Returns how many."""

    cutoff = now() - timedelta(seconds=EPISODE_IDLE_SECONDS)
    idle = [episode_id for episode_id, last in queue["open"].items() if parse_stamp(last) < cutoff]
    for episode_id in idle:
        _close_registered(world, queue, episode_id)
    return len(idle)


def close_session_episodes(world: WorldStore, queue: dict[str, dict[str, Any]], session_id: str) -> int:
    closed = 0
    for episode_id in list(queue["open"]):
        try:
            owner = world.read_episode(episode_id)["session_id"]
        except WorldError:
            queue["open"].pop(episode_id, None)
            continue
        if owner == session_id:
            _close_registered(world, queue, episode_id)
            closed += 1
    return closed


def _close_registered(world: WorldStore, queue: dict[str, dict[str, Any]], episode_id: str) -> None:
    try:
        episode = world.read_episode(episode_id)
    except WorldError:
        queue["open"].pop(episode_id, None)
        return
    if episode["status"] == "open":
        close_as_unknown(world, queue, episode)
    else:
        enqueue(queue, episode)


def same_result(expected: str, actual: str) -> bool:
    """Equality up to case, spacing and closing punctuation."""

    def plain(text: str) -> str:
        return " ".join(unicodedata.normalize("NFKC", text).casefold().split()).strip(" .!;,")

    return plain(expected) == plain(actual)


def observe(
    world: WorldStore, queue: dict[str, dict[str, Any]], episode_id: str,
    *, element_id: str | None, expected: str, actual: str,
) -> dict[str, Any]:
    """Append one observation to an open episode and return it."""

    episode = world.read_episode(episode_id)
    if episode["status"] != "open":
        raise WorldError(
            ERR_EPISODE_CLOSED, f"episode {episode_id} is closed", "Call start_task for the new task."
        )
    if element_id is not None:
        elements = world.read_index()
        element_id = world.resolve(elements, element_id)
    expected, actual = text_field(expected, "expected"), text_field(actual, "actual")
    observation = {
        "element_id": element_id, "expected": expected, "actual": actual,
        "match": same_result(expected, actual), "at": stamp(),
    }
    episode["observations"].append(observation)
    mark_used(episode, element_id)
    episode["last_activity_at"] = stamp()
    world.write_episode(episode)
    enqueue(queue, episode)
    return observation


def mark_used(episode: dict[str, Any], element_id: str | None) -> None:
    if element_id and element_id not in episode["used_elements"]:
        episode["used_elements"].append(element_id)


def _usage(value: Any) -> dict[str, int]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise invalid("usage must be an object of whole numbers, e.g. {'task_tokens': 5200, 'learning_tokens': 900}")
    usage = {}
    for name, amount in value.items():
        if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
            raise invalid(f"usage.{name} must be a non-negative whole number")
        usage[str(name)[:40]] = amount
    return usage


def finish(
    world: WorldStore, queue: dict[str, dict[str, Any]], episode_id: str, *,
    outcome: Any, outcome_source: Any, feedback: Any, usage: Any, steps: Any,
) -> dict[str, Any]:
    """Record the verdict on a task.

    An episode judged by a person or a check is final. One the agent judged, or
    one that closed by itself, still accepts a later human or check verdict:
    people often review a result after the work has stopped.
    """

    verdict = str(outcome or "").strip().lower()
    source = str(outcome_source or "").strip().lower()
    if verdict not in OUTCOMES:
        raise invalid(f"outcome must be one of: {', '.join(OUTCOMES)}")
    if source not in OUTCOME_SOURCES:
        raise invalid(f"outcome_source must be one of: {', '.join(OUTCOME_SOURCES)}")
    text = text_field(feedback, "feedback", required=False)
    if source in TRUSTED_SOURCES and not text:
        raise invalid(
            f"outcome_source={source} needs feedback",
            "Quote what the person or the check said. For your own judgement use outcome_source=agent.",
        )
    episode = world.read_episode(episode_id)
    if episode["status"] == "closed" and (is_trusted(episode) or source not in TRUSTED_SOURCES):
        raise WorldError(
            ERR_EPISODE_CLOSED, f"episode {episode_id} is already closed", "Call start_task for the new task."
        )
    moment = stamp()
    episode.update(
        status="closed", outcome=verdict, outcome_source=source, feedback=text, closed_at=moment, last_activity_at=moment,
    )
    if usage is not None:
        episode["usage"] = _usage(usage)
    if steps is not None:
        episode["steps"] = text_list(steps, "steps")
    if verdict == OUTCOME_FAILURE or has_mismatch(episode):
        episode["learning"] = LEARN_URGENT
    elif verdict == OUTCOME_UNKNOWN:
        episode["learning"] = LEARN_NONE
    else:
        episode["learning"] = LEARN_ROUTINE
    world.write_episode(episode)
    enqueue(queue, episode)
    return episode


def apply_observations(world: WorldStore, episode: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Count a closed episode's observations on the elements they name; returns the status changes.

    A verdict from a person or a check moves the status too. Without one the
    observation is only counted: the agent's own word confirms nothing.
    """

    named = [observation for observation in episode["observations"] if observation["element_id"]]
    if not named:
        return []
    elements = world.read_index()
    trusted = is_trusted(episode)
    changes: list[dict[str, Any]] = []
    touched = False
    for observation in named:
        element_id = observation["element_id"]
        entry = elements.get(element_id)
        if entry is None:
            continue
        if observation["match"] and not trusted:
            continue
        counter = "confirmations" if observation["match"] else "contradictions"
        entry[counter] = int(entry[counter]) + 1
        entry["updated_at"] = stamp()
        touched = True
        if not trusted:
            continue
        if observation["match"]:
            entry["last_confirmed_at"] = entry["updated_at"]
        if entry["kind"] == KIND_PROCEDURE:
            continue  # only tests and runs move a procedure
        target = CONFIRMED if observation["match"] else CONTRADICTED
        if entry["status"] == target or (observation["match"] and entry["status"] != HYPOTHESIS):
            continue
        set_status(entry, target, reason=f"observation in episode {episode['id']}")
        changes.append({"id": element_id, "key": entry["key"], "status": target})
    if touched:
        world.commit_index(elements)
    return changes


def set_status(entry: dict[str, Any], target: str, *, reason: str) -> None:
    """Move an element to ``target`` along an allowed transition and log it."""

    check_transition(entry["kind"], entry["status"], target)
    entry["status"] = target
    entry["updated_at"] = stamp()
    entry["history"] = [
        *entry.get("history", []),
        {"version": entry["version"], "status": target, "at": entry["updated_at"], "reason": reason},
    ][-HISTORY_LIMIT:]


__all__ = [
    "GOAL_EXPLICIT",
    "GOAL_FROM_CALL",
    "GOAL_FROM_PROMPT",
    "apply_observations",
    "close_as_unknown",
    "close_session_episodes",
    "finish",
    "has_mismatch",
    "is_trusted",
    "mark_used",
    "observe",
    "open_episode",
    "same_result",
    "set_status",
    "sweep_idle",
]
