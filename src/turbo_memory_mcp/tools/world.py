"""World-model tools: tasks, observations, consolidation, elements and metrics.

A refused request returns ``status: error`` with ``code``, ``message`` and
``hint`` instead of raising, so the agent can correct it in the next call.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

from ..dispatch_common import _sync_with_warning, build_runtime_context
from ..index_sync import _sync_world_change
from ..world import procedures
from ..world.command import cli_command
from ..world.earlier_notes import related_notes
from ..world.episodes import (
    GOAL_EXPLICIT,
    GOAL_FROM_PROMPT,
    close_session_episodes,
    finish,
    has_mismatch,
    is_trusted,
    mark_used,
    observe,
    open_episode,
    sweep_idle,
)
from ..world.learning import (
    NAMED_ONLY,
    attach,
    compose_brief,
    due_block,
    mark_learned,
    pending_episodes,
    procedure_request,
    purge_is_due,
    render_block,
    repeated_work,
)
from ..world.lint import is_stale
from ..world.ops import Batch
from ..world.schema import (
    CONFIRMED,
    CONTRADICTED,
    DEFAULT_BUDGET_TOKENS,
    DEGRADED,
    KIND_PROCEDURE,
    KIND_RULE,
    MAX_BUDGET_TOKENS,
    MAX_LIST_ITEMS,
    MIN_BUDGET_TOKENS,
    OUTCOME_SUCCESS,
    RETIRED,
    UNCONFIRMED_STALE_DAYS,
    WorldError,
    invalid,
    text_field,
)
from ..world.secret_guard import ensure_no_secrets
from ..world.store import WorldStore, enqueue, now, stamp

_NO_SESSION = {"session": "direct", "client": None, "learning": True}
FORMATS = ("json", "hook")
_SIMILAR_SCORE = 0.82
_MAX_GOAL_CHARS = 2000
_BOOKKEEPING = frozenset({"title", "created_at", "updated_at", "consecutive_failures"})
_RECENT = 3
_LEFT_OUT_HINT = (
    "The procedure ignores these confirmed rules. If its result depends on them, add them now to its code, tests and "
    "rule_keys (save_procedure with expected_version, edits, add_tests); otherwise every later task has to check them by hand."
)
# People correct in passing, and an agent then agrees and forgets. This line is what turns it into evidence.
_CORRECTION_NUDGE = (
    "If the user's message corrects or judges your work or states how this project does things, first record it: "
    "finish_task(outcome, outcome_source='human', feedback=<their words>), then update_world_model."
)


def _answer(action: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        return {"status": "ok", **action()}
    except WorldError as exc:
        return {"status": "error", **exc.payload()}


def _world(cwd: Any, environ: Any) -> WorldStore:
    _, memory = build_runtime_context(cwd=cwd, environ=environ)
    return WorldStore(memory)


def _context(kwargs: Mapping[str, Any]) -> Mapping[str, Any]:
    return kwargs.get("_world") or _NO_SESSION


def _format(value: Any) -> str:
    chosen = str(value or "json").strip().lower()
    if chosen not in FORMATS:
        raise invalid(f"format must be one of: {', '.join(FORMATS)}")
    return chosen


def _limit(value: Any, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise invalid(f"{name} must be a whole number")
    return max(low, min(value, high))


def _hook_output(event: str, text: str) -> dict[str, Any]:
    """What a Claude Code mcp_tool hook must return; empty when there is nothing to say."""

    if not text:
        return {}
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def start_task_impl(
    goal: str, *, task_type: str = "", budget_tokens: int = DEFAULT_BUDGET_TOKENS, full: bool = False,
    format: str = "json", context: Mapping[str, Any] = _NO_SESSION,
    cwd: Path | str | None = None, environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Open an episode (or name the one the first call opened) and return its brief."""

    world = _world(cwd, environ)
    hook = str(format or "").strip().lower() == "hook"

    def action() -> dict[str, Any]:
        _format(format)
        # A prompt taken by a hook may be long or empty; an agent's own goal must be a short sentence.
        text = " ".join(str(goal or "").split())[:_MAX_GOAL_CHARS] if hook else text_field(goal, "goal")
        kind = text_field(task_type, "task_type", required=False).lower()
        budget = _limit(budget_tokens, "budget_tokens", MIN_BUDGET_TOKENS, MAX_BUDGET_TOKENS)
        ensure_no_secrets(world, [str(goal or ""), str(task_type or "")])  # the whole goal: a cut could hide most of a credential
        notes = related_notes(world, text)  # searched before the lock that other processes wait for
        with world.lock():
            world.read_index()  # a damaged model is refused here, before an episode is opened
            if purge_is_due(world):
                world.purge_expired()
            session = world.read_session(str(context["session"]))
            session["client"] = context.get("client") or session["client"]
            queue = world.read_queue()
            sweep_idle(world, queue)
            current = session["open_episode"]
            episode = world.read_episode(current) if current in queue["open"] else None
            if episode is not None and episode["status"] != "open":
                enqueue(queue, episode)  # a crash can leave a closed task listed as open
                episode = None
            if hook and episode is not None:
                # A follow-up prompt continues the task; it does not start another one.
                queue["open"][episode["id"]] = stamp()
            elif episode is not None and episode["goal_source"] != GOAL_EXPLICIT:
                episode.update(goal=text, task_type=kind, goal_source=GOAL_EXPLICIT, last_activity_at=stamp())
                enqueue(queue, episode)
            else:
                episode = open_episode(
                    world, queue, goal=text, task_type=kind,
                    goal_source=GOAL_FROM_PROMPT if hook else GOAL_EXPLICIT, session=session,
                )
            brief, facts = compose_brief(
                world, queue, session, goal=text, task_type=kind, budget_tokens=budget, full=bool(full), notes=notes,
            )
            first = procedure_request(world, session, kind) if context.get("learning", True) else None
            world.write_episode(episode)
            world.write_queue(queue)
            world.write_session(session)
        answer = {"episode_id": episode["id"], "brief": brief, "facts": facts}
        return answer if first is None else {"do_first": first, **answer}

    result = _answer(action)
    if not hook:
        result.pop("facts", None)
        return result
    if result["status"] != "ok":
        return {}  # a hook must never disturb the prompt it rides on
    lines = [f"[tqmemory episode {result['episode_id']}] {_CORRECTION_NUDGE}"]
    if result["facts"]:
        lines.append(result["brief"])
    return _hook_output("UserPromptSubmit", "\n".join(lines))


