"""Workspace-coordination tool bodies: status block, file history and restore."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from ..workspace.models import FILE_CHANGED, FILE_DELETED, SessionRow, VersionRecord
from ..workspace.paths import to_relative
from ..workspace.runtime import WorkspaceRuntime
from ..workspace.status import iso_time, writer_hint

WORKSPACE_DISABLED_REASON = "TQMEMORY_WORKSPACE_DISABLE is set"


def _describe_workspace(workspace: WorkspaceRuntime | None) -> dict[str, Any]:
    """The ``workspace`` block of health and server_info; fails open to a degraded block."""

    if workspace is None:
        return _fallback_workspace_block(
            enabled=False, state="disabled", reason=WORKSPACE_DISABLED_REASON
        )
    try:
        return workspace.describe()
    except Exception as exc:
        return _fallback_workspace_block(
            enabled=True, state="degraded", reason=str(exc) or type(exc).__name__
        )


def _fallback_workspace_block(*, enabled: bool, state: str, reason: str) -> dict[str, Any]:
    """Same keys as WorkspaceRuntime.describe(), for when no runtime can describe itself."""

    return {
        "enabled": enabled,
        "state": state,
        "reason": reason,
        "workspace": None,
        "db_path": None,
        "live_sessions": None,
        "idle_sessions": None,
        "journal": {
            "state": "off",
            "reason": None,
            "owner_session": None,
            "over_cap": False,
            "this_session_owns": False,
        },
        "coverage": None,
    }


_NOT_RUNNING_REASON = "change journal is not running"
_HINT_PAGE_SIZE = 200
_HINT_SCAN_LIMIT = 5000


def _no_journal(workspace: WorkspaceRuntime) -> dict[str, Any]:
    """Why the journal cannot serve a request: a failed database is degraded, a refused or stopped journal unavailable."""

    if workspace.db is None:
        return {"status": "degraded", "reason": workspace.degraded_reason or "coordination database is not open"}
    reason = (
        workspace.workspace.journal_refusal
        or workspace.journal_state().get("reason")
        or workspace.degraded_reason
        or _NOT_RUNNING_REASON
    )
    return {"status": "unavailable", "reason": reason}


def _change_details(workspace: WorkspaceRuntime, version_ids: set[int]) -> dict[int, dict[str, Any]]:
    """Recorded event detail for the given versions, found by scanning the change events newest first.

    Bounded by ``_HINT_SCAN_LIMIT``; a read failure yields no details, so hints fall back to what the version row says.
    """

    db = workspace.db
    if db is None or not version_ids:
        return {}
    root_key = workspace.workspace.root_key
    found: dict[int, dict[str, Any]] = {}
    try:
        upper = db.max_event_id(root_key)
        before = upper + 1
        scanned = 0
        while len(found) < len(version_ids) and scanned < _HINT_SCAN_LIMIT:
            page = db.events_window(
                root_key,
                (FILE_CHANGED, FILE_DELETED),
                upper_id=upper,
                before_id=before,
                limit=_HINT_PAGE_SIZE,
            )
            if not page:
                break
            for event in page:
                version_id = event.detail.get("version_id")
                if isinstance(version_id, int) and version_id in version_ids:
                    found[version_id] = event.detail
            scanned += len(page)
            before = page[-1].event_id
    except Exception:
        return found
    return found


def _session_rows(workspace: WorkspaceRuntime) -> dict[str, SessionRow] | None:
    """Live session rows by id, or None when the table could not be read. A failed read is never "no sessions"."""

    db = workspace.db
    if db is None:
        return None
    try:
        return {row.session_id: row for row in db.list_sessions(workspace.workspace.root_key)}
    except Exception:
        return None


def _writer_hint(
    record: VersionRecord,
    sessions: Mapping[str, SessionRow] | None,
    detail: Mapping[str, Any] | None,
) -> str:
    """A hint about who may have written a version. Inferred writers are never stated as fact, a failed lookup
    never asserts that a session ended, and a version without a recorded feature is never labelled with the
    session's current feature."""

    recorded = detail.get("feature") if detail is not None else None
    feature = recorded if isinstance(recorded, str) else ""
    if record.attribution != "inferred":
        return writer_hint(record.attribution, None, feature)
    if sessions is None:
        uncertain = "inside another session's announced area"
        return f"{uncertain} ({feature})" if feature else uncertain
    session = sessions.get(record.session_id) if record.session_id is not None else None
    if session is None and feature:
        return f"inside an announced area ({feature}); that session has ended"
    return writer_hint(record.attribution, session, feature)


def _version_view(record: VersionRecord, hint: str) -> dict[str, Any]:
    return {
        "version_id": record.version_id,
        "kind": record.kind,
        "size": record.size,
        "observed_at": iso_time(record.observed_at),
        "attribution": record.attribution,
        "session_id": record.session_id,
        "writer_hint": hint,
    }


def _file_history(workspace: WorkspaceRuntime, path: str, limit: int) -> dict[str, Any]:
    journal = workspace.journal
    if journal is None:
        return _no_journal(workspace)
    rel = to_relative(workspace.workspace, path.replace("\\", "/"))
    records = journal.history(rel, limit)
    details = _change_details(workspace, {record.version_id for record in records})
    sessions = _session_rows(workspace)
    return {
        "status": "ok",
        "path": rel,
        "versions": [
            _version_view(record, _writer_hint(record, sessions, details.get(record.version_id)))
            for record in records
        ],
    }


def _restore_file(workspace: WorkspaceRuntime, path: str, version: str) -> dict[str, Any]:
    target: int | Literal["HEAD"]
    if version == "HEAD":
        target = "HEAD"
    elif version.isdecimal():
        target = int(version)
    else:
        return {"status": "error", "reason": "version must be a version id or HEAD"}
    journal = workspace.journal
    if journal is None:
        return _no_journal(workspace)
    rel = to_relative(workspace.workspace, path.replace("\\", "/"))
    return journal.restore(rel, target)
