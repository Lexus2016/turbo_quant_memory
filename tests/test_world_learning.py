"""The learning loop: automatic episodes, briefs, reminders, search and rebuilds."""

from __future__ import annotations

import asyncio
import json
import shutil
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from world_helpers import NODE, RULE, World, world_fixture  # noqa: F401

from turbo_memory_mcp import mcp_world
from turbo_memory_mcp.contracts import WORLD_TOOL_NAMES
from turbo_memory_mcp.mcp_app import build_server
from turbo_memory_mcp.mcp_world import WorldSession
from turbo_memory_mcp.migrations import detect_status
from turbo_memory_mcp.migrations.registry import Subsystem
from turbo_memory_mcp.tools.world import end_session_impl
from turbo_memory_mcp.world import episodes as episodes_module
from turbo_memory_mcp.world import schema
from turbo_memory_mcp.world import store as store_module
from turbo_memory_mcp.world.brief import build_brief
from turbo_memory_mcp.world.schema import estimate_tokens


def _later(monkeypatch: pytest.MonkeyPatch, delta: timedelta) -> None:
    real = store_module.now
    for module in (store_module, episodes_module):
        monkeypatch.setattr(module, "now", lambda: real() + delta)


def test_first_memory_call_of_a_task_opens_an_episode_with_a_brief(world: World) -> None:
    world.rule()
    later = world.session("s2")
    first = later("semantic_search", query="publish to TikTok")
    assert "publish at 18:00" in first["learning"]["brief"]
    episode = later.store.read_episode(first["learning"]["episode_id"])
    assert episode["status"] == "open" and episode["goal"] == "publish to TikTok"

    assert "learning" not in later("semantic_search", query="something else")  # the task goes on

    named = later("start_task", goal="publish the clip", task_type="Publishing")
    assert named["episode_id"] == episode["id"]  # start_task names the open episode, it does not add one
    assert later.store.read_episode(episode["id"])["task_type"] == "publishing"


def test_status_and_vault_calls_do_not_open_an_episode(world: World) -> None:
    for tool in ("health", "server_info", "list_scopes", "list_secrets"):
        assert "learning" not in world(tool)
    assert not world.store.manifest_path.exists()


def test_a_correction_reaches_the_next_brief_without_any_consolidation(world: World) -> None:
    world.reviewed("TikTok posts go out at 19:30, not 18:00")

    same_session = world("start_task", goal="next package")["brief"]
    other_session = world.session("s2")("start_task", goal="next package")["brief"]

    assert "19:30" in same_session and "19:30" in other_session
    assert "correction from human" in other_session


def test_an_observed_mismatch_with_a_human_verdict_drops_the_old_rule_at_once(world: World) -> None:
    world.rule()
    world("start_task", goal="publish")
    seen = world("record_observation", expected="slot 18:00 accepted", actual="rejected, use 19:30", element_id="slot")
    assert seen["result"] == "mismatch"
    done = world("finish_task", outcome="failure", outcome_source="human", feedback="TikTok is at 19:30 now")
    assert done["status_changes"] == [{"id": seen["element_id"], "key": "slot", "status": "contradicted"}]

    brief = world.session("s2")("start_task", goal="publish to TikTok")["brief"]
    assert "publish at 18:00" not in brief and "19:30" in brief


def test_a_checked_match_confirms_a_hypothesis_and_an_unjudged_one_does_not(world: World) -> None:
    world.rule(source="agent")
    for source, expected in (("agent", "hypothesis"), ("check", "confirmed")):
        world("start_task", goal="publish")
        world("record_observation", expected="Accepted.", actual="accepted", element_id="slot")
        world("finish_task", outcome="success", outcome_source=source, feedback="accepted")
        assert world("get_world_element", id="slot")["element"]["status"] == expected


@pytest.mark.parametrize("outcome", ["failure", "unknown"])
def test_a_match_confirms_nothing_unless_the_result_was_found_right(world: World, outcome: str) -> None:
    world.rule(source="agent")
    world("start_task", goal="publish")
    world("record_observation", expected="x", actual="x", element_id="slot")
    world("finish_task", outcome=outcome, outcome_source="human", feedback="everything is wrong")
    element = world("get_world_element", id="slot")["element"]
    assert (element["status"], element["confirmations"]) == ("hypothesis", 0)


@pytest.mark.parametrize(("actual", "before"), [("same", "hypothesis"), ("different", "hypothesis")])
def test_an_observation_speaks_only_for_the_version_it_was_made_on(world: World, actual: str, before: str) -> None:
    world.rule(source="agent")
    world("start_task", goal="publish")
    world("record_observation", expected="same", actual=actual, element_id="slot")
    other = world.session("s2")
    own = other.reviewed("rewrite", source="agent")
    other("update_world_model", episode_ids=[own],
          ops=[{"op": "revise", "key": "slot", "expected_version": 1, "content": {"then": "text nobody has seen"}}])
    outcome = "success" if actual == "same" else "failure"
    done = world("finish_task", outcome=outcome, outcome_source="human", feedback="verdict")
    assert "status_changes" not in done
    assert world("get_world_element", id="slot")["element"]["status"] == before


