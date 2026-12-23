"""Knowledge-graph relation tools."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..dispatch_common import (
    _normalize_scope,
    _validate_entity_uri,
    build_runtime_context,
)
from ..store import (
    GLOBAL_SCOPE,
    PROJECT_SCOPE,
)


def _tool_link_entities(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return link_entities_impl(
        str(kwargs["source_uri"]),
        str(kwargs["target_uri"]),
        str(kwargs["relation_type"]),
        scope=str(kwargs.get("scope", "project")),
        cwd=cwd,
        environ=environ,
    )


def _tool_unlink_entities(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return unlink_entities_impl(
        str(kwargs["source_uri"]),
        str(kwargs["target_uri"]),
        relation_type=kwargs.get("relation_type"),
        scope=str(kwargs.get("scope", "project")),
        cwd=cwd,
        environ=environ,
    )


def _tool_get_related_entities(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return get_related_entities_impl(
        str(kwargs["uri"]),
        relation_type=kwargs.get("relation_type"),
        scope=str(kwargs.get("scope", "hybrid")),
        cwd=cwd,
        environ=environ,
    )


def link_entities_impl(
    source_uri: str,
    target_uri: str,
    relation_type: str,
    *,
    scope: str = "project",
    cwd: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    resolved_scope = _normalize_scope(scope)
    if resolved_scope not in (PROJECT_SCOPE, GLOBAL_SCOPE):
        raise ValueError(f"Unsupported scope: {scope}")
    if not relation_type.strip():
        raise ValueError("link_entities requires a non-empty relation_type.")
    source_clean = _validate_entity_uri(source_uri, field="source_uri")
    target_clean = _validate_entity_uri(target_uri, field="target_uri")

    _, store = build_runtime_context(cwd=cwd, environ=environ)
    relation = store.add_relation(
        source=source_clean,
        target=target_clean,
        relation_type=relation_type.strip(),
        scope=resolved_scope,
    )
    
    return {
        "action": "linked",
        "relation": relation,
        "scope": resolved_scope,
    }


def unlink_entities_impl(
    source_uri: str,
    target_uri: str,
    *,
    relation_type: str | None = None,
    scope: str = "project",
    cwd: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    resolved_scope = _normalize_scope(scope)
    if resolved_scope not in (PROJECT_SCOPE, GLOBAL_SCOPE):
        raise ValueError(f"Unsupported scope: {scope}")
    if not source_uri.strip():
        raise ValueError("unlink_entities requires a non-empty source_uri.")
    if not target_uri.strip():
        raise ValueError("unlink_entities requires a non-empty target_uri.")
        
    _, store = build_runtime_context(cwd=cwd, environ=environ)
    changed = store.remove_relation(
        source=source_uri.strip(),
        target=target_uri.strip(),
        relation_type=relation_type.strip() if relation_type else None,
        scope=resolved_scope,
    )
    
    return {
        "action": "unlinked",
        "changed": changed,
        "scope": resolved_scope,
    }


def get_related_entities_impl(
    uri: str,
    *,
    relation_type: str | None = None,
    scope: str = "hybrid",
    cwd: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    if not uri.strip():
        raise ValueError("get_related_entities requires a non-empty uri.")
        
    _, store = build_runtime_context(cwd=cwd, environ=environ)
    relations = store.get_relations_for_entity(
        uri=uri.strip(),
        relation_type=relation_type.strip() if relation_type else None,
        scope=scope,
    )
    
    return {
        "uri": uri.strip(),
        "relations": relations,
        "scope": scope,
    }
