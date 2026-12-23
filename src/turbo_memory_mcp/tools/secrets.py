"""Secrets-vault tools."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..contracts import (
    build_delete_secret_payload,
    build_get_secret_missing_payload,
    build_get_secret_payload,
    build_list_secrets_payload,
    build_secret_error_payload,
    build_set_secret_payload,
)
from ..dispatch_common import (
    build_runtime_context,
)
from ..secrets import (
    AuditLog,
    MasterKeyUnavailable,
    SecretsStore,
    VaultDecryptError,
)


def _tool_set_secret(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return set_secret_impl(
        str(kwargs["name"]),
        str(kwargs["value"]),
        cwd=cwd,
        environ=environ,
    )


def _tool_get_secret(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return get_secret_impl(str(kwargs["name"]), cwd=cwd, environ=environ)


def _tool_list_secrets(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return list_secrets_impl(cwd=cwd, environ=environ)


def _tool_delete_secret(kwargs: Mapping[str, Any], *, cwd: Any, environ: Any) -> Any:
    return delete_secret_impl(str(kwargs["name"]), cwd=cwd, environ=environ)


def _vault_error_hint(exc: Exception) -> str:
    """Build a non-empty, surfaceable hint for an unexpected vault error.

    Guards against the original bug where ``str(InvalidTag()) == ""`` produced
    an opaque, message-less MCP error (DEFECT A backstop).
    """
    detail = str(exc).strip()
    return f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__


def set_secret_impl(
    name: str,
    value: str,
    *,
    cwd: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    project, mem_store = build_runtime_context(cwd=cwd, environ=environ)
    vault = SecretsStore(mem_store.storage_root, project.project_id)
    try:
        vault.set(name, value)
    except MasterKeyUnavailable as exc:
        return build_secret_error_payload(
            name=name,
            project_id=project.project_id,
            code="master_key_unavailable",
            setup_hint=str(exc),
        )
    except VaultDecryptError as exc:
        return build_secret_error_payload(
            name=name,
            project_id=project.project_id,
            code="master_key_mismatch",
            setup_hint=str(exc),
        )
    except Exception as exc:  # backstop: never an empty, opaque MCP error again
        return build_secret_error_payload(
            name=name,
            project_id=project.project_id,
            code="vault_error",
            setup_hint=_vault_error_hint(exc),
        )
    AuditLog(vault.secrets_dir).record("set", name)
    return build_set_secret_payload(name=name, project_id=project.project_id)


def get_secret_impl(
    name: str,
    *,
    cwd: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    project, mem_store = build_runtime_context(cwd=cwd, environ=environ)
    vault = SecretsStore(mem_store.storage_root, project.project_id)
    try:
        value = vault.get(name)
    except MasterKeyUnavailable as exc:
        return build_secret_error_payload(
            name=name,
            project_id=project.project_id,
            code="master_key_unavailable",
            setup_hint=str(exc),
        )
    except VaultDecryptError as exc:
        return build_secret_error_payload(
            name=name,
            project_id=project.project_id,
            code="master_key_mismatch",
            setup_hint=str(exc),
        )
    except Exception as exc:  # backstop: never an empty, opaque MCP error again
        return build_secret_error_payload(
            name=name,
            project_id=project.project_id,
            code="vault_error",
            setup_hint=_vault_error_hint(exc),
        )
    if vault.secrets_dir.is_dir():
        AuditLog(vault.secrets_dir).record("get", name)
    if value is None:
        return build_get_secret_missing_payload(
            name=name, project_id=project.project_id
        )
    return build_get_secret_payload(
        name=name, project_id=project.project_id, secret_value=value
    )


def list_secrets_impl(
    *,
    cwd: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    project, mem_store = build_runtime_context(cwd=cwd, environ=environ)
    vault = SecretsStore(mem_store.storage_root, project.project_id)
    try:
        names = vault.list_names()
    except MasterKeyUnavailable as exc:
        return build_secret_error_payload(
            name="*",
            project_id=project.project_id,
            code="master_key_unavailable",
            setup_hint=str(exc),
        )
    except VaultDecryptError as exc:
        return build_secret_error_payload(
            name="*",
            project_id=project.project_id,
            code="master_key_mismatch",
            setup_hint=str(exc),
        )
    except Exception as exc:  # backstop: never an empty, opaque MCP error again
        return build_secret_error_payload(
            name="*",
            project_id=project.project_id,
            code="vault_error",
            setup_hint=_vault_error_hint(exc),
        )
    if vault.secrets_dir.is_dir():
        AuditLog(vault.secrets_dir).record("list", "*")
    return build_list_secrets_payload(
        names=names, project_id=project.project_id
    )


def delete_secret_impl(
    name: str,
    *,
    cwd: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    project, mem_store = build_runtime_context(cwd=cwd, environ=environ)
    vault = SecretsStore(mem_store.storage_root, project.project_id)
    try:
        deleted = vault.delete(name)
    except MasterKeyUnavailable as exc:
        return build_secret_error_payload(
            name=name,
            project_id=project.project_id,
            code="master_key_unavailable",
            setup_hint=str(exc),
        )
    except VaultDecryptError as exc:
        return build_secret_error_payload(
            name=name,
            project_id=project.project_id,
            code="master_key_mismatch",
            setup_hint=str(exc),
        )
    except Exception as exc:  # backstop: never an empty, opaque MCP error again
        return build_secret_error_payload(
            name=name,
            project_id=project.project_id,
            code="vault_error",
            setup_hint=_vault_error_hint(exc),
        )
    if vault.secrets_dir.is_dir():
        AuditLog(vault.secrets_dir).record("delete", name)
    return build_delete_secret_payload(
        name=name, project_id=project.project_id, deleted=deleted
    )
