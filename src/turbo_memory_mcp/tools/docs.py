"""Markdown indexing and knowledge-base lint tools."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..dispatch_common import build_runtime_context
from ..index_sync import _apply_project_index_sync_plan
from ..ingestion import index_paths_with_sync_plan
from ..knowledge_lint import lint_knowledge_base


def _tool_index_paths(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return index_paths_impl(
        paths=kwargs.get("paths"),
        mode=str(kwargs.get("mode", "incremental")),
        cwd=cwd,
        environ=environ,
    )


def _tool_lint_knowledge_base(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return lint_knowledge_base_impl(
        paths=kwargs.get("paths"),
        max_issues=int(kwargs.get("max_issues", 200)),
        include_world=bool(kwargs.get("_world")),
        cwd=cwd,
        environ=environ,
    )


def index_paths_impl(
    paths: list[str] | None = None,
    *,
    mode: str = "incremental",
    cwd: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    _, store = build_runtime_context(cwd=cwd, environ=environ)
    runtime_cwd = Path(cwd).expanduser().resolve() if cwd is not None else store.project.project_root
    payload, sync_plan = index_paths_with_sync_plan(store, paths=paths, mode=mode, cwd=runtime_cwd)
    _apply_project_index_sync_plan(store, sync_plan)
    return payload


def lint_knowledge_base_impl(
    paths: list[str] | None = None,
    *,
    max_issues: int = 200,
    include_world: bool = False,
    cwd: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    _, store = build_runtime_context(cwd=cwd, environ=environ)
    runtime_cwd = Path(cwd).expanduser().resolve() if cwd is not None else store.project.project_root
    return lint_knowledge_base(
        store, paths=paths, max_issues=max_issues, include_world=include_world, cwd=runtime_cwd
    )
