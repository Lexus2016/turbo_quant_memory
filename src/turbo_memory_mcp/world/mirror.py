"""World elements as rows of the retrieval index and as search cards.

The rows use the columns every index already has. A new column or a new
retrieval format version would make an older tqmemory re-embed the whole
project; without them it simply drops these rows and keeps working.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from .brief import dated_text
from .schema import KIND_MAP_NODE, KIND_RULE, TRUSTED_STATUSES
from .store import WorldStore

if TYPE_CHECKING:
    from ..store import MemoryStore


def summary_text(element: Mapping[str, Any]) -> str:
    """The element in a few readable lines, for a card's summary and key points."""

    content = element["content"]
    if element["kind"] == KIND_RULE:
        lines = [f"When {content['when']}: {content['then']}{dated_text(content)}", f"Why: {content['why']}"]
        lines += [f"Except: {item}" for item in content["exceptions"]]
        return "\n".join([*lines, f"Check: {content['acceptance']}"])
    if element["kind"] == KIND_MAP_NODE:
        lines = [f"{content['node_type']}: {content['purpose']}"]
        return "\n".join([*lines, *(f"{item['trigger']} -> {item['expected_effect']}" for item in content["actions"])])
    lines = [content["goal"], f"Effects: {content['effects']}"]
    if content["rule_keys"]:
        lines.append(f"Carries out: {', '.join(content['rule_keys'])}")
    return "\n".join(lines)


def search_text(element: Mapping[str, Any]) -> str:
    return "\n".join([element["key"].replace("_", " "), *element["task_types"], summary_text(element)])


def mirror_world_element(memory: MemoryStore, element: Mapping[str, Any], *, project_id: str) -> dict[str, Any]:
    from ..store import NOTE_TIER_DURABLE, PROJECT_SCOPE, WORLD_SOURCE_KIND

    path = WorldStore(memory, project_id).version_path(element["id"], int(element["version"]))
    return {
        "scope": PROJECT_SCOPE,
        "project_id": project_id,
        "project_name": memory.project.project_name,
        "source_kind": WORLD_SOURCE_KIND,
        "note_kind": element["kind"],
        "tier": NOTE_TIER_DURABLE,
        "item_id": element["id"],
        "block_id": None,
        "note_id": None,
        "source_path": str(path),
        "heading_path": [],
        "title": element["title"],
        "tags": [element["kind"], element["status"], *element["task_types"]],
        "content_search": search_text(element),
        "content_summary_seed": summary_text(element),
        "updated_at": element["updated_at"],
    }


def is_trusted_row(row: Mapping[str, Any]) -> bool:
    """Read the status from its place in ``tags``; a task type may well be called "confirmed"."""

    tags = row.get("tags") or []
    return len(tags) > 1 and tags[1] in TRUSTED_STATUSES


def card_fields(element: Mapping[str, Any]) -> dict[str, Any]:
    """What a search card shows about a world element besides the common fields."""

    return {
        "element_kind": element["kind"], "element_status": element["status"], "version": element["version"],
        "last_confirmed_at": element["last_confirmed_at"],
    }


__all__ = ["card_fields", "is_trusted_row", "mirror_world_element", "search_text", "summary_text"]