@pytest.mark.parametrize("removal", [{"op": "retire", "key": "slot"},
                                     {"op": "merge", "kind": "rule", "key": "all", "sources": ["slot"], "content": RULE}])
def test_a_correction_survives_when_its_rule_is_gone(world: World, removal: dict[str, Any]) -> None:
    world.rule()
    world("start_task", goal="publish")
    world("record_observation", expected="18:00", actual="19:45", element_id="slot")
    other = world.session("s2")
    other("update_world_model", ops=[removal], episode_ids=[other.reviewed("cleanup")])
    done = world("finish_task", outcome="failure", outcome_source="human", feedback="Use 19:45")
    assert done["status"] == "ok"
    assert "Use 19:45" in world.session("s3")("start_task", goal="publish")["brief"]


def test_an_unknown_verdict_is_no_verdict(world: World) -> None:
    episode = world.reviewed("not looked yet", outcome="unknown")
    answer = world("update_world_model", episode_ids=[episode],
                   ops=[{"op": "create", "kind": "rule", "key": "slot", "content": RULE}])
    assert answer["applied"][0]["status"] == "hypothesis"
    assert world("update_world_model", ops=[{"op": "confirm", "key": "slot"}], episode_ids=[episode])["status"] == "error"


def test_a_persons_remark_on_an_accepted_result_reaches_the_next_brief(world: World) -> None:
    world.reviewed("fine, but next time use 19:30", outcome="success")
    world.reviewed("accepted: true", outcome="success", source="check")
    brief = world.session("s2")("start_task", goal="publish")["brief"]
    assert "next time use 19:30" in brief and "accepted: true" not in brief


def test_the_same_verdict_counts_once(world: World) -> None:
    world.rule()
    world("start_task", goal="publish")
    world("record_observation", expected="a", actual="b", element_id="slot")
    episode = world("finish_task", outcome="success", outcome_source="agent")["episode_id"]
    assert world("get_world_element", id="slot")["element"]["contradictions"] == 1
    world("finish_task", episode_id=episode, outcome="failure", outcome_source="human", feedback="wrong")
    element = world("get_world_element", id="slot")["element"]
    assert (element["contradictions"], element["status"]) == (1, "contradicted")

    judged = world.reviewed("it is right after all")
    for _ in range(3):
        world("update_world_model", ops=[{"op": "confirm", "key": "slot"}], episode_ids=[judged])
    assert world("get_world_element", id="slot")["element"]["confirmations"] == 2


def test_an_unjudged_mismatch_is_urgent_and_an_unjudged_match_counts_nothing(world: World) -> None:
    world.rule(source="agent")
    for actual, state in (("same", "routine"), ("other", "urgent")):
        world("start_task", goal="publish")
        world("record_observation", expected="same", actual=actual, element_id="slot")
        assert world("finish_task", outcome="success", outcome_source="agent")["learning_state"] == state
    element = world("get_world_element", id="slot")["element"]
    assert (element["confirmations"], element["contradictions"]) == (0, 1)


def test_a_credential_in_a_search_query_never_becomes_a_goal(world: World) -> None:
    token = "ghp_" + "a1B2" * 10
    world("semantic_search", query=f"use {token}")
    files = [path for path in world.store.root.rglob("*") if path.is_file()]
    assert files and not any(token in path.read_text(encoding="utf-8") for path in files)


@pytest.mark.parametrize(("tool", "length"), [("semantic_search", 600), ("start_task", 2000)])
def test_a_credential_across_the_cut_of_a_goal_is_not_stored(world: World, tool: str, length: int) -> None:
    text = "x" * (length - 36) + " ghp_" + "a1B2" * 9
    world(tool, **({"query": text} if tool == "semantic_search" else {"goal": text, "format": "hook"}))
    files = [path for path in world.store.root.rglob("*") if path.is_file()]
    assert not any("ghp_" in path.read_text(encoding="utf-8") for path in files)


