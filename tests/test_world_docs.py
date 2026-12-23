"""The documentation tables repeat facts that ``world/schema.py`` defines; this keeps them equal."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from turbo_memory_mcp import mcp_world
from turbo_memory_mcp.world import schema

ROOT = Path(__file__).resolve().parents[1]
LANGUAGES = ("", ".uk", ".ru")
SKILL = ROOT / "src/turbo_memory_mcp/skills/turbo-quant-memory/SKILL.md"


def _read(name: str, language: str) -> str:
    return (ROOT / name.format(language)).read_text(encoding="utf-8")


@pytest.mark.parametrize("language", LANGUAGES)
def test_world_model_page_matches_the_schema(language: str) -> None:
    page = _read("docs/world-model{}.md", language)
    computed = {"code_sha256", "tests_sha256"}
    for kind, fields in schema.CONTENT_FIELDS.items():
        row = next(line for line in page.splitlines() if line.startswith(f"| `{kind}`"))
        for name in set(fields) - computed:
            assert f"`{name}`" in row or f"`{name}[]`" in row, (kind, name)
    for status in {status for table in schema.TRANSITIONS.values() for status in table}:
        assert f"`{status}`" in page
    for name in (*schema.NODE_TYPES, *schema.ACTION_FIELDS):
        assert f"`{name}`" in page or f"`{name}[]`" in page
    for number in (schema.DEFAULT_TIMEOUT_S, schema.MAX_TIMEOUT_S, schema.MAX_STREAM_BYTES // 1024,
                   schema.EPISODE_RETENTION_DAYS, schema.EPISODE_IDLE_SECONDS // 60, schema.EXIT_SERVICE_UNAVAILABLE):
        assert re.search(rf"\b{number}\b", page), number
    for variable in (mcp_world.ENV_WORLD_MODEL, mcp_world.ENV_LEARNING):
        assert variable in page


@pytest.mark.parametrize("language", LANGUAGES)
def test_client_hook_snippets_are_valid_json_and_name_real_tools(language: str) -> None:
    text = _read("CLIENT_INTEGRATIONS{}.md", language)
    blocks = [json.loads(block) for block in re.findall(r"```json\n(.*?)```", text, re.DOTALL)]
    tools = {
        hook["tool"] for block in blocks for entries in block.get("hooks", {}).values()
        for entry in entries for hook in entry["hooks"]
    }
    assert tools == {"recent_context", "start_task", "consolidation_queue"}


@pytest.mark.parametrize("language", LANGUAGES)
def test_the_specification_lists_every_tool(language: str) -> None:
    import asyncio

    from turbo_memory_mcp.mcp_app import build_server

    text = _read("TECHNICAL_SPEC{}.md", language)
    server = build_server(lambda *_: {}, world=mcp_world.WorldSession())
    missing = [tool.name for tool in asyncio.run(server.list_tools()) if f"`{tool.name}(" not in text]
    assert missing == []


def test_the_skill_explains_the_loop_and_both_ways_to_run_a_procedure() -> None:
    text = SKILL.read_text(encoding="utf-8")
    for name in ("start_task", "finish_task", "update_world_model", "record_observation", "save_procedure",
                 "learning_due", "procedure test", "procedure run", "procedure approve", "expected_version"):
        assert name in text, name
