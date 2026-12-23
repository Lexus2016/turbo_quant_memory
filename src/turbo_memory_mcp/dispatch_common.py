"""Helpers shared by the dispatcher and the tool families."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .daemon import _startup_log
from .identity import (
    ProjectIdentity,
    resolve_project_identity,
)
from .store import (
    MemoryStore,
    reconcile_project_identity,
    resolve_storage_root,
)

# Bounded wait for the shared dispatch lock before failing fast (issue #103).
#
# Without a bound, a slow or runaway operation (e.g. a hydration stuck on a
# dead embedding backend, or a wedged primary) makes every concurrent caller —
# the primary's stdio handler AND proxied daemon calls from other agent
# profiles — queue on the RLock for the full MCP host tool-call timeout (up to
# 600s in the field), surfacing as the 420s-class hard timeouts. A short bound
# converts that queue into an explicit, retryable "server busy" error so the
# host fails fast instead of hanging and can back off.
DISPATCH_LOCK_TIMEOUT_SECONDS = 30.0

# Field override for the bound above, in seconds. A value <= 0 restores the old
# unbounded wait — the escape hatch when a deployment legitimately holds the
# lock longer than the default (a large `index_paths` run, a cold embedding
# backend) and would rather queue than get "server busy". Unparseable values
# fall back to the default.
ENV_DISPATCH_LOCK_TIMEOUT = "TQMEMORY_DISPATCH_LOCK_TIMEOUT"


def _resolve_dispatch_lock_timeout(environ: Mapping[str, str] | None = None) -> float:
    """Read the dispatch-lock bound from the environment, else the default."""

    env = os.environ if environ is None else environ
    raw = str(env.get(ENV_DISPATCH_LOCK_TIMEOUT, "")).strip()
    if not raw:
        return DISPATCH_LOCK_TIMEOUT_SECONDS
    try:
        return float(raw)
    except ValueError:
        _startup_log(
            f"{ENV_DISPATCH_LOCK_TIMEOUT}={raw!r} is not a number, "
            f"using default {DISPATCH_LOCK_TIMEOUT_SECONDS:g}s"
        )
        return DISPATCH_LOCK_TIMEOUT_SECONDS


# Entity schemes that are hierarchical (authority-based) and therefore MUST use
# the '<scheme>://<rest>' form. This is exactly where agents typo 'note:abc' for
# 'note://abc'. Other schemes (mailto:, urn:, tel:, ...) are accepted in the
# bare '<scheme>:<rest>' form per RFC 3986.
_HIERARCHICAL_ENTITY_SCHEMES = frozenset({"note", "file", "issue", "task", "world", "http", "https"})


def _is_entity_uri(value: str) -> bool:
    """True if `value` is a well-formed entity URI. Caller must pre-strip."""
    scheme, sep, rest = value.partition(":")
    if not (
        sep
        and rest
        and scheme
        and scheme[0].isalpha()
        and all(ch.isalnum() or ch in "+.-" for ch in scheme)
    ):
        return False
    if scheme.lower() in _HIERARCHICAL_ENTITY_SCHEMES:
        # These require the '//' authority separator; 'note:abc' is a typo.
        return rest.startswith("//") and len(rest) > 2
    return True


def _validate_entity_uri(uri: str, *, field: str) -> str:
    text = uri.strip()
    if not _is_entity_uri(text):
        raise ValueError(
            f"Invalid {field} {uri!r}: entity URIs must be '<scheme>://<rest>' for "
            "note/file/issue/task/http(s) (e.g. note://<note_id>, file://<relative/path>, "
            "issue://BUG-404) — did you forget the '//'?"
        )
    return text


def build_runtime_context(
    *,
    cwd: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[ProjectIdentity, MemoryStore]:
    candidate = resolve_project_identity(cwd=cwd, environ=environ)
    storage_root = resolve_storage_root(environ)
    # Reconcile the pure git/path identity against existing buckets so a repo
    # that gains (or loses) a git remote keeps its original memory bucket
    # instead of silently splitting into a fresh one.
    project = reconcile_project_identity(candidate, storage_root, cwd=cwd)
    store = MemoryStore(project, storage_root=storage_root)
    return project, store


def build_current_project_payload(project: ProjectIdentity) -> dict[str, Any]:
    return {
        "project_id": project.project_id,
        "project_name": project.project_name,
        "project_root": str(project.project_root),
        "identity_kind": project.identity_kind,
    }


def build_content_preview(content: str, limit: int = 160) -> str:
    normalized = " ".join(content.split())
    if len(normalized) <= limit:
        return normalized
    return normalized[: limit - 1].rstrip() + "…"


def _normalize_scope(scope: str) -> str:
    return scope.strip().lower()


def _sync_with_warning(action: Callable[[], None]) -> str | None:
    try:
        action()
    except Exception as exc:
        return f"Retrieval sync deferred: {exc}"
    return None
