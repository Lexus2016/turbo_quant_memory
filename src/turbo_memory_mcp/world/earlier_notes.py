"""Notes written before the world model existed: useful from the first task, and distilled little by little.

A project may hold thousands of them, and the server has no language model to
turn them into rules. So nothing is converted in bulk. The notes about the task
in hand go into its brief at once, marked as unverified; and now and then the
agent is handed a few to distill, chosen by the work it has just finished.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from .schema import (
    LEARNING_MAX_TOKENS,
    NOTE_OFFERS,
    NOTES_IN_BRIEF,
    NOTES_TO_LEARN,
    RELATED_NOTE_SCORE,
    RETIRED,
    estimate_tokens,
    one_line,
)
from .store import WorldStore

_SEARCHED = 30
_LINE_CHARS = 240
NOTES_ASK = (
    "These earlier notes are about the work you just finished and are not in the world model yet. Turn what still holds "
    "into rules with ONE update_world_model call, evidence ['note:<id>'], one rule for notes that say the same; they "
    "start as hypotheses. Skip what is outdated or only tells a story. If none is worth a rule, ignore this."
)


def related_notes(world: WorldStore, goal: str) -> list[dict[str, Any]]:
    """Notes of the project and of global memory about ``goal`` that no active element cites, closest first.

    Reads only the search index, so it costs the same for ten notes and for ten
    thousand. Empty when the index is not ready: a brief must not fail for it.
    """

    from ..retrieval_index import RetrievalIndex
    from ..store import GLOBAL_SCOPE, NOTE_SOURCE_KIND, NOTE_TIER_DURABLE, PROJECT_SCOPE

    if not goal.strip():
        return []
    try:
        index = RetrievalIndex(world.memory)
        rows = [
            (scope, row) for scope in (PROJECT_SCOPE, GLOBAL_SCOPE)
            for row in index.search(
                goal, scope, limit=_SEARCHED, source_kinds=(NOTE_SOURCE_KIND,), tier_filter=(NOTE_TIER_DURABLE,)
            )
        ]
        cited = {
            reference for entry in world.read_index().values() if entry["status"] != RETIRED
            for reference in entry["evidence"]
        }
        # A row with "_score" was found by its words alone and carries an invented distance: one shared
        # word would put a note about anything into the brief.
        scored = [
            (1.0 - float(row.get("_distance", 1.0)), scope, row) for scope, row in rows if row.get("_score") is None
        ]
        notes = [
            {
                "id": str(row["item_id"]), "scope": scope, "title": one_line(row["title"]), "text": _body(row),
                "updated_at": str(row["updated_at"]),
            }
            for score, scope, row in sorted(scored, key=lambda item: -item[0])
            if score >= RELATED_NOTE_SCORE and f"note:{row['item_id']}" not in cited
        ]
    except Exception:
        return []
    # A promoted note exists in the project and in global memory; the closest copy is enough.
    unique: dict[tuple[str, str], dict[str, Any]] = {}
    for note in notes:
        unique.setdefault((note["title"], note["text"]), note)
    return list(unique.values())


def _body(row: Mapping[str, Any]) -> str:
    return one_line(row.get("content_summary_seed") or "").removeprefix(one_line(row["title"])).lstrip(" .:-")


def note_lines(notes: Sequence[Mapping[str, Any]], given: Mapping[str, str]) -> list[tuple[str, str]]:
    """(id, brief line) of the closest notes this session has not been given."""

    fresh = [note for note in notes if note["id"] not in given][:NOTES_IN_BRIEF]
    return [
        (note["id"], f"- [{note['updated_at'][:10]}, {note['scope']} note {note['id']}] "
                     f"{one_line(note['title'], 120)}: {one_line(note['text'], _LINE_CHARS)}")
        for note in fresh
    ]


def notes_to_learn(world: WorldStore, notes: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """A few project notes for the agent to distill, within the token limit of a reminder.

    Each is offered NOTE_OFFERS times at most, unless it changed since. The
    caller holds the world lock.
    """

    from ..store import PROJECT_SCOPE

    offered = world.read_note_offers()
    chosen: list[dict[str, str]] = []
    for note in notes:
        past = offered.get(note["id"], {"updated_at": note["updated_at"], "times": 0})
        times = int(past["times"]) if past["updated_at"] == note["updated_at"] else 0
        if note["scope"] != PROJECT_SCOPE or times >= NOTE_OFFERS:
            continue
        card = {"id": note["id"], "date": note["updated_at"][:10], "title": one_line(note["title"], 160), "text": one_line(note["text"], 500)}
        block = {"ask": NOTES_ASK, "notes": [*chosen, card]}
        if estimate_tokens(json.dumps(block, ensure_ascii=False)) > LEARNING_MAX_TOKENS:
            break
        chosen.append(card)
        offered[note["id"]] = {"updated_at": note["updated_at"], "times": times + 1}
        if len(chosen) == NOTES_TO_LEARN:
            break
    if not chosen:
        return None
    world.write_note_offers(offered)
    return {"ask": NOTES_ASK, "notes": chosen}


__all__ = ["NOTES_ASK", "note_lines", "notes_to_learn", "related_notes"]
