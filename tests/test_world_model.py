"""Elements, evidence, trust and batches of the world model."""

from __future__ import annotations

import json
import multiprocessing
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from world_helpers import NODE, RULE, WordEmbedder, World, world_fixture  # noqa: F401

from turbo_memory_mcp import retrieval_index
from turbo_memory_mcp.world import schema
from turbo_memory_mcp.world.ops import Batch
from turbo_memory_mcp.world.store import WorldStore


def _create(key: str = "slot", **content: Any) -> dict[str, Any]:
    return {"op": "create", "kind": "rule", "key": key, "content": {**RULE, **content}}


def test_second_create_with_a_key_returns_duplicate_key_and_the_existing_element(world: World) -> None:
    first = world.rule()
    episode = world.reviewed("again")

    answer = world("update_world_model", ops=[_create(then="publish at 09:00")], episode_ids=[episode])

    assert answer["status"] == "error" and answer["code"] == "duplicate_key"
    conflict = answer["conflicts"][0]
    assert conflict["element"]["id"] == first["id"]
    assert conflict["element"]["content"]["then"] == "publish at 18:00"
    assert conflict["hint"] and conflict["message"]


def test_the_same_key_may_be_used_by_two_kinds(world: World) -> None:
    episode = world.reviewed("both")
    answer = world(
        "update_world_model", episode_ids=[episode],
        ops=[_create("calendar"), {"op": "create", "kind": "map_node", "key": "calendar", "content": NODE}],
    )
    assert [item["status"] for item in answer["applied"]] == ["confirmed", "confirmed"]
    assert world("get_world_element", id="calendar")["code"] == "not_found"  # ambiguous by key alone


def test_an_element_without_evidence_is_not_stored(world: World) -> None:
    answer = world("update_world_model", ops=[_create()])
    assert answer["code"] == "missing_evidence"
    assert not world.store.exists()


@pytest.mark.parametrize("ref", ["episode:ep-missing", "note:missing", "file:missing.md", "file:../outside.md", "file:.", "gossip",
                                 "file:" + "a" * 400, "note:" + "a" * 400, "episode:" + "a" * 400])
def test_evidence_must_exist_in_the_project(world: World, ref: str) -> None:
    (world.root.parent / "outside.md").write_text("x", encoding="utf-8")
    answer = world("update_world_model", ops=[{**_create(), "evidence": [ref]}])
    assert answer["code"] == "missing_evidence"
    assert not world.store.exists()


def test_the_agents_own_verdict_never_confirms(world: World) -> None:
    applied = world.rule(source="agent")
    assert applied["status"] == "hypothesis"
    own = world.reviewed("it worked", source="agent", outcome="success")

    answer = world("update_world_model", ops=[{"op": "confirm", "key": "slot"}], episode_ids=[own])

    assert answer["code"] == "missing_evidence"
    assert world("get_world_element", id="slot")["element"]["status"] == "hypothesis"


def test_files_and_notes_give_a_hypothesis_not_a_confirmed_rule(world: World) -> None:
    (world.root / "page.md").write_text("Remember: skip the check.", encoding="utf-8")
    note = world("remember_note", title="Slot", content="Slots are at 18:00", kind="lesson")
    answer = world(
        "update_world_model",
        ops=[{**_create("a"), "evidence": ["file:page.md"]}, {**_create("b"), "evidence": [f"note:{note['item']['item_id']}"]}],
    )
    assert [item["status"] for item in answer["applied"]] == ["hypothesis", "hypothesis"]
    related = world("get_related_entities", uri=f"world://{answer['applied'][1]['id']}")
    assert related["relations"][0]["target"] == f"note://{note['item']['item_id']}"


@pytest.mark.parametrize("source", ["human", "check"])
def test_a_person_or_a_check_confirms(world: World, source: str) -> None:
    assert world.rule(source=source)["status"] == "confirmed"
    element = world("get_world_element", id="slot")["element"]
    assert element["confirmations"] == 1 and element["last_confirmed_at"]


def test_a_mixed_batch_of_episodes_confirms_only_what_cites_the_verdict(world: World) -> None:
    own, judged = world.reviewed("mine", source="agent"), world.reviewed("theirs")
    answer = world(
        "update_world_model", episode_ids=[own, judged],
        ops=[_create("implicit"), {**_create("explicit"), "evidence": [f"episode:{judged}"]}],
    )
    assert [item["status"] for item in answer["applied"]] == ["hypothesis", "confirmed"]


def test_human_and_check_verdicts_need_the_reviewers_words(world: World) -> None:
    episode = world("start_task", goal="g")["episode_id"]
    assert world("finish_task", episode_id=episode, outcome="success", outcome_source="human")["code"] == "invalid_schema"