def test_the_daily_cleanup_keeps_a_busy_task_open(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    episode = world("semantic_search", query="long work") and next(iter(world.store.read_queue()["open"]))
    other = world.session("s2")
    real = store_module.now
    for minutes in (20, 40, 60):
        for module in (store_module, episodes_module):
            monkeypatch.setattr(module, "now", lambda minutes=minutes: real() + timedelta(minutes=minutes))
        world("semantic_search", query="more")
    (world.store.root / ".purged").unlink(missing_ok=True)
    other("start_task", goal="new")
    assert world.store.read_episode(episode)["status"] == "open"


def test_clients_without_the_model_see_no_links_into_it(world: World) -> None:
    note = world("remember_note", title="Slot", content="publishing slots", kind="lesson")["item"]["item_id"]
    world("update_world_model", ops=[{"op": "create", "kind": "rule", "key": "r", "content": RULE, "evidence": [f"note:{note}"]}])
    plain = world.session("plain")
    plain.context = {}
    calls = {"semantic_search": {"query": "publishing slots"}, "recent_context": {}, "get_related_entities": {"uri": f"note://{note}"}}
    for tool, kwargs in calls.items():
        assert "world://" in json.dumps(world(tool, **kwargs)) and "world://" not in json.dumps(plain(tool, **kwargs))


def test_a_verdict_counted_as_observation_is_not_counted_again_by_confirm(world: World) -> None:
    world.rule()
    world("start_task", goal="publish")
    world("record_observation", expected="a", actual="a", element_id="slot")
    episode = world("finish_task", outcome="success", outcome_source="check", feedback="ok")["episode_id"]
    world("update_world_model", ops=[{"op": "confirm", "key": "slot"}], episode_ids=[episode])
    assert world("get_world_element", id="slot")["element"]["confirmations"] == 2


def test_an_element_with_a_task_type_named_confirmed_is_not_trusted(world: World) -> None:
    from turbo_memory_mcp.world.mirror import is_trusted_row

    assert is_trusted_row({"tags": ["rule", "confirmed"]})
    assert not is_trusted_row({"tags": ["rule", "hypothesis", "confirmed"]})


def test_long_corrections_are_shortened_or_counted_never_dropped(world: World) -> None:
    world("start_task", goal="t")
    for number in range(12):
        world("record_observation", expected=f"{number} " + "очікування " * 40, actual="дійсність " * 40)
    world("finish_task", outcome="failure", outcome_source="human", feedback="Use 19:45 " + "довге пояснення " * 60)
    reader = world.session("s2")
    small = reader("start_task", goal="t", budget_tokens=200)["brief"]
    assert "Use 19:45" in small and estimate_tokens(small) <= 200
    later = reader("start_task", goal="t")["brief"]
    assert "Use 19:45" in later and "9 more mismatches" in later  # it was cut before, so it comes again in full
    assert "Use 19:45" not in reader("start_task", goal="t")["brief"]

    for number in range(8):
        world.reviewed(f"correction {number}")
    assert "4 more corrections wait" in world.session("s3")("start_task", goal="t")["brief"]


@pytest.mark.parametrize("tool", ["get_world_element", "world_model_status", "consolidation_queue", "health"])
def test_any_call_keeps_the_task_alive(world: World, monkeypatch: pytest.MonkeyPatch, tool: str) -> None:
    world.rule()
    episode = world("start_task", goal="long work")["episode_id"]
    real = store_module.now
    for minutes in (20, 40):
        for module in (store_module, episodes_module):
            monkeypatch.setattr(module, "now", lambda minutes=minutes: real() + timedelta(minutes=minutes))
        world(tool, **({"id": "slot"} if tool == "get_world_element" else {}))
    assert world.store.read_episode(episode)["status"] == "open"


def test_clients_without_the_model_get_the_same_results_as_before(world: World) -> None:
    world("remember_note", title="TikTok", content="publishing notes", kind="lesson")
    plain = world.session("plain")
    plain.context = {}
    before = plain("semantic_search", query="publishing to TikTok"), plain("lint_knowledge_base")["summary"]
    world.rule()
    world("semantic_search", query="warm the index")
    after = plain("semantic_search", query="publishing to TikTok"), plain("lint_knowledge_base")["summary"]
    assert after == before


def test_world_rows_missing_from_the_index_are_repaired(world: World) -> None:
    world.rule()
    world.rule("naming", then="use the week number")
    world("remember_note", title="n", content="c", kind="lesson")
    from turbo_memory_mcp.retrieval_index import RetrievalIndex

    index = RetrievalIndex(world.store.memory)
    index.delete_items("project", [world("get_world_element", id="slot")["element"]["id"]])
    found = world("semantic_search", query="publishing to TikTok", source_filter="world")["items"]
    assert "slot" in {item["title"].split(":")[0] for item in found}


def test_a_damaged_model_opens_no_stray_episodes(world: World) -> None:
    world.rule()
    before = len(world.store.list_episodes())
    world.store.index_path.write_text('{"elements": {"rule-x": {}}}', encoding="utf-8")
    reader = world.session("s2")
    for _ in range(3):
        assert reader("semantic_search", query="q")["status"] == "ok"
        assert reader("start_task", goal="q")["code"] == "model_damaged"
    assert len(world.store.list_episodes()) == before


def test_a_held_lock_delays_a_search_only_briefly(world: World) -> None:
    import threading
    import time

    world.rule()
    release, held = threading.Event(), threading.Event()

    def _hold() -> None:
        with world.store.lock():
            held.set()
            release.wait(30)

    holder = threading.Thread(target=_hold)
    holder.start()
    held.wait(5)
    began = time.monotonic()
    result = world.session("s2")("semantic_search", query="q")
    took = time.monotonic() - began
    release.set()
    holder.join()
    assert result["status"] == "ok" and "learning" not in result and took < 5


def test_observations_on_a_closed_episode_are_refused(world: World) -> None:
    episode = world.reviewed("done")
    answer = world("record_observation", episode_id=episode, expected="a", actual="b")
    assert answer["code"] == "episode_closed" and answer["hint"]
    again = world("finish_task", episode_id=episode, outcome="success", outcome_source="human", feedback="x")
    assert again["code"] == "episode_closed"


def test_a_late_human_verdict_replaces_the_agents_own(world: World) -> None:
    episode = world.reviewed("looks fine", source="agent", outcome="success")
    late = world("finish_task", episode_id=episode, outcome="failure", outcome_source="human", feedback="it was wrong")
    assert late["status"] == "ok" and late["learning_state"] == "urgent"


def test_silence_closes_an_episode_as_unknown(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    episode = world("start_task", goal="abandoned")["episode_id"]
    _later(monkeypatch, timedelta(minutes=29))
    world("world_model_status")
    assert world.store.read_episode(episode)["status"] == "open"
    _later(monkeypatch, timedelta(minutes=31))
    world.session("s2")("start_task", goal="new")
    closed = world.store.read_episode(episode)
    assert (closed["status"], closed["outcome"], closed["learning"]) == ("closed", "unknown", "none")


def test_the_end_of_a_session_closes_its_own_episodes_only(world: World) -> None:
    mine, theirs = world("start_task", goal="a")["episode_id"], world.session("s2")("start_task", goal="b")["episode_id"]
    end_session_impl(context=world.context, cwd=world.root, environ=world.env)
    assert world.store.read_episode(mine)["outcome"] == "unknown"
    assert world.store.read_episode(theirs)["status"] == "open"


@pytest.mark.parametrize("closed_by", ["session_end", "silence"])
def test_an_episode_that_closed_by_itself_still_takes_the_agents_work(
    world: World, monkeypatch: pytest.MonkeyPatch, closed_by: str
) -> None:
    rule = world.rule(source="agent")["id"]
    episode = world("start_task", goal="one process per call")["episode_id"]
    if closed_by == "session_end":
        end_session_impl(context=world.context, cwd=world.root, environ=world.env)
    else:
        _later(monkeypatch, timedelta(minutes=31))
    later = world.session("next-process")
    later("start_task", goal="another task")
    assert world.store.read_episode(episode)["status"] == "closed"

    nameless = world.session("third-process")("finish_task", outcome="success", outcome_source="agent")
    assert nameless["status"] == "error"
    seen = later("record_observation", episode_id=episode, expected="a", actual="b", element_id=rule)
    assert seen["result"] == "mismatch"
    assert world.store.read_episode(episode)["status"] == "closed"
    done = later("finish_task", episode_id=episode, outcome="success", outcome_source="agent")
    assert done["status"] == "ok" and done["learning_state"] == "urgent"
    entry = world.store.read_index()[rule]
    assert (entry["status"], entry["contradictions"]) == ("hypothesis", 1)

    again = later("finish_task", episode_id=episode, outcome="success", outcome_source="agent")
    assert again["code"] == "episode_closed"
    observed = later("record_observation", episode_id=episode, expected="a", actual="b")
    assert observed["code"] == "episode_closed"


def test_a_matching_observation_after_the_close_keeps_the_learning_state(world: World) -> None:
    episode = world("start_task", goal="t")["episode_id"]
    end_session_impl(context=world.context, cwd=world.root, environ=world.env)
    later = world.session("next-process")
    later("record_observation", episode_id=episode, expected="a", actual="b")
    later("record_observation", episode_id=episode, expected="c", actual="c")
    stored = world.store.read_episode(episode)
    assert (stored["learning"], len(stored["observations"])) == ("urgent", 2)


def test_unfinished_learning_continues_in_the_next_session(world: World) -> None:
    episode = world.reviewed("use 19:30")
    end_session_impl(context=world.context, cwd=world.root, environ=world.env)
    fresh = world.session("after-restart")
    due = fresh("semantic_search", query="anything")["learning"]["learning_due"]
    assert [card["episode_id"] for card in due["episodes"]] == [episode]


def test_reminders_repeat_every_five_calls_until_the_episode_is_learned(world: World) -> None:
    episode = world("start_task", goal="t")["episode_id"]
    finished = world("finish_task", episode_id=episode, outcome="failure", outcome_source="human", feedback="use 19:30")
    assert finished["learning"]["learning_due"]["episodes"][0]["episode_id"] == episode
    seen = ["learning_due" in world("semantic_search", query="q").get("learning", {}) for _ in range(11)]
    assert [index for index, due in enumerate(seen, start=1) if due] == [5, 10]

    world("update_world_model", ops=[], episode_ids=[episode])
    assert not any("learning_due" in world("semantic_search", query="q").get("learning", {}) for _ in range(6))


def test_plain_successes_ask_for_learning_after_five_tasks(world: World) -> None:
    for number in range(5):
        episode = world("start_task", goal=f"task {number}")["episode_id"]
        done = world("finish_task", episode_id=episode, outcome="success", outcome_source="agent")
        assert ("learning_due" in done.get("learning", {})) == (number == 4)


def test_learning_due_holds_three_episodes_within_800_tokens(world: World) -> None:
    for number in range(6):
        world.reviewed(f"{number}: " + "довге зауваження рецензента про час публікації " * 60)
    for _ in range(6):
        result = world("semantic_search", query="q")
        due = result.get("learning", {}).get("learning_due")
        if due:
            assert len(due["episodes"]) == schema.LEARNING_MAX_EPISODES and due["waiting"] == 6
            assert estimate_tokens(json.dumps(due, ensure_ascii=False)) <= schema.LEARNING_MAX_TOKENS
            return
    pytest.fail("learning was never due")


def test_the_stop_hook_asks_once_and_the_next_session_asks_again(world: World) -> None:
    world.reviewed("use 19:30")
    asked = world("consolidation_queue", format="hook")
    assert asked["hookSpecificOutput"]["hookEventName"] == "Stop"
    assert "19:30" in asked["hookSpecificOutput"]["additionalContext"]
    assert world("consolidation_queue", format="hook") == {}
    assert world.session("s2")("consolidation_queue", format="hook") != {}


def test_the_prompt_hook_opens_a_task_and_continues_it(world: World) -> None:
    first = world("start_task", goal="first prompt", format="hook")["hookSpecificOutput"]["additionalContext"]
    assert "outcome_source='human'" in first and "World model brief" not in first and estimate_tokens(first) < 120
    open_episodes = world.store.read_queue()["open"]
    world("start_task", goal="go on", format="hook")
    assert world.store.read_queue()["open"].keys() == open_episodes.keys()

    world.rule()
    given = world.session("s2")("start_task", goal="publish to TikTok", format="hook")
    assert "publish at 18:00" in given["hookSpecificOutput"]["additionalContext"]
    assert "learning" not in given


def test_learning_can_be_turned_off(world: World) -> None:
    world.reviewed("use 19:30")
    quiet = world.session("s2", learning=False)
    assert all("learning" not in quiet("semantic_search", query="q") for _ in range(6))
    assert quiet("consolidation_queue", format="hook") == {}
    assert "19:30" in quiet("start_task", goal="publish")["brief"]  # what is known stays usable


def test_text_results_carry_the_block_as_text_and_hook_payloads_stay_intact(world: World) -> None:
    world("remember_note", title="n", content="c", kind="lesson")
    world.rule()
    text = world.session("s2")("recent_context", format="text")
    assert isinstance(text, str) and "publish at 18:00" in text
    assert set(world.session("s3")("recent_context", format="hook")) == {"hookSpecificOutput"}


@pytest.mark.parametrize("budget", [100, 200, 400, 800, 1500])
@pytest.mark.parametrize("feedback_chars", [0, 200, 3000])
def test_the_brief_never_exceeds_its_budget(world: World, budget: int, feedback_chars: int) -> None:
    episode = world.reviewed("багато правил")
    ops = [
        {"op": "create", "kind": "rule", "key": f"rule-{number}",
         "content": {**RULE, "then": f"публікувати о {number}:00 " + "докладне пояснення " * (number % 7)}}
        for number in range(24)
    ]
    world("update_world_model", ops=[*ops, {"op": "create", "kind": "map_node", "key": "node", "content": NODE}],
          episode_ids=[episode])
    if feedback_chars:
        world.reviewed("зауваження " * (feedback_chars // 11))

    brief = world.session("s2")("start_task", goal="публікація", budget_tokens=budget)["brief"]

    assert estimate_tokens(brief) <= budget
    if budget in {400, 800}:
        assert "NOT SHOWN" in brief and "WHEN" in brief
    if feedback_chars:
        assert "correction" in brief  # shown, shortened or at least counted, never dropped in silence


def test_a_crowded_brief_shortens_rules_before_it_drops_any(world: World) -> None:
    episode = world.reviewed("many")
    world("update_world_model", episode_ids=[episode], ops=[
        {"op": "create", "kind": "rule", "key": f"rule-{number}",
         "content": {"when": f"case {number}", "then": f"do {number}", "why": "a long explanation " * 6, "acceptance": "ok"}}
        for number in range(12)
    ])
    roomy = world.session("a")("start_task", goal="case", budget_tokens=3000)["brief"]
    tight = world.session("b")("start_task", goal="case", budget_tokens=400)["brief"]
    assert "WHY a long" in roomy and "left out" not in roomy
    assert "WHY a long" not in tight and "WHY is left out" in tight and "NOT SHOWN" not in tight
    assert all(f"THEN do {number} CHECK ok" in tight for number in range(12))


def test_brief_sections_keep_the_specified_order_and_mark_hypotheses(world: World) -> None:
    world.rule("confirmed-rule")
    world.rule("guess", source="agent")
    node = world.reviewed("map")
    world("update_world_model", episode_ids=[node],
          ops=[{"op": "create", "kind": "map_node", "key": "calendar", "content": NODE}])
    world.reviewed("latest correction")
    brief = world.session("s2")("start_task", goal="publish")["brief"]
    marks = ["RULES (confirmed)", "confirmed-rule", "MAP", "calendar", "KNOWN FAILURES", "latest correction",
             "HYPOTHESES (unverified", "guess"]
    positions = [brief.index(mark) for mark in marks]
    assert positions == sorted(positions)


def test_a_session_gets_each_fact_once_unless_it_changed_or_full_is_asked(world: World) -> None:
    world.rule()
    reader = world.session("s2")
    assert "publish at 18:00" in reader("start_task", goal="one")["brief"]
    second = reader("start_task", goal="two")["brief"]
    assert "publish at 18:00" not in second and "1 elements given earlier" in second
    assert "publish at 18:00" in reader("start_task", goal="three", full=True)["brief"]

    change = world.reviewed("moved")
    world("update_world_model", episode_ids=[change],
          ops=[{"op": "revise", "key": "slot", "expected_version": 1, "content": {"then": "publish at 19:30"}}])
    assert "publish at 19:30" in reader("start_task", goal="four")["brief"]


def test_the_brief_leaves_out_rules_of_another_kind_of_work(world: World) -> None:
    for key, task_type, then in (("slot", "publishing", "publish at 18:00"), ("vat", "billing", "charge twenty percent")):
        episode = world.reviewed("x", task_type=task_type)
        world("update_world_model", episode_ids=[episode],
              ops=[{"op": "create", "kind": "rule", "key": key,
                    "content": {"when": task_type, "then": then, "why": key, "acceptance": key}}])
    brief = world.session("s2")("start_task", goal="invoice", task_type="billing")["brief"]
    assert "twenty percent" in brief and "18:00" not in brief and "other task types" in brief


def test_repeated_successful_steps_are_offered_as_a_procedure(world: World) -> None:
    for number in range(3):
        episode = world("start_task", goal="package", task_type="publishing")["episode_id"]
        world("finish_task", episode_id=episode, outcome="success", outcome_source="check", feedback="accepted",
              steps=[f"studio assets C{number:03}", f"studio submit T{number:03} package.json"])
        candidates = world("consolidation_queue").get("procedure_candidates", [])
        assert bool(candidates) == (number == 2)
    assert candidates[0]["times"] == 3 and candidates[0]["task_type"] == "publishing"


def test_repeated_accepted_work_asks_for_a_procedure_at_the_start_of_the_next_task(world: World) -> None:
    asked = []
    for number in range(1, 10):
        started = world("start_task", goal=f"package {number}", task_type="publishing")
        if "do_first" in started:
            asked.append(number)
            assert "save_procedure" in started["do_first"]
        world("finish_task", outcome="success", outcome_source="check", feedback="accepted")
    assert asked == [4, 5]  # after three accepted tasks, and no more than twice in one session
    fresh = world.session("s2")
    assert "do_first" not in fresh("start_task", goal="x", task_type="billing")
    assert "do_first" not in world.session("s3", learning=False)("start_task", goal="x", task_type="publishing")
    assert "do_first" in world.session("s4")("start_task", goal="x", task_type="publishing")


def test_a_correction_postpones_the_request_until_the_work_settles(world: World) -> None:
    asked = []
    for number, outcome in enumerate(["success", "success", "failure", "success", "success", "success", "success"], 1):
        if "do_first" in world("start_task", goal=f"package {number}", task_type="publishing"):
            asked.append(number)
        world("finish_task", outcome=outcome, outcome_source="check", feedback="verdict")
    assert asked == [7]


def test_accepted_tasks_count_whatever_steps_they_report(world: World) -> None:
    for name in ("alpha", "beta", "gamma"):
        world("start_task", goal=name, task_type="export")
        world("finish_task", outcome="success", outcome_source="human", feedback="ok", steps=[f"python export.py {name}.mp4"])
    assert "accepted" in world("start_task", goal="delta", task_type="export")["do_first"]


def test_the_request_does_not_claim_a_verdict_nobody_gave(world: World) -> None:
    for number in range(3):
        world("start_task", goal=f"t{number}", task_type="export")
        world("finish_task", outcome="success", outcome_source="agent", steps=["export"])
    request = world("start_task", goal="next", task_type="export")["do_first"]
    assert "went the same way" in request and "by hand and accepted" not in request


def test_a_late_rejection_restarts_the_count(world: World) -> None:
    late = world.session("slow")("start_task", goal="slow", task_type="export")["episode_id"]
    for number in range(3):
        world("start_task", goal=f"t{number}", task_type="export")
        world("finish_task", outcome="success", outcome_source="human", feedback="ok")
    world.session("slow")("finish_task", episode_id=late, outcome="failure", outcome_source="human", feedback="all wrong")
    assert "do_first" not in world("start_task", goal="next", task_type="export")


def test_work_only_the_agent_judged_asks_for_no_procedure(world: World) -> None:
    for number in range(5):
        assert "do_first" not in world("start_task", goal=f"note {number}", task_type="notes")
        world("finish_task", outcome="success", outcome_source="agent")


def test_search_finds_world_elements_with_their_state(world: World) -> None:
    world.rule()
    world("remember_note", title="TikTok", content="publishing notes", kind="lesson")
    found = world("semantic_search", query="publishing to TikTok", source_filter="world")
    assert [item["source_kind"] for item in found["items"]] == ["world"]
    card = found["items"][0]
    assert (card["element_kind"], card["element_status"], card["version"]) == ("rule", "confirmed", 1)
    assert card["last_confirmed_at"]
    assert world("hydrate", item_id=card["item_id"], scope="project")["item"]["content"]["then"] == "publish at 18:00"
    kinds = {item["source_kind"] for item in world("semantic_search", query="publishing to TikTok")["items"]}
    assert kinds == {"world", "memory_note"}


def test_at_equal_relevance_trusted_elements_rank_above_hypotheses(world: World) -> None:
    world.rule("aaa", source="agent")
    world.rule("zzz")
    world.rule("bbb", source="agent")
    items = world("semantic_search", query="publishing to TikTok", source_filter="world")["items"]
    assert items[0]["element_status"] == "confirmed"


def test_answers_leave_out_bookkeeping_unless_all_of_it_is_asked_for(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.rule()
    for number in range(5):
        world("update_world_model", episode_ids=[world.reviewed("again")], ops=[
            {"op": "revise", "key": "slot", "expected_version": number + 1, "content": {"then": f"publish at {number}:00"}}])
    short = world("get_world_element", id="slot")["element"]
    whole = world("get_world_element", id="slot", full=True)["element"]
    assert (len(short["evidence"]), short["evidence_total"], len(short["history"]), short["history_total"]) == (3, 6, 3, 6)
    assert short["history"][-1]["version"] == 6 and short["content"] == whole["content"]
    assert len(whole["evidence"]) == len(whole["history"]) == 6 and "evidence_total" not in whole and whole["created_at"]
    capsys.readouterr()
    card = world("semantic_search", query="publishing to TikTok", source_filter="world")["items"][0]
    assert "skipped" not in capsys.readouterr().err
    assert "source_path" not in card and any("publish at 4:00" in line for line in card["key_points"])
    assert any(line.startswith("Check: ") for line in card["key_points"])


def test_retired_elements_leave_the_search(world: World) -> None:
    element_id = world.rule()["id"]
    episode = world.reviewed("drop it")
    world("update_world_model", ops=[{"op": "retire", "key": "slot"}], episode_ids=[episode])
    assert world("semantic_search", query="publishing to TikTok", source_filter="world")["items"] == []
    with pytest.raises(FileNotFoundError):
        world("hydrate", item_id=element_id, scope="project")


def test_a_deleted_index_is_rebuilt_from_the_world_directory(world: World) -> None:
    world.rule("slot")
    world.rule("campaign", when="naming", then="use the week number")
    before = {item["item_id"] for item in world("semantic_search", query="publish naming", source_filter="world")["items"]}
    shutil.rmtree(world.store.root.parent / "retrieval")
    after = world("semantic_search", query="publish naming", source_filter="world")["items"]
    assert {item["item_id"] for item in after} == before and len(before) == 2
    assert world("server_info")["index_status"]["project"]["freshness"] == "fresh"


def test_the_queue_and_the_index_file_are_derived(world: World) -> None:
    episode = world.reviewed("use 19:30")
    world.store.queue_path.unlink()
    assert [item["id"] for item in world("consolidation_queue")["episodes"]] == [episode]


def test_lint_reports_duplicates_conflicts_missing_evidence_and_age(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    (world.root / "a.md").write_text("# A", encoding="utf-8")
    world.rule("slot")
    world.rule("slot-copy")
    world.rule("slot-late", then="wait until midnight and ask the editor")
    world("update_world_model", ops=[{"op": "create", "kind": "map_node", "key": "n", "content": NODE, "evidence": ["file:a.md"]}])
    (world.root / "a.md").unlink()
    from world_helpers import WordEmbedder

    from turbo_memory_mcp.world import lint

    monkeypatch.setattr("turbo_memory_mcp.retrieval_index.encode_texts", lambda texts: WordEmbedder().encode(texts))
    report = world("lint_knowledge_base")
    kinds = {issue["kind"] for issue in report["issues"]}
    assert {"world_near_duplicate", "world_conflicting_rules", "world_missing_evidence"} <= kinds
    assert "world_unconfirmed" not in kinds
    real = store_module.now
    monkeypatch.setattr(lint, "now", lambda: real() + timedelta(days=91))
    assert "world_unconfirmed" in {issue["kind"] for issue in world("lint_knowledge_base")["issues"]}


def test_old_episodes_expire_unless_an_element_cites_them(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.rule()
    cited = world("get_world_element", id="slot")["element"]["evidence"][0].removeprefix("episode:")
    loose = world.reviewed("noise", source="agent", outcome="success")
    _later(monkeypatch, timedelta(days=91))
    (world.store.root / ".purged").unlink()
    world.session("s2")("start_task", goal="new")
    assert world.store.episode_path(cited).exists() and not world.store.episode_path(loose).exists()


def test_status_reports_metrics_and_clients(world: World) -> None:
    world.rule()
    episode = world("start_task", goal="t", task_type="publishing")["episode_id"]
    world("finish_task", episode_id=episode, outcome="success", outcome_source="check", feedback="ok",
          usage={"task_tokens": 100, "learning_tokens": 20})
    status = world("world_model_status")
    assert status["elements"] == {"rule": {"confirmed": 1}}
    assert status["episodes"]["success_rate"] == 0.5
    assert status["episodes"]["average_usage"] == {"task_tokens": 100.0, "learning_tokens": 20.0}
    assert status["sessions_by_client"] == {"test-client": {"total": 1, "with_task": 1, "with_learning": 1}}
    assert world("world_model_status", task_type="publishing")["episodes"]["total"] == 1


def test_the_world_subsystem_starts_at_version_one_and_absence_is_not_pending(world: World) -> None:
    world("remember_note", title="n", content="c", kind="lesson")
    fresh = world.session("off", learning=False)
    memory = fresh.store.memory
    status = detect_status(memory)[Subsystem.WORLD]
    assert status.latest_version == 1 and not status.needs_upgrade
    world.rule()
    status = detect_status(memory)[Subsystem.WORLD]
    assert (status.current_version, status.needs_upgrade, status.error) == (1, False, None)


def test_a_failing_learning_block_never_loses_the_result(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    def _broken(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr("turbo_memory_mcp.dispatcher.attach_learning", _broken)
    assert world("semantic_search", query="q")["status"] == "ok"


def test_clients_without_the_world_model_see_nothing_new(world: World) -> None:
    world.rule()
    plain = world.session("plain")
    plain.context = {}
    assert "learning" not in plain("semantic_search", query="publish")


def _names(server: Any) -> set[str]:
    return {tool.name for tool in asyncio.run(server.list_tools())}


def test_the_catalog_offers_the_tools_only_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(mcp_world.ENV_WORLD_MODEL, "0")
    assert WorldSession.from_env() is None
    monkeypatch.delenv(mcp_world.ENV_WORLD_MODEL)
    session = WorldSession.from_env()  # on unless a client turns it off
    assert session is not None and session.learning
    monkeypatch.setenv(mcp_world.ENV_LEARNING, "off")
    quiet = WorldSession.from_env()
    assert quiet is not None and not quiet.learning

    calls: list[tuple[str, dict[str, Any]]] = []

    def dispatcher(tool: str, kwargs: Any) -> Any:
        calls.append((tool, dict(kwargs)))
        if tool == "start_task":
            raise ValueError("Unknown tool: start_task")
        return {"status": "ok"}

    plain, full = build_server(dispatcher), build_server(dispatcher, world=session)
    added = _names(full) - _names(plain)
    assert added == set(WORLD_TOOL_NAMES) == {"start_task", "record_observation", "finish_task", "consolidation_queue", "update_world_model",
                     "get_world_element", "world_model_status", "save_procedure"}
    assert full.instructions.startswith(mcp_world.WORLD_INSTRUCTIONS) and "world model" not in plain.instructions
    assert len(mcp_world.WORLD_INSTRUCTIONS) < 2000  # clients cut instructions; this part must survive

    _, silent = asyncio.run(full.call_tool("start_task", {"goal": "g", "format": "hook"}))
    assert silent == {}  # a hook has no use for the error below
    _, answer = asyncio.run(full.call_tool("start_task", {"goal": "g"}))
    assert answer["code"] == "server_outdated"
    assert calls[-1][1]["_world"] == {"session": session.id, "client": None, "learning": True}


def test_the_token_estimate_is_not_below_real_use() -> None:
    text, _ = build_brief([], [], budget_tokens=100)
    assert estimate_tokens(text) >= len(text) / 2.25
    assert estimate_tokens("публікація" * 10) >= 100 / 2.74
    assert estimate_tokens("") == 0


def test_world_files_live_only_in_the_world_directory(world: World) -> None:
    world.rule()
    project = Path(world.store.root).parent
    assert {path.name for path in project.iterdir()} <= {"world", "manifest.json", "retrieval", "notes", "relations.json"}
