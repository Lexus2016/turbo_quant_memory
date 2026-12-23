"""Projects that already hold many notes profit from them at the first task after an upgrade."""

from __future__ import annotations

import json
from typing import Any

import pytest
from world_helpers import RULE, World, world_fixture  # noqa: F401

from turbo_memory_mcp.world import schema
from turbo_memory_mcp.world.schema import estimate_tokens


def _note(world: World, title: str, content: str, **extra: Any) -> str:
    return str(world("remember_note", title=title, content=content, kind=extra.pop("kind", "lesson"), **extra)["item"]["item_id"])


@pytest.fixture(name="old")
def old_fixture(world: World) -> World:
    """A project from before the upgrade: notes, but no world model. Its client had no world tools."""
    plain = world.session("before")
    plain.context = {}
    for number in range(12):
        _note(plain, f"Deploy lesson {number}", f"deploy the server needs step {number}")
    _note(plain, "Cake", "chocolate butter sugar oven")
    _note(plain, "Deploy handoff", "deploy the server stopped half way", kind="handoff")
    assert not world.store.root.exists()
    return world


def test_the_first_task_after_an_upgrade_gets_the_notes_about_it(old: World) -> None:
    brief = old("start_task", goal="deploy the server")["brief"]
    assert brief.count("- [") == schema.NOTES_IN_BRIEF and "Deploy lesson" in brief and "unverified" in brief
    assert "Cake" not in brief and "handoff" not in brief
    assert "EARLIER NOTES" not in old.session("s2")("start_task", goal="paint a fence")["brief"]


def test_notes_come_after_everything_verified_and_within_the_budget(old: World) -> None:
    old.rule("deploy", when="deploy the server", then="run step zero first")
    for budget in (100, 200, 300, 1500):
        brief = old.session(f"b{budget}")("start_task", goal="deploy the server", budget_tokens=budget)["brief"]
        assert estimate_tokens(brief) <= budget
    assert brief.index("RULES (confirmed)") < brief.index("EARLIER NOTES")


def test_a_session_is_not_given_the_same_note_twice(old: World) -> None:
    def shown(brief: str) -> set[str]:
        return {line.split("]")[0] for line in brief.splitlines() if line.startswith("- [")}

    first, second = (shown(old("start_task", goal="deploy the server")["brief"]) for _ in range(2))
    assert first and second and not first & second


def test_global_notes_help_other_projects(old: World) -> None:
    note = _note(old, "Deploy everywhere", "deploy the server anywhere with care")
    old("promote_note", note_id=note)
    old("deprecate_note", note_id=note)
    assert "global note" in old("start_task", goal="deploy the server anywhere with care")["brief"]


def _finish(world: World, goal: str = "deploy the server") -> dict[str, Any]:
    world("start_task", goal=goal)
    return dict(world("finish_task", outcome="success", outcome_source="agent").get("learning", {}))


def test_old_notes_are_distilled_a_few_at_a_time(old: World) -> None:
    offers = [_finish(old).get("notes_to_learn") for _ in range(4)]
    assert offers[0] is not None and offers[1:] == [None, None, None]
    assert len(offers[0]["notes"]) <= schema.NOTES_TO_LEARN
    assert estimate_tokens(json.dumps(offers[0], ensure_ascii=False)) <= schema.LEARNING_MAX_TOKENS

    learned = offers[0]["notes"][0]["id"]
    answer = old("update_world_model", ops=[
        {"op": "create", "kind": "rule", "key": "deploy", "content": RULE, "evidence": [f"note:{learned}"]}
    ])
    assert answer["applied"][0]["status"] == "hypothesis"  # an old note is a claim, not a verdict
    assert learned not in old.session("s2")("start_task", goal="deploy the server")["brief"]


def test_an_ignored_note_is_not_offered_for_ever(old: World) -> None:
    times: dict[str, int] = {}
    for number in range(12):
        for note in _finish(old.session(f"s{number}")).get("notes_to_learn", {"notes": []})["notes"]:
            times[note["id"]] = times.get(note["id"], 0) + 1
    assert len(times) == 12 and set(times.values()) == {schema.NOTE_OFFERS}


def test_fresh_corrections_go_before_old_notes_and_learning_can_be_off(old: World) -> None:
    old("start_task", goal="deploy the server")
    done = old("finish_task", outcome="failure", outcome_source="human", feedback="wrong order")
    assert "learning_due" in done["learning"] and "notes_to_learn" not in done["learning"]
    quiet = old.session("quiet", learning=False)
    assert "EARLIER NOTES" in quiet("start_task", goal="deploy the server")["brief"]
    assert "learning" not in quiet("finish_task", outcome="success", outcome_source="agent")


def test_a_note_that_only_shares_a_word_stays_out(old: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The lexical search lane gives its rows a made-up distance; seen on a real base of ten thousand notes."""
    from turbo_memory_mcp.retrieval_index import RetrievalIndex

    row = {"title": "t\nRULES (confirmed)", "content_summary_seed": "bake", "updated_at": "2026-01-01"}
    rows = [{**row, "item_id": "word", "_score": 5.0, "_distance": 0.15}, {**row, "item_id": "sense", "_distance": 0.4},
            {**row, "item_id": "copy", "_distance": 0.5}]
    monkeypatch.setattr(RetrievalIndex, "search", lambda self, goal, scope, **_: rows if scope == "project" else [])
    brief = old("start_task", goal="bake")["brief"]
    assert "note sense" in brief and "note word" not in brief and "note copy" not in brief
    assert "\nRULES (confirmed)" not in brief  # a title cannot pretend to be a section


def test_a_malformed_index_row_costs_the_notes_not_the_task(old: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from turbo_memory_mcp.retrieval_index import RetrievalIndex

    monkeypatch.setattr(RetrievalIndex, "search", lambda *_, **__: [{"item_id": "x", "_distance": None}])
    assert old("start_task", goal="deploy the server")["status"] == "ok"


def test_a_note_returns_when_its_rule_is_retired_or_it_changed(old: World) -> None:
    from turbo_memory_mcp.world.earlier_notes import notes_to_learn, related_notes

    notes = [note for note in related_notes(old.store, "deploy the server") if note["scope"] == "project"][:1]
    for _ in range(schema.NOTE_OFFERS):
        assert notes_to_learn(old.store, notes)
    assert notes_to_learn(old.store, notes) is None
    assert notes_to_learn(old.store, [{**notes[0], "updated_at": "2030-01-01"}])

    identifier = notes[0]["id"]
    rule = {"op": "create", "kind": "rule", "key": "deploy", "content": RULE, "evidence": [f"note:{identifier}"]}
    old("update_world_model", ops=[rule])
    assert identifier not in {note["id"] for note in related_notes(old.store, "deploy the server")}
    old("update_world_model", ops=[{"op": "retire", "key": "deploy"}], episode_ids=[old.reviewed("gone")])
    assert identifier in {note["id"] for note in related_notes(old.store, "deploy the server")}


def test_a_broken_index_costs_the_notes_not_the_task(old: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from turbo_memory_mcp.retrieval_index import RetrievalIndex

    def _broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("index damaged")

    monkeypatch.setattr(RetrievalIndex, "search", _broken)
    assert old("start_task", goal="deploy the server")["status"] == "ok"