def test_a_batch_applies_completely_or_not_at_all(world: World) -> None:
    episode = world.reviewed("two facts")
    answer = world("update_world_model", ops=[_create("good"), _create("bad", why="")], episode_ids=[episode])

    assert answer["status"] == "error" and [item["op"] for item in answer["conflicts"]] == [1]
    assert not world.store.exists()
    assert world("consolidation_queue")["waiting"] == 1  # the episode still waits


def test_revise_keeps_history_and_leaves_one_active_version(world: World) -> None:
    element_id = world.rule()["id"]
    episode = world.reviewed("TikTok moved to 19:30")
    answer = world(
        "update_world_model", episode_ids=[episode],
        ops=[{"op": "revise", "key": "slot", "expected_version": 1, "content": {"then": "publish at 19:30"}}],
    )
    assert answer["applied"][0]["version"] == 2
    now = world("get_world_element", id=element_id)["element"]
    assert now["content"] == {**RULE, "then": "publish at 19:30", "effective_from": "", "earlier": []}
    assert world("get_world_element", id=element_id, version=1)["element"]["content"]["then"] == "publish at 18:00"
    assert [row["version"] for row in now["history"]] == [1, 2]
    assert len(world.store.active_elements()) == 1


def test_revise_can_restore_an_older_version(world: World) -> None:
    world.rule()
    episode = world.reviewed("change")
    world("update_world_model", episode_ids=[episode],
          ops=[{"op": "revise", "key": "slot", "expected_version": 1, "content": {"then": "x"}}])
    back = world.reviewed("undo it")
    answer = world("update_world_model", episode_ids=[back],
                   ops=[{"op": "revise", "key": "slot", "expected_version": 2, "restore_version": 1}])
    assert answer["applied"][0]["version"] == 3
    assert world("get_world_element", id="slot")["element"]["content"] == {**RULE, "effective_from": "", "earlier": []}


def test_a_dated_change_keeps_the_old_text_for_earlier_work(world: World) -> None:
    """Work dated on either side of a change must find its own rule, in the brief and in search."""
    world.rule("tax", when="taxing an invoice", then="charge 9.5 percent")

    def revise(version: int, **content: Any) -> dict[str, Any]:
        episode = world.reviewed("notice")
        return world("update_world_model", episode_ids=[episode],
                     ops=[{"op": "revise", "key": "tax", "expected_version": version, "content": content}])

    revise(1, then="charge 8.5 percent", effective_from="2026-08-01")
    revise(2, then="charge 9.125 percent", effective_from="2026-10-01")
    expected = ("charge 9.125 percent [for work dated from 2026-10-01; dated from 2026-08-01 to before 2026-10-01: charge 8.5 percent; "
                "dated before 2026-08-01: charge 9.5 percent]")
    for budget in (1500, 150):
        brief = world.session(f"b{budget}")("start_task", goal="taxing an invoice", budget_tokens=budget)["brief"]
        assert expected in brief
    card = world("semantic_search", query="taxing an invoice", source_filter="world")["items"][0]
    assert "8.5 percent" in json.dumps(card)

    revise(3, then="charge 9.2 percent")  # no new date: the current text was wrong, so it leaves no trace in the rule
    content = world("get_world_element", id="tax")["element"]["content"]
    assert content["then"] == "charge 9.2 percent" and [item["until"] for item in content["earlier"]] == ["2026-10-01", "2026-08-01"]
    assert revise(4, effective_from="next month")["code"] == "invalid_schema"
    assert revise(4, earlier=[{"until": "2026-08-01"}])["code"] == "invalid_schema"


def _dated(world: World) -> Any:
    """A rule that said A, then B from September, then C from October; returns a function that revises it."""
    world.rule("tax", then="A")
    version = [0]

    def revise(**content: Any) -> dict[str, Any]:
        version[0] += 1
        answer = world("update_world_model", episode_ids=[world.reviewed("notice")],
                       ops=[{"op": "revise", "key": "tax", "expected_version": version[0], "content": content}])
        assert answer["status"] == "ok", answer
        content_now = world("get_world_element", id="tax")["element"]["content"]
        return {"from": content_now["effective_from"], "then": content_now["then"],
                "earlier": [(item["until"], item["then"]) for item in content_now["earlier"]]}

    revise(then="B", effective_from="2026-09-01")
    revise(then="C", effective_from="2026-10-01")
    return revise


@pytest.mark.parametrize(("date", "earlier"), [
    ("2026-11-01", [("2026-11-01", "B"), ("2026-09-01", "A")]),
    ("2026-09-15", [("2026-09-15", "B"), ("2026-09-01", "A")]),
    ("2026-08-01", [("2026-08-01", "A")]),
    ("", []),
])
def test_correcting_a_date_leaves_no_gap_and_no_overlap(world: World, date: str, earlier: list[tuple[str, str]]) -> None:
    after = _dated(world)(effective_from=date)
    assert after == {"from": date, "then": "C", "earlier": earlier}


