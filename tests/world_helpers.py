"""Shared set-up of the world-model tests: one temporary project driven through the real dispatcher."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from turbo_memory_mcp import retrieval_index
from turbo_memory_mcp.dispatch_common import build_runtime_context
from turbo_memory_mcp.dispatcher import make_local_dispatcher
from turbo_memory_mcp.locks import ScopeLocks
from turbo_memory_mcp.server import TOOL_HANDLERS
from turbo_memory_mcp.world.store import WorldStore

RULE = {
    "when": "publishing to TikTok", "then": "publish at 18:00", "why": "the audience is online",
    "exceptions": [], "acceptance": "the slot is 18:00",
}
NODE = {
    "node_type": "command", "purpose": "shows busy slots",
    "actions": [{"trigger": "calendar DATE", "preconditions": [], "expected_effect": "lists busy times"}],
}


class WordEmbedder:
    """A fast stand-in for the real model: texts sharing words get similar vectors."""

    def encode(self, texts: Sequence[str]) -> list[list[float]]:
        vectors = []
        for text in texts:
            vector = [0.0] * 384
            for word in text.casefold().split():
                vector[int(hashlib.md5(word.strip(".,:;?!").encode()).hexdigest(), 16) % 384] += 1.0
            vectors.append(vector if any(vector) else [1.0] * 384)
        return vectors


class World:
    """One client session of one project."""

    def __init__(self, tmp_path: Path, *, session: str = "s1", learning: bool = True) -> None:
        self.root = tmp_path / "project"
        self.root.mkdir(exist_ok=True)
        self.env = {
            "TQMEMORY_HOME": str(tmp_path / "home"), "TQMEMORY_PROJECT_ROOT": str(self.root),
            "TQMEMORY_PROJECT_ID": "studio", "TQMEMORY_PROJECT_NAME": "Studio",
        }
        self.context = {"session": session, "client": "test-client", "learning": learning}
        self._dispatch = make_local_dispatcher(scope_locks=ScopeLocks(), dispatch_lock_timeout=10)
        assert "health" in TOOL_HANDLERS

    def session(self, name: str, *, learning: bool = True) -> World:
        """Another client session of the same project."""
        return World(self.root.parent, session=name, learning=learning)

    def __call__(self, tool: str, **kwargs: Any) -> Any:
        return self._dispatch(tool, {**kwargs, "_cwd": str(self.root), "_environ": self.env, "_world": self.context})

    @property
    def store(self) -> WorldStore:
        _, memory = build_runtime_context(cwd=self.root, environ=self.env)
        return WorldStore(memory)

    def reviewed(self, feedback: str, *, source: str = "human", outcome: str = "failure", task_type: str = "") -> str:
        """A finished task with a verdict; returns its episode id."""
        episode_id = self("start_task", goal="prepare a package", task_type=task_type)["episode_id"]
        done = self("finish_task", episode_id=episode_id, outcome=outcome, outcome_source=source, feedback=feedback)
        assert done["status"] == "ok", done
        return episode_id

    def rule(self, key: str = "slot", *, source: str = "human", **content: Any) -> dict[str, Any]:
        """Create a rule from a reviewed task; returns the applied operation."""
        episode_id = self.reviewed("wrong slot", source=source)
        answer = self(
            "update_world_model", episode_ids=[episode_id],
            ops=[{"op": "create", "kind": "rule", "key": key, "content": {**RULE, **content}}],
        )
        assert answer["status"] == "ok", answer
        return answer["applied"][0]


@pytest.fixture(name="world")
def world_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    monkeypatch.setattr(retrieval_index, "build_default_embedder", WordEmbedder)
    return World(tmp_path)
