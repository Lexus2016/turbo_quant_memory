"""Hygiene checks of the world model for ``lint_knowledge_base``."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import timedelta
from typing import Any

from .ops import Batch
from .schema import (
    CONTRADICTED,
    DEGRADED,
    KIND_PROCEDURE,
    KIND_RULE,
    UNCONFIRMED_STALE_DAYS,
    WorldError,
    parse_evidence,
)
from .store import WorldStore, now, parse_stamp

NEAR_DUPLICATE_SCORE = 0.9
SAME_CONDITION_SCORE = 0.9
SAME_ACTION_SCORE = 0.8


def lint_world(world: WorldStore, embed: Any) -> list[dict[str, Any]]:
    """Issues of the world model, most actionable kinds first. ``embed`` maps texts to vectors."""

    elements = [element for element in world.active_elements() if element["status"] != CONTRADICTED]
    issues = [*_pair_issues(elements, embed)]
    batch = Batch(world)
    cutoff = now() - timedelta(days=UNCONFIRMED_STALE_DAYS)
    for element in elements:
        missing = _missing_evidence(batch, element["evidence"])
        if missing or not element["evidence"]:
            issues.append(_issue("world_missing_evidence", [element], evidence=missing))
        if element["status"] == DEGRADED:
            issues.append(_issue("world_degraded_procedure", [element]))
        if element["kind"] != KIND_PROCEDURE and is_stale(element, cutoff):
            issues.append(_issue("world_unconfirmed", [element], last_confirmed_at=element["last_confirmed_at"]))
    return issues


def is_stale(entry: Mapping[str, Any], cutoff: Any) -> bool:
    """Whether nobody confirmed this knowledge since ``cutoff``."""

    return parse_stamp(entry["last_confirmed_at"] or entry["created_at"]) < cutoff


_MESSAGES = {
    "world_near_duplicate": ("medium", "Two elements say nearly the same; fold them together with a merge operation."),
    "world_conflicting_rules": ("high", "Two rules answer the same condition differently; revise, merge or contradict one."),
    "world_missing_evidence": ("medium", "Evidence is absent or no longer exists; cite another source or retire the element."),
    "world_degraded_procedure": ("high", "The procedure kept failing; fix its code with save_procedure and test it again."),
    "world_unconfirmed": ("low", f"Nobody confirmed this for {UNCONFIRMED_STALE_DAYS} days; check it at the next chance."),
}


def _issue(kind: str, elements: Sequence[Mapping[str, Any]], **details: Any) -> dict[str, Any]:
    severity, message = _MESSAGES[kind]
    named = [{"id": item["id"], "title": item["title"]} for item in elements]
    return {"kind": kind, "severity": severity, "elements": named, "message": message, **details}


def _missing_evidence(batch: Batch, refs: Sequence[str]) -> list[str]:
    missing = []
    for ref in refs:
        try:
            batch.check_reference(*parse_evidence(ref))
        except WorldError:
            missing.append(ref)
    return missing


def _similarity(left: Sequence[float], right: Sequence[float]) -> float:
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    norm = (sum(a * a for a in left) * sum(b * b for b in right)) ** 0.5
    return dot / norm if norm else 0.0


def _pair_issues(elements: Sequence[dict[str, Any]], embed: Any) -> list[dict[str, Any]]:
    """Near duplicates of one kind, and rules that answer the same condition differently."""

    from .mirror import summary_text

    if len(elements) < 2:
        return []
    texts = embed([summary_text(element) for element in elements])
    rules = {index for index, element in enumerate(elements) if element["kind"] == KIND_RULE}
    whens = embed([element["content"].get("when", "") or "-" for element in elements])
    thens = embed([element["content"].get("then", "") or "-" for element in elements])
    issues = []
    for left in range(len(elements)):
        for right in range(left + 1, len(elements)):
            if elements[left]["kind"] != elements[right]["kind"]:
                continue
            pair = [elements[left], elements[right]]
            if left in rules and _similarity(whens[left], whens[right]) >= SAME_CONDITION_SCORE:
                same_action = _similarity(thens[left], thens[right])
                if same_action < SAME_ACTION_SCORE:
                    issues.append(_issue("world_conflicting_rules", pair, action_similarity=round(same_action, 3)))
                    continue
            score = _similarity(texts[left], texts[right])
            if score >= NEAR_DUPLICATE_SCORE:
                issues.append(_issue("world_near_duplicate", pair, score=round(score, 3)))
    return issues


__all__ = ["is_stale", "lint_world"]