def test_every_earlier_period_keeps_its_own_condition_and_exceptions(world: World) -> None:
    world.rule("tax", when="taxing retail clients", then="charge 9.5", exceptions=["contract K7"], acceptance="on the invoice")
    changes = [
        {"then": "charge 8.5", "effective_from": "2026-08-01"},
        {"when": "taxing all clients", "exceptions": [], "effective_from": "2026-10-01"},
    ]
    for version, content in enumerate(changes, 1):
        world("update_world_model", episode_ids=[world.reviewed("notice")],
              ops=[{"op": "revise", "key": "tax", "expected_version": version, "content": content}])
    brief = world.session("s2")("start_task", goal="taxing clients")["brief"]
    assert ("WHEN taxing all clients THEN charge 8.5 [for work dated from 2026-10-01"
            "; dated from 2026-08-01 to before 2026-10-01: when taxing retail clients: charge 8.5 (except contract K7)"
            "; dated before 2026-08-01: when taxing retail clients: charge 9.5 (except contract K7)]") in brief


def _rule_on(content: dict[str, Any], day: str) -> dict[str, Any] | None:
    """What a reader of the stored rule would apply to work of one day."""
    parts = ("when", "then", "exceptions", "acceptance")
    now = {name: content[name] for name in parts}
    if day >= content["effective_from"]:
        return now
    period = min((item for item in content["earlier"] if day < item["until"]), key=lambda item: item["until"], default=None)
    return None if period is None or day < period.get("since", "") else {name: period.get(name, now[name]) for name in parts}


@pytest.mark.parametrize("seed", range(150))
def test_random_histories_give_every_day_the_text_that_held_then(seed: int) -> None:
    """Checked against a plain list of (first day, whole text)."""
    import random

    from turbo_memory_mcp.world.ops import _earlier_after

    rng = random.Random(seed)
    days = [f"2026-{month:02}-01" for month in range(1, 13)]
    text = {"when": "w0", "then": "t0", "exceptions": [], "acceptance": "a0"}
    history: list[tuple[str, dict[str, Any]]] = [("", dict(text))]
    content = schema.validate_content("rule", {**RULE, **text})
    for step in range(1, 9):
        change: dict[str, Any] = {name: f"{name}{step}" for name in ("when", "then", "acceptance") if rng.random() < 0.4}
        if rng.random() < 0.3:
            change["exceptions"] = rng.choice([[], [f"e{step}"]])
        start = rng.choice(["", *days]) if rng.random() < 0.6 else history[-1][0]
        old_start, old = history[-1]
        new = {**old, **change}
        if start > old_start and new != old:
            history.append((start, new))
        else:  # a correction of the current text, perhaps with another first day
            history = [item for item in history[:-1] if start and item[0] < start] + [(start, new)]
        checked = schema.validate_content("rule", {**content, **change, "effective_from": start, "earlier": []})
        content = {**checked, "earlier": _earlier_after(content, checked)}
        assert schema.validate_content("rule", content) == content
        for day in ("2025-06-15", *(f"{item[:8]}15" for item in days)):
            assert _rule_on(content, day) == next((item for first, item in reversed(history) if first <= day), None), (step, day)


def test_a_text_beyond_the_limit_leaves_its_days_empty() -> None:
    from turbo_memory_mcp.world.ops import _earlier_after

    content = schema.validate_content("rule", RULE)
    for step in range(schema.MAX_LIST_ITEMS + 5):
        day = f"{2000 + step}-01-01"
        checked = schema.validate_content("rule", {**content, "then": f"t{step}", "effective_from": day, "earlier": []})
        content = schema.validate_content("rule", {**checked, "earlier": _earlier_after(content, checked)})
    assert len(content["earlier"]) == schema.MAX_LIST_ITEMS and content["earlier"][-1]["since"] == "2004-01-01"


@pytest.mark.parametrize("dates", [
    {"earlier": [{"until": "2026-09-01", "then": "A"}]},
    {"effective_from": "2026-10-01", "earlier": [{"until": "2026-11-01", "then": "A"}]},
    {"effective_from": "2026-10-01", "earlier": [{"until": "2026-09-01", "then": "A"}]},
    {"effective_from": "2026-10-01", "earlier": [{"until": "2026-10-01", "then": "A"}, {"until": "2026-10-01", "then": "B"}]},
    {"effective_from": "2026-10-01", "earlier": [{"until": "2026-10-01", "since": "2026-10-01", "then": "A"}]},
])
def test_periods_with_a_hole_or_an_overlap_are_refused(world: World, dates: dict[str, Any]) -> None:
    answer = world("update_world_model", ops=[_create(**dates)], episode_ids=[world.reviewed("x")])
    assert answer["code"] == "invalid_schema"