def _current_episode(world: WorldStore, queue: Mapping[str, Any], session: Mapping[str, Any], given: Any) -> str:
    if given:
        return str(given).strip()
    current = session["open_episode"]
    if current in queue["open"]:
        return str(current)
    raise invalid("this session has no open episode", "Pass episode_id, or call start_task first.")


def record_observation_impl(
    expected: str, actual: str, *, episode_id: str | None = None, element_id: str | None = None,
    context: Mapping[str, Any] = _NO_SESSION, cwd: Path | str | None = None, environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    world = _world(cwd, environ)

    def action() -> dict[str, Any]:
        ensure_no_secrets(world, [expected, actual])
        with world.lock():
            queue = world.read_queue()
            session = world.read_session(str(context["session"]))
            target = _current_episode(world, queue, session, episode_id)
            seen = observe(world, queue, target, element_id=element_id, expected=expected, actual=actual)
            world.write_queue(queue)
        return {
            "episode_id": target, "result": "match" if seen["match"] else "mismatch", "element_id": seen["element_id"],
        }

    return _answer(action)


def finish_task_impl(
    outcome: str, outcome_source: str, *, episode_id: str | None = None, feedback: str | None = None,
    usage: Mapping[str, Any] | None = None, steps: Sequence[str] | None = None,
    context: Mapping[str, Any] = _NO_SESSION, cwd: Path | str | None = None, environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Close an episode with a verdict, count its observations and say whether learning is due."""

    world = _world(cwd, environ)

    def action() -> dict[str, Any]:
        ensure_no_secrets(world, [feedback, usage, steps])
        with world.lock():
            session = world.read_session(str(context["session"]))
            queue = world.read_queue()
            episode, changes = finish(
                world, queue, _current_episode(world, queue, session, episode_id), outcome=outcome,
                outcome_source=outcome_source, feedback=feedback, usage=usage, steps=steps,
            )
            world.write_queue(queue)
        if changes:
            _sync_with_warning(lambda: _sync_world_change(world.memory, [change["id"] for change in changes]))
        answer: dict[str, Any] = {
            "episode_id": episode["id"], "outcome": episode["outcome"], "outcome_source": episode["outcome_source"],
            "learning_state": episode["learning"], "learning_waiting": len(queue["pending"]),
        }
        if has_mismatch(episode):
            answer["mismatches"] = sum(1 for item in episode["observations"] if not item["match"])
        if changes:
            answer["status_changes"] = changes
        return answer

    return _answer(action)


def consolidation_queue_impl(
    *, limit: int = 3, format: str = "json", context: Mapping[str, Any] = _NO_SESSION,
    cwd: Path | str | None = None, environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Tasks awaiting consolidation with the elements they touched. ``format='hook'`` asks once per episode at Stop."""

    world = _world(cwd, environ)
    if str(format or "").strip().lower() == "hook":
        return _hook_output("Stop", _stop_request(world, context))

    def action() -> dict[str, Any]:
        _format(format)
        count = _limit(limit, "limit", 1, MAX_LIST_ITEMS)
        with world.lock():
            queue = world.read_queue()
            if sweep_idle(world, queue):
                world.write_queue(queue)
        elements = world.read_index()
        items = []
        for episode in pending_episodes(world, queue)[:count]:
            related = [
                {"id": element_id, "key": elements[element_id]["key"], "version": elements[element_id]["version"],
                 "status": elements[element_id]["status"]}
                for element_id in episode["used_elements"] if element_id in elements
            ]
            items.append(
                {name: episode[name] for name in
                 ("id", "goal", "task_type", "outcome", "outcome_source", "feedback", "observations", "steps", "learning")}
                | {"elements": related}
            )
        answer: dict[str, Any] = {"waiting": len(queue["pending"]), "episodes": items}
        candidates = repeated_work(world)
        if candidates:
            answer["procedure_candidates"] = candidates
        return answer

    return _answer(action)


def _stop_request(world: WorldStore, context: Mapping[str, Any]) -> str:
    """The end-of-work reminder. Each waiting episode is asked about once; then it waits for the next session."""

    if not context.get("learning", True):
        return ""
    with world.lock():
        queue = world.read_queue()
        block = due_block(world, queue)
        if block is None:
            return ""
        session = world.read_session(str(context["session"]))
        asked = set(session["stop_asked"])
        if asked.issuperset(queue["pending"]):
            return ""
        session["stop_asked"] = sorted(asked | set(queue["pending"]))[-200:]
        session["due_at_call"] = session["calls"]
        world.write_session(session)
    return render_block({"learning_due": block})


def update_world_model_impl(
    ops: Sequence[Mapping[str, Any]], *, episode_ids: Sequence[str] | None = None,
    context: Mapping[str, Any] = _NO_SESSION, cwd: Path | str | None = None, environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Apply a batch completely or not at all; on refusal every problem is listed and nothing is written."""

    world = _world(cwd, environ)

    def action() -> dict[str, Any]:
        if isinstance(ops, (str, Mapping)) or not isinstance(ops, Sequence):
            raise invalid("ops must be a list of operations")
        if len(ops) > MAX_LIST_ITEMS:
            raise invalid(f"a batch holds at most {MAX_LIST_ITEMS} operations")
        cited = [str(item).strip() for item in ([episode_ids] if isinstance(episode_ids, str) else episode_ids or [])]
        ensure_no_secrets(world, list(ops))
        with world.lock():
            for episode_id in cited:
                world.read_episode(episode_id)
            batch = Batch(world)
            versions = {element_id: entry["version"] for element_id, entry in batch.elements.items()}
            problems = []
            for position, op in enumerate(ops):
                try:
                    if not isinstance(op, Mapping):
                        raise invalid("each operation must be an object")
                    batch.apply(op, cited)
                except WorldError as exc:
                    problems.append({"op": position, **exc.payload()})
            if problems:
                first = problems[0]
                raise WorldError(
                    first["code"], f"nothing was applied: {len(problems)} of {len(ops)} operations were refused",
                    "Fix the listed operations and send the whole batch again.", conflicts=problems,
                )
            if batch.applied:
                batch.commit()
            queue = world.read_queue()
            learned = mark_learned(world, queue, cited)
            world.write_queue(queue)
            session = world.read_session(str(context["session"]))
            session["learned"] = int(session["learned"]) + learned
            # The author knows a text it wrote whole; the next brief need not repeat it. Who confirmed a
            # rule or changed one field may know no more than its name, or only an older text that another
            # session has replaced since: that adds nothing to what it has seen.
            written = {item["id"] for item in batch.applied if item["op"] in {"create", "merge"}}
            for op, item in zip(ops, batch.applied, strict=True):
                if op.get("restore_version") is not None:
                    session["given"].pop(item["id"], None)  # an old text is back; this session may never have seen it
            for item in batch.applied:
                mark = f"{item['version']}:{item['status']}"
                seen = session["given"].get(item["id"], "")
                named = NAMED_ONLY if seen.startswith(NAMED_ONLY) else ""
                if item["id"] in written:
                    session["given"][item["id"]] = mark
                elif seen.removeprefix(named).startswith(f"{versions[item['id']]}:"):
                    session["given"][item["id"]] = named + mark
                    versions[item["id"]] = item["version"]
            world.write_session(session)
        changed = list(dict.fromkeys([*(item["id"] for item in batch.applied), *batch.drafted, *batch.retired()]))
        answer: dict[str, Any] = {
            "applied": batch.applied, "episodes_learned": learned, "learning_waiting": len(queue["pending"]),
        }
        if changed:
            warning = _sync_with_warning(lambda: _sync_world_change(world.memory, changed))
            if warning is not None:
                answer["warning"] = warning
            similar = _similar_elements(world, [item["id"] for item in batch.applied if item["op"] == "create"])
            if similar:
                answer["similar"] = similar
        incomplete = _procedures_without(batch)
        if incomplete:
            answer["procedures_without_these_rules"] = {"procedures": incomplete, "hint": _LEFT_OUT_HINT}
        if batch.drafted:
            answer["procedures_to_retest"] = [
                {"id": element_id, "key": batch.elements[element_id]["key"]} for element_id in batch.drafted
            ]
        return answer

    return _answer(action)


def save_procedure_impl(
    manifest: Mapping[str, Any], code: str | None = None, tests: Sequence[Mapping[str, Any]] | None = None, *,
    edits: Sequence[Mapping[str, str]] | None = None, add_tests: Sequence[Mapping[str, Any]] | None = None,
    context: Mapping[str, Any] = _NO_SESSION, cwd: Path | str | None = None, environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Store a new draft version of a procedure. Only `procedure test` can verify it."""

    world = _world(cwd, environ)

    def action() -> dict[str, Any]:
        ensure_no_secrets(world, [manifest, code, tests, edits, add_tests])
        with world.lock():
            batch, element_id = procedures.save(world, manifest, code, tests, edits=edits, add_tests=add_tests)
            batch.commit()
            session = world.read_session(str(context["session"]))
            entry = batch.elements[element_id]
            session["given"][element_id] = f"{entry['version']}:{entry['status']}"
            world.write_session(session)
        answer = {
            "procedure_id": element_id, "key": entry["key"], "version": entry["version"], "state": entry["status"],
            "next": f"{cli_command()} procedure run {entry['key']} --input '<JSON>' (it tests this version first)",
        }
        left_out = procedures.rules_left_out(batch.elements, element_id, batch.content_of(element_id))
        if left_out:
            answer["rules_left_out"] = {"keys": left_out, "hint": _LEFT_OUT_HINT}
        warning = _sync_with_warning(lambda: _sync_world_change(world.memory, [element_id]))
        return answer if warning is None else {**answer, "warning": warning}

    return _answer(action)


def adopt_procedure_impl(id: str, *, cwd: Any = None, environ: Any = None) -> dict[str, Any]:
    """Register code edited on disk as a new draft before it is tested. For the CLI only."""

    world = _world(cwd, environ)

    def action() -> dict[str, Any]:
        with world.lock():
            element_id = world.resolve(world.read_index(), id, prefer=KIND_PROCEDURE)
            batch = procedures.adopt_edited_code(world, element_id)
            if batch is not None:
                batch.commit()
        return {"adopted": batch is not None}

    return _answer(action)


def approve_procedure_impl(id: str, version: int, shown: str, *, cwd: Any = None, environ: Any = None) -> dict[str, Any]:
    """Record the owner's approval of one version. For the CLI only, which asks at an interactive terminal."""

    world = _world(cwd, environ)

    def action() -> dict[str, Any]:
        with world.lock():
            return {"approved": procedures.approve(world, id, version, shown)}

    return _answer(action)


def record_run_impl(
    id: str, *, basis: str, is_test: bool, result: str, detail: str, duration_ms: int, stdout: str, stderr: str,
    cwd: Any = None, environ: Any = None,
) -> dict[str, Any]:
    """Apply the result of a run the CLI made. For the CLI only: agents have no tool to report one."""

    world = _world(cwd, environ)

    def action() -> dict[str, Any]:
        with world.lock():
            queue = world.read_queue()
            answer = procedures.record(
                world, queue, element_id=id, basis=basis, is_test=is_test, result=result, detail=detail,
                duration_ms=duration_ms,
            )
            world.write_queue(queue)
            world.write_run_log(id, {"at": stamp(), "test": is_test, "result": result, "stdout": stdout, "stderr": stderr})
        return answer

    return _answer(action)


def _procedures_without(batch: Batch) -> list[dict[str, Any]]:
    """Procedures for the same tasks that do not carry out a rule this batch has just confirmed."""

    changed = {
        item["key"] for item in batch.applied
        if item["status"] == CONFIRMED and batch.elements[item["id"]]["kind"] == KIND_RULE
    }
    found = []
    for element_id, entry in batch.elements.items():
        if entry["kind"] != KIND_PROCEDURE or entry["status"] == RETIRED or not changed:
            continue
        try:
            content = batch.content_of(element_id)
        except WorldError:
            continue  # a damaged procedure must not turn a batch that was applied into an error
        missing = changed & set(procedures.rules_left_out(batch.elements, element_id, content))
        if missing:
            found.append({"key": entry["key"], "version": entry["version"], "rules": sorted(missing)})
    return found


def _similar_elements(world: WorldStore, created: Sequence[str]) -> list[dict[str, Any]]:
    """Existing elements close to the new ones: candidates for a merge. Advice only, so a failure is silent."""

    from ..retrieval_index import RetrievalIndex
    from ..store import PROJECT_SCOPE, WORLD_SOURCE_KIND

    if not created:
        return []
    try:
        index = RetrievalIndex(world.memory)
        elements = world.read_index()
        hints = []
        for element_id in created:
            element = world.element(element_id, elements[element_id])
            for near in index.find_similar(_plain(element), PROJECT_SCOPE, limit=6, exclude_item_id=element_id):
                if (
                    near["source_kind"] == WORLD_SOURCE_KIND and near["note_kind"] == element["kind"]
                    and near["score"] >= _SIMILAR_SCORE and near["item_id"] not in created
                ):
                    hints.append({"new": element["key"], "existing": near["item_id"], "title": near["title"],
                                  "score": near["score"], "hint": "If they say the same, merge them."})
        return hints
    except Exception:
        return []


def _plain(element: Mapping[str, Any]) -> str:
    from ..world.mirror import search_text

    return search_text(element)


def _compact(element: Mapping[str, Any]) -> dict[str, Any]:
    """An element without its bookkeeping: an agent carries every answer through the rest of its session."""

    short = {name: value for name, value in element.items() if name not in _BOOKKEEPING}
    short["content"] = {name: value for name, value in element["content"].items() if not name.endswith("_sha256")}
    for name in ("evidence", "history"):
        if len(element[name]) > _RECENT:
            short[name] = element[name][-_RECENT:]
            short[f"{name}_total"] = len(element[name])
    return short


def _note_use(world: WorldStore, session_id: str, element_id: str) -> None:
    """Remember that the task in progress read an element. A statistic: a busy lock must not hold back the answer."""

    current = world.read_session(session_id)["open_episode"]
    if current is None:
        return
    try:
        with world.lock(timeout=1.0):
            if current in world.read_queue()["open"]:
                episode = world.read_episode(current)
                mark_used(episode, element_id)
                world.write_episode(episode)
    except (OSError, RuntimeError, WorldError):
        return


def get_world_element_impl(
    id: str, *, version: int | None = None, full: bool = False, context: Mapping[str, Any] = _NO_SESSION,
    cwd: Path | str | None = None, environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    world = _world(cwd, environ)

    def action() -> dict[str, Any]:
        elements = world.read_index()
        element_id = world.resolve(elements, text_field(id, "id"))
        entry = elements[element_id]
        wanted = None if version is None else _limit(version, "version", 1, 1_000_000)
        element = {**world.element(element_id, entry, wanted), "history": entry["history"]}
        if entry["kind"] == KIND_PROCEDURE:
            shown = int(element["version"])
            if full:
                element["code"] = world.read_code(element_id, shown).decode("utf-8", errors="replace")
                element["tests"] = world.read_tests(element_id, shown).decode("utf-8", errors="replace")
            else:
                # An agent that only wants to run it would carry the source through the rest of its session.
                element["code"] = "left out; full=true shows code and tests, needed only to change them"
            element["run"] = f"{cli_command()} procedure run {entry['key']} --input input.json"
        _note_use(world, str(context["session"]), element_id)
        return {"element": element if full else _compact(element)}

    return _answer(action)


def world_model_status_impl(
    *, task_type: str | None = None, cwd: Path | str | None = None, environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Counts, success and token averages, and the elements that need attention."""

    world = _world(cwd, environ)

    def action() -> dict[str, Any]:
        wanted = text_field(task_type, "task_type", required=False).lower()
        elements = {
            element_id: entry for element_id, entry in world.read_index().items()
            if not wanted or wanted in entry["task_types"]
        }
        episodes = [item for item in world.list_episodes() if not wanted or item["task_type"] == wanted]
        judged = [item for item in episodes if is_trusted(item)]
        observations = [seen for item in episodes for seen in item["observations"]]
        cutoff = now() - timedelta(days=UNCONFIRMED_STALE_DAYS)

        def brief_of(items: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
            return [{"id": element_id, "title": entry["title"], "status": entry["status"]}
                    for element_id, entry in items.items()][:MAX_LIST_ITEMS]

        by_kind: dict[str, dict[str, int]] = {}
        for entry in elements.values():
            row = by_kind.setdefault(entry["kind"], {})
            row[entry["status"]] = row.get(entry["status"], 0) + 1
        sessions: dict[str, dict[str, int]] = {}
        for session in world.list_sessions():
            row = sessions.setdefault(str(session["client"] or "unknown"), {"total": 0, "with_task": 0, "with_learning": 0})
            row["total"] += 1
            row["with_task"] += int(session["episodes"]) > 0
            row["with_learning"] += int(session["learned"]) > 0
        return {
            "elements": by_kind,
            "episodes": {
                "total": len(episodes),
                "outcomes": dict(Counter(str(item["outcome"] or "open") for item in episodes)),
                "judged_by_human_or_check": len(judged),
                "success_rate": _share(sum(item["outcome"] == OUTCOME_SUCCESS for item in judged), len(judged)),
                "average_usage": _average_usage(episodes),
                "with_procedure_rate": _share(
                    sum(bool(item.get("procedures_run")) for item in episodes), len(episodes)
                ),
            },
            "observations": {
                "total": len(observations),
                "mismatch_rate": _share(sum(not seen["match"] for seen in observations), len(observations)),
            },
            "learning_waiting": len(world.read_queue()["pending"]),
            "contradicted": brief_of({key: e for key, e in elements.items() if e["status"] == CONTRADICTED}),
            "degraded": brief_of({key: e for key, e in elements.items() if e["status"] == DEGRADED}),
            "stale": brief_of({key: e for key, e in elements.items() if e["status"] not in {RETIRED, CONTRADICTED} and e["kind"] != KIND_PROCEDURE and is_stale(e, cutoff)}),
            "sessions_by_client": sessions,
        }

    return _answer(action)


def _share(part: int, whole: int) -> float | None:
    return round(part / whole, 3) if whole else None


def _average_usage(episodes: Sequence[Mapping[str, Any]]) -> dict[str, float]:
    totals: dict[str, list[int]] = {}
    for episode in episodes:
        for name, amount in episode["usage"].items():
            totals.setdefault(name, []).append(int(amount))
    return {name: round(sum(values) / len(values), 1) for name, values in totals.items()}


def end_session_impl(
    *, context: Mapping[str, Any], cwd: Path | str | None = None, environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Close what a finished client session left open. Called by the server at exit; not an MCP tool."""

    world = _world(cwd, environ)
    if not world.manifest_path.exists():
        return {"status": "ok", "closed": 0}
    with world.lock():
        queue = world.read_queue()
        closed = close_session_episodes(world, queue, str(context["session"]))
        world.write_queue(queue)
        if world.session_path(str(context["session"])).exists():
            session = world.read_session(str(context["session"]))
            session["ended_at"] = stamp()
            world.write_session(session)
    return {"status": "ok", "closed": closed}


def register_session_impl(
    *, context: Mapping[str, Any], cwd: Path | str | None = None, environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Record that a client connected, so sessions that never use memory can be counted. Not an MCP tool."""

    world = _world(cwd, environ)
    if not world.manifest_path.exists():
        # Connecting must not create storage for a project that never used the model.
        return {"status": "ok", "registered": False}
    with world.lock():
        session = world.read_session(str(context["session"]))
        session["client"] = context.get("client") or session["client"]
        world.write_session(session)
    return {"status": "ok", "registered": True}


def attach_learning(
    tool: str, kwargs: Mapping[str, Any], result: Any, context: Mapping[str, Any], *, cwd: Any, environ: Any
) -> Any:
    """The dispatcher's hook: put the ``learning`` block on a memory result of a client with the world model."""

    return attach(_world(cwd, environ), tool, kwargs, result, context)


def _tool_start_task(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return start_task_impl(
        kwargs["goal"], task_type=kwargs.get("task_type", ""),
        budget_tokens=kwargs.get("budget_tokens", DEFAULT_BUDGET_TOKENS), full=kwargs.get("full", False),
        format=kwargs.get("format", "json"), context=_context(kwargs), cwd=cwd, environ=environ,
    )


def _tool_record_observation(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return record_observation_impl(
        kwargs["expected"], kwargs["actual"], episode_id=kwargs.get("episode_id"),
        element_id=kwargs.get("element_id"), context=_context(kwargs), cwd=cwd, environ=environ,
    )


def _tool_finish_task(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return finish_task_impl(
        kwargs["outcome"], kwargs["outcome_source"], episode_id=kwargs.get("episode_id"),
        feedback=kwargs.get("feedback"), usage=kwargs.get("usage"), steps=kwargs.get("steps"),
        context=_context(kwargs), cwd=cwd, environ=environ,
    )


def _tool_consolidation_queue(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return consolidation_queue_impl(
        limit=kwargs.get("limit", 3), format=kwargs.get("format", "json"), context=_context(kwargs),
        cwd=cwd, environ=environ,
    )


def _tool_update_world_model(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return update_world_model_impl(
        kwargs["ops"], episode_ids=kwargs.get("episode_ids"), context=_context(kwargs), cwd=cwd, environ=environ,
    )


def _tool_save_procedure(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return save_procedure_impl(
        kwargs["manifest"], kwargs.get("code"), kwargs.get("tests"), edits=kwargs.get("edits"),
        add_tests=kwargs.get("add_tests"), context=_context(kwargs), cwd=cwd, environ=environ,
    )


def _tool_procedure_adopt(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return adopt_procedure_impl(str(kwargs["id"]), cwd=cwd, environ=environ)


def _tool_procedure_approve(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return approve_procedure_impl(str(kwargs["id"]), int(kwargs["version"]), str(kwargs["shown"]), cwd=cwd, environ=environ)


def _tool_procedure_record(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return record_run_impl(
        str(kwargs["id"]), basis=str(kwargs["basis"]), is_test=bool(kwargs["is_test"]), result=str(kwargs["result"]),
        detail=str(kwargs["detail"]), duration_ms=int(kwargs["duration_ms"]), stdout=str(kwargs["stdout"]),
        stderr=str(kwargs["stderr"]), cwd=cwd, environ=environ,
    )


def _tool_get_world_element(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return get_world_element_impl(
        kwargs["id"], version=kwargs.get("version"), full=bool(kwargs.get("full", False)), context=_context(kwargs), cwd=cwd, environ=environ,
    )


def _tool_world_model_status(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return world_model_status_impl(task_type=kwargs.get("task_type"), cwd=cwd, environ=environ)


def _tool_world_session_start(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return register_session_impl(context=_context(kwargs), cwd=cwd, environ=environ)


def _tool_world_session_end(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return end_session_impl(context=_context(kwargs), cwd=cwd, environ=environ)