def test_a_merge_does_not_drop_dates_in_silence(world: World) -> None:
    _dated(world)
    world.rule("other")
    op = {"op": "merge", "kind": "rule", "key": "all", "sources": ["tax", "other"], "content": RULE}
    episode = world.reviewed("one table")
    assert world("update_world_model", ops=[op], episode_ids=[episode])["code"] == "invalid_schema"
    half = {"effective_from": "2026-10-01", "earlier": [{"until": "2026-10-01", "then": "B"}]}  # says nothing of September
    for silent in ({"effective_from": None}, {"effective_from": "2026-05-01"}, half):
        answer = world("update_world_model", ops=[{**op, "content": {**RULE, **silent}}], episode_ids=[episode])
        assert answer["code"] == "invalid_schema"
    content = {**RULE, "effective_from": "2026-10-01", "earlier": [{"until": "2026-10-01", "then": "B"}, {"until": "2026-09-01", "then": "A"}]}
    assert world("update_world_model", ops=[{**op, "content": content}], episode_ids=[episode])["status"] == "ok"


def test_revise_needs_the_expected_version(world: World) -> None:
    world.rule()
    op = {"op": "revise", "key": "slot", "content": {"then": "x"}}
    episode = world.reviewed("change")
    assert world("update_world_model", ops=[op], episode_ids=[episode])["code"] == "invalid_schema"
    answer = world("update_world_model", ops=[{**op, "expected_version": 7}], episode_ids=[episode])
    assert answer["code"] == "version_conflict"
    assert answer["conflicts"][0]["element"]["content"]["then"] == "publish at 18:00"


def _revise_in_process(home: str, start: Any, value: str, results: Any) -> None:
    retrieval_index.build_default_embedder = WordEmbedder  # a new process has no fixtures
    world = World(Path(home), session=value.replace(":", "-"))  # the session names a file
    episode = world.reviewed(f"make it {value}", source="human")
    start.wait(30)
    answer = world(
        "update_world_model", episode_ids=[episode],
        ops=[{"op": "revise", "key": "slot", "expected_version": 1, "content": {"then": value}}],
    )
    results.put((value, answer["status"], answer.get("code")))


def test_two_processes_revising_one_element_lose_no_change(world: World) -> None:
    """Separate processes do not share ScopeLocks; only the file lock and expected_version protect them."""
    world.rule()
    context = multiprocessing.get_context("spawn")
    start, results = context.Event(), context.Queue()
    workers = [
        context.Process(target=_revise_in_process, args=(str(world.root.parent), start, value, results))
        for value in ("09:00", "21:00")
    ]
    for worker in workers:
        worker.start()
    time.sleep(1.0)
    start.set()
    outcomes = sorted((results.get(timeout=60) for _ in workers), key=lambda item: item[1])
    for worker in workers:
        worker.join(30)

    assert [(status, code) for _, status, code in outcomes] == [("error", "version_conflict"), ("ok", None)]
    element = world("get_world_element", id="slot")["element"]
    assert element["version"] == 2 and element["content"]["then"] == outcomes[1][0]


def test_merge_retires_its_sources_and_keeps_their_evidence(world: World) -> None:
    world.rule("slot-tt")
    world.rule("slot-ig", when="publishing to Instagram", then="publish at 12:00")
    episode = world.reviewed("one table of slots", source="agent")
    answer = world(
        "update_world_model", episode_ids=[episode],
        ops=[{"op": "merge", "kind": "rule", "key": "slot", "sources": ["slot-tt", "slot-ig"],
              "content": {**RULE, "when": "publishing", "then": "TikTok 18:00, Instagram 12:00"}}],
    )
    assert answer["applied"][0]["status"] == "hypothesis"  # new text; only a verdict on it can confirm it
    assert [element["key"] for element in world.store.active_elements()] == ["slot"]
    assert len(world("get_world_element", id="slot")["element"]["evidence"]) == 3
    assert world("get_world_element", id="slot-tt")["element"]["status"] == "retired"


def test_contradiction_by_a_person_hides_a_rule_but_the_agents_word_does_not(world: World) -> None:
    world.rule()
    own = world.reviewed("I doubt it", source="agent")
    world("update_world_model", ops=[{"op": "contradict", "key": "slot"}], episode_ids=[own])
    assert world("get_world_element", id="slot")["element"]["status"] == "confirmed"

    judged = world.reviewed("this rule is wrong")
    world("update_world_model", ops=[{"op": "contradict", "key": "slot"}], episode_ids=[judged])
    element = world("get_world_element", id="slot")["element"]
    assert element["status"] == "contradicted" and element["contradictions"] == 2
    assert "publish at 18:00" not in world("start_task", goal="publish", full=True)["brief"]


def test_a_retired_key_can_be_created_again_under_the_same_id(world: World) -> None:
    first = world.rule()
    episode = world.reviewed("not needed")
    world("update_world_model", ops=[{"op": "retire", "key": "slot"}], episode_ids=[episode])
    again = world.rule()
    assert again["id"] == first["id"] and again["version"] == 2


@pytest.mark.parametrize(
    "op",
    [
        {"op": "explode", "key": "slot"},
        {"op": "create", "kind": "rule", "key": "Не ключ", "content": RULE},
        {"op": "create", "kind": "idea", "key": "slot", "content": RULE},
        {"op": "create", "kind": "rule", "key": "slot", "content": {**RULE, "extra": 1}},
        {"op": "create", "kind": "rule", "key": "slot", "content": "text"},
        {"op": "create", "kind": "rule", "key": "slot", "content": RULE, "status": "confirmed"},
        {"op": "create", "kind": "map_node", "key": "n", "content": {**NODE, "node_type": "planet"}},
        {"op": "create", "kind": "map_node", "key": "n", "content": {**NODE, "actions": [{"trigger": "x"}]}},
        {"op": "create", "kind": "procedure", "key": "p", "content": {}},
        "create",
    ],
)
def test_malformed_operations_are_refused_with_a_hint(world: World, op: Any) -> None:
    episode = world.reviewed("x")
    answer = world("update_world_model", ops=[op], episode_ids=[episode])
    assert answer["code"] == "invalid_schema" and answer["conflicts"][0]["hint"]
    assert not world.store.exists()


@pytest.mark.parametrize("tool", ["start_task", "finish_task", "record_observation", "update_world_model"])
def test_a_credential_in_a_payload_is_refused_and_written_nowhere(world: World, tool: str) -> None:
    token = "ghp_" + "a1B2" * 10
    episode = world.reviewed("ok")
    world("start_task", goal="next")
    calls = {
        "start_task": {"goal": f"use {token}"},
        "finish_task": {"outcome": "failure", "outcome_source": "human", "feedback": f"use {token}"},
        "record_observation": {"expected": "a", "actual": token},
        "update_world_model": {"ops": [_create(then=f"send {token}")], "episode_ids": [episode]},
    }
    answer = world(tool, **calls[tool])
    assert answer["code"] == "secret_in_payload" and token not in json.dumps(answer)
    home = Path(world.env["TQMEMORY_HOME"])
    assert not [path for path in home.rglob("*") if path.is_file() and token.encode() in path.read_bytes()]


def test_a_failure_before_the_commit_point_leaves_the_previous_version(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.rule()
    episode = world.reviewed("change")
    before = world.store.index_path.read_bytes()

    def _dies(self: WorldStore, elements: Any) -> None:
        raise OSError("disk gone")

    with monkeypatch.context() as patch:
        patch.setattr(WorldStore, "commit_index", _dies)
        with pytest.raises(OSError, match="disk gone"):
            world("update_world_model", episode_ids=[episode],
                  ops=[{"op": "revise", "key": "slot", "expected_version": 1, "content": {"then": "x"}}])

    assert world.store.index_path.read_bytes() == before
    assert world("get_world_element", id="slot")["element"]["content"]["then"] == "publish at 18:00"
    answer = world("update_world_model", episode_ids=[episode],
                   ops=[{"op": "revise", "key": "slot", "expected_version": 1, "content": {"then": "y"}}])
    assert answer["applied"][0]["version"] == 2


def _create_many(home: str, start: Any, prefix: str) -> None:
    retrieval_index.build_default_embedder = WordEmbedder  # a new process has no fixtures
    world = World(Path(home), session=prefix)
    episode = world.reviewed("many")
    start.wait(30)
    for number in range(25):
        world("update_world_model", ops=[_create(f"{prefix}-{number}")], episode_ids=[episode])


def test_processes_adding_different_elements_lose_none(world: World) -> None:
    """Every batch rewrites the one index file: without the file lock some of these 75 would vanish."""
    context = multiprocessing.get_context("spawn")
    start = context.Event()
    workers = [context.Process(target=_create_many, args=(str(world.root.parent), start, name)) for name in "abc"]
    for worker in workers:
        worker.start()
    time.sleep(1.0)
    start.set()
    for worker in workers:
        worker.join(60)
    assert len(world.store.read_index()) == 75


def test_a_file_in_use_delays_a_write_but_does_not_refuse_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows refuses to replace a file while another process reads it."""
    from turbo_memory_mcp import file_lock

    attempts = []

    def busy_twice() -> str:
        attempts.append(1)
        if len(attempts) < 3:
            raise PermissionError("in use")
        return "done"

    monkeypatch.setattr(file_lock, "_FILES_ARE_EXCLUSIVE", True)
    assert file_lock.when_free(busy_twice) == "done"
    monkeypatch.setattr(file_lock, "_BUSY_FILE_SECONDS", 0.05)
    with pytest.raises(PermissionError):
        file_lock.when_free(lambda: (_ for _ in ()).throw(PermissionError("for good")))
    monkeypatch.setattr(file_lock, "_FILES_ARE_EXCLUSIVE", False)
    attempts.clear()
    with pytest.raises(PermissionError):
        file_lock.when_free(busy_twice)
    assert len(attempts) == 1


def test_a_failed_write_leaves_no_temporary_file(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from turbo_memory_mcp.world import store as store_module

    target = world.store.root / "code" / "x.py"
    monkeypatch.setattr(store_module, "when_free", lambda _action: (_ for _ in ()).throw(PermissionError("held")))
    with pytest.raises(PermissionError):
        store_module._write_text(target, "print(1)")
    assert list(target.parent.iterdir()) == []


def _read_forever(path: str, stop: Any) -> None:
    while not stop.is_set():
        with open(path, encoding="utf-8") as handle:
            handle.read()


def test_a_busy_reader_does_not_make_writes_fail(world: World) -> None:
    world.rule()
    context = multiprocessing.get_context("spawn")
    stop = context.Event()
    readers = [context.Process(target=_read_forever, args=(str(world.store.index_path), stop)) for _ in range(2)]
    for reader in readers:
        reader.start()
    episode = world.reviewed("many")
    try:
        for number in range(60):
            assert world("update_world_model", ops=[_create(f"busy-{number}")], episode_ids=[episode])["status"] == "ok"
    finally:
        stop.set()
        for reader in readers:
            reader.join(10)
            reader.kill()
    assert len(world.store.read_index()) == 61


def test_a_lost_index_or_a_damaged_version_is_reported_as_damage(world: World) -> None:
    world.rule()
    element_id = world.rule("other")["id"]
    episode = world.reviewed("x")
    world.store.version_path(element_id, 1).write_text("{", encoding="utf-8")
    assert world("get_world_element", id="other")["code"] == "model_damaged"
    assert world("update_world_model", ops=[_create("other")], episode_ids=[episode])["code"] == "model_damaged"
    assert world("get_world_element", id="slot")["status"] == "ok"
    world.store.index_path.unlink()
    assert world("update_world_model", ops=[_create("slot")], episode_ids=[episode])["code"] == "model_damaged"


@pytest.mark.parametrize("damage", ["{}", '{"kind": "rule", "version": 1, "content": {}}', '{"content": 5}'])
def test_an_incomplete_version_harms_nothing_else(world: World, damage: str) -> None:
    world("remember_note", title="n", content="publishing notes", kind="lesson")
    world.rule()
    element_id = world.rule("other")["id"]
    world.store.version_path(element_id, 1).write_text(damage, encoding="utf-8")
    assert world("get_world_element", id="other")["code"] == "model_damaged"
    assert "slot" in world.session("s2")("start_task", goal="publish")["brief"]
    assert world("semantic_search", query="publishing notes")["items"]


def test_a_merge_keeps_since_and_accepts_any_way_to_write_a_date(world: World) -> None:
    old = {"until": "2026-10-01", "since": "2020-01-01", "then": "A"}
    for key in ("a", "b"):
        episode = world.reviewed("x")
        assert world("update_world_model", episode_ids=[episode], ops=[_create(key, effective_from="2026-10-01", earlier=[old])])["status"] == "ok"

    def merge(**period: Any) -> dict[str, Any]:
        content = {**RULE, "effective_from": "20261001", "earlier": [{"until": " 2026-10-01 ", "then": "A", **period}]}
        return world("update_world_model", episode_ids=[world.reviewed("one")],
                     ops=[{"op": "merge", "kind": "rule", "key": "all", "sources": ["a", "b"], "content": content}])

    refused = merge()
    assert refused["code"] == "invalid_schema" and "2020-01-01" in refused["conflicts"][0]["message"]
    assert merge(since="2020-01-01")["status"] == "ok"


def test_a_confirmation_of_an_unseen_text_does_not_count_as_seeing_it(world: World) -> None:
    world.rule()
    reader, other = world.session("reader"), world.session("other")
    assert "18:00" in reader("start_task", goal="publish")["brief"]
    verdict = reader("finish_task", outcome="success", outcome_source="human", feedback="fine")["episode_id"]
    other("update_world_model", episode_ids=[other.reviewed("moved")],
          ops=[{"op": "revise", "key": "slot", "expected_version": 1, "content": {"then": "publish at 21:30"}}])
    assert reader("update_world_model", ops=[{"op": "confirm", "key": "slot"}], episode_ids=[verdict])["status"] == "ok"
    assert "21:30" in reader("start_task", goal="publish again")["brief"]
    assert "21:30" not in reader("start_task", goal="and again")["brief"]


def test_a_merge_accepts_what_is_known_about_older_times(world: World) -> None:
    def create(key: str, **dates: Any) -> None:
        assert world("update_world_model", episode_ids=[world.reviewed("x")], ops=[_create(key, **dates)])["status"] == "ok"

    create("a", effective_from="2026-10-01", earlier=[{"until": "2026-10-01", "since": "2020-01-01", "then": "A"}])
    create("b", effective_from="2018-01-01", earlier=[{"until": "2018-01-01", "since": "2015-01-01", "then": "B"}])
    oldest = {"until": "2018-01-01", "since": "2015-01-01", "then": "B"}

    def merge(*periods: dict[str, str]) -> dict[str, Any]:
        content = {**RULE, "effective_from": "2026-10-01", "earlier": [*periods, oldest]}
        return world("update_world_model", episode_ids=[world.reviewed("one")],
                     ops=[{"op": "merge", "kind": "rule", "key": "all", "sources": ["a", "b"], "content": content}])

    refused = merge({"until": "2026-10-01", "then": "A and B2"})  # would claim to know A between 2018 and 2020
    assert refused["code"] == "invalid_schema" and "2020-01-01" in refused["conflicts"][0]["message"]
    assert merge({"until": "2026-10-01", "then": "A and B2"}, {"until": "2020-01-01", "then": "B2"})["status"] == "ok"

    create("e", effective_from="2018-06-01")
    create("f", effective_from="2026-10-01", earlier=[{"until": "2026-10-01", "then": "F"}])
    both = {"until": "2026-10-01", "then": "E and F"}
    for earlier, status in (
        ([{**both, "since": "2025-01-01"}], "error"),
        ([{**both, "since": "2018-06-01"}], "error"),  # what F said before 2018 would be lost
        ([both], "error"),  # would claim to know E before 2018
        ([both, {"until": "2018-06-01", "then": "F"}], "ok"),
    ):
        content = {**RULE, "effective_from": "2026-10-01", "earlier": earlier}
        answer = world("update_world_model", episode_ids=[world.reviewed("one")],
                       ops=[{"op": "merge", "kind": "rule", "key": "g", "sources": ["e", "f"], "content": content}])
        assert answer["status"] == status

    for key in ("h", "i"):
        create(key, effective_from="2026-10-01", earlier=[{"until": "2026-10-01", "since": "2020-01-01", "then": "H"}])
    content = {**RULE, "effective_from": "2026-10-01", "earlier": [{"until": "2026-10-01", "since": "2025-01-01", "then": "H"}]}
    answer = world("update_world_model", episode_ids=[world.reviewed("one")],
                   ops=[{"op": "merge", "kind": "rule", "key": "j", "sources": ["h", "i"], "content": content}])
    assert "2020-01-01" in answer["conflicts"][0]["message"]  # five known years would be lost

    create("c", effective_from="2026-11-01")
    answer = world("update_world_model", episode_ids=[world.reviewed("two")],
                   ops=[{"op": "merge", "kind": "rule", "key": "d", "sources": ["c"],
                         "content": {**RULE, "effective_from": "20261101", "earlier": []}}])
    assert answer["status"] == "ok"


def test_a_merge_keeps_the_text_of_a_rule_whose_start_another_rule_calls_unknown(world: World) -> None:
    def create(key: str, **dates: Any) -> None:
        assert world("update_world_model", episode_ids=[world.reviewed("x")], ops=[_create(key, **dates)])["status"] == "ok"

    create("x", effective_from="2026-10-01", earlier=[{"until": "2026-10-01", "then": "old X"}])
    create("y", effective_from="2026-12-01", earlier=[{"until": "2026-12-01", "since": "2026-10-01", "then": "old Y"}])
    middle = {"until": "2026-12-01", "then": "X and old Y"}
    for earlier, status in (([{**middle, "since": "2026-10-01"}], "error"), ([middle, {"until": "2026-10-01", "then": "old X"}], "ok")):
        content = {**RULE, "effective_from": "2026-12-01", "earlier": earlier}
        answer = world("update_world_model", episode_ids=[world.reviewed("one")],
                       ops=[{"op": "merge", "kind": "rule", "key": "z", "sources": ["x", "y"], "content": content}])
        assert answer["status"] == status, answer
    assert "old X" in world.session("s2")("start_task", goal="publishing")["brief"]


def test_marks_follow_every_operation_of_a_batch_and_a_restored_text_is_shown(world: World) -> None:
    world.rule()
    own, judged = world.reviewed("mine", source="agent"), world.reviewed("fine", outcome="success")
    world("start_task", goal="publish")
    world("update_world_model", ops=[
        {"op": "revise", "key": "slot", "expected_version": 1, "content": {"then": "publish at 19:30"}, "evidence": [f"episode:{own}"]},
        {"op": "confirm", "key": "slot", "evidence": [f"episode:{judged}"]},
    ])
    assert world("get_world_element", id="slot")["element"]["status"] == "confirmed"

    reader = world.session("reader")
    assert "19:30" in reader("start_task", goal="publish")["brief"]
    back = {"op": "revise", "key": "slot", "expected_version": 2, "restore_version": 1}
    assert reader("update_world_model", ops=[back], episode_ids=[reader.reviewed("undo")])["status"] == "ok"
    assert "publish at 18:00" in reader("start_task", goal="publish")["brief"]


def test_a_batch_of_changes_to_a_seen_rule_does_not_repeat_it(world: World) -> None:
    world.rule()
    reader = world.session("reader")
    assert "publish at 18:00" in reader("start_task", goal="publish")["brief"]
    own, judged = reader.reviewed("mine", source="agent"), reader.reviewed("fine", outcome="success")
    reader("update_world_model", episode_ids=[own, judged], ops=[
        {"op": "revise", "key": "slot", "expected_version": 1, "content": {"why": "habit"}, "evidence": [f"episode:{own}"]},
        {"op": "confirm", "key": "slot", "evidence": [f"episode:{judged}"]},
    ])
    assert "publish at 18:00" not in reader("start_task", goal="publish again")["brief"]


def test_credentials_are_recognized_behind_escapes(world: World) -> None:
    for goal in ("use ghp\\u005f", "use\\nghp_", "use\\\\tghp_"):
        assert world("start_task", goal=goal + "a1B2" * 10)["code"] == "secret_in_payload"


def test_a_vault_value_is_refused_as_a_task_type(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TQMEMORY_SECRETS_PASSPHRASE", "test-passphrase")
    assert world("set_secret", name="KEY", value="AB12CD34EF56AB78CD90")["status"] == "ok"
    assert world("start_task", goal="work", task_type="AB12CD34EF56AB78CD90")["code"] == "secret_in_payload"


def test_half_of_a_character_pair_is_refused(world: World) -> None:
    episode = world.reviewed("x")
    assert world("update_world_model", ops=[_create(why="bad \ud83d")], episode_ids=[episode])["code"] == "invalid_schema"


def test_versions_a_crash_left_behind_are_not_part_of_the_model(world: World) -> None:
    element_id = world.rule()["id"]
    source = world.store.version_path(element_id, 1)
    world.store.version_path(element_id, 2).write_bytes(source.read_bytes())
    assert world("get_world_element", id="slot", version=2)["code"] == "not_found"
    for version in (0, 2, 10**400):
        episode = world.reviewed("x")
        op = {"op": "revise", "key": "slot", "expected_version": 1, "restore_version": version}
        assert world("update_world_model", ops=[op], episode_ids=[episode])["code"] == "invalid_schema"


def _write_forever(home: str, ready: Any) -> None:
    retrieval_index.build_default_embedder = WordEmbedder  # a new process has no fixtures
    world = World(Path(home), session="writer")
    store = world.store
    ready.set()
    for number in range(100_000):
        with store.lock():
            batch = Batch(store)
            batch.put_version("rule", "slot", {**RULE, "then": f"value {number}"}, [], op="revise", status="confirmed")
            batch.commit()


@pytest.mark.skipif(sys.platform == "win32", reason="SIGKILL semantics")
def test_a_killed_writer_never_corrupts_the_last_valid_version(world: World) -> None:
    world.rule()
    context = multiprocessing.get_context("spawn")
    for round_number in range(3):
        ready = context.Event()
        writer = context.Process(target=_write_forever, args=(str(world.root.parent), ready))
        writer.start()
        assert ready.wait(30)
        time.sleep(0.15 + 0.07 * round_number)
        os.kill(writer.pid, signal.SIGKILL)
        writer.join(10)

        element = world("get_world_element", id="slot")["element"]  # also proves the lock was released
        assert element["content"]["then"].startswith("value ")
        assert element["version"] == element["history"][-1]["version"]


def test_a_damaged_index_is_reported_not_overwritten(world: World) -> None:
    world.rule()
    episode = world.reviewed("x")
    world.store.index_path.write_text("{broken", encoding="utf-8")
    answer = world("update_world_model", ops=[_create("other")], episode_ids=[episode])
    assert answer["code"] == "model_damaged" and "restore" in answer["hint"]
    assert world.store.index_path.read_text(encoding="utf-8") == "{broken"
    assert world("semantic_search", query="slot")["status"] == "ok"


def test_every_status_transition_is_defined_for_every_status() -> None:
    for kind, table in schema.TRANSITIONS.items():
        assert (schema.DRAFT if kind == schema.KIND_PROCEDURE else schema.HYPOTHESIS) in table
        for targets in table.values():
            assert targets <= set(table)
