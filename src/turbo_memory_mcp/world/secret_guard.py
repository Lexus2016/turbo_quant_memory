"""Refuse payloads that carry a recognizable credential: the world model must never hold one.

The check knows the shapes of common credentials. It does not read the secrets
vault, so an unremarkable password pasted into a rule is not recognized here.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from .schema import ERR_SECRET_IN_PAYLOAD, WorldError

_CREDENTIAL_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|\b(?:sk|rk|pk)[-_](?:live|test|ant|proj)[-_][A-Za-z0-9_-]{16,}"
    r"|\bgh[pousr]_[A-Za-z0-9]{36,}|\bgithub_pat_[A-Za-z0-9_]{40,}"
    r"|\bxox[abprs]-[A-Za-z0-9-]{20,}|\bAKIA[0-9A-Z]{16}\b|\bAIza[0-9A-Za-z_-]{35}\b"
    r"|\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
)


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for name, item in value.items():
            yield str(name)
            yield from _strings(item)
    elif isinstance(value, Sequence) and not isinstance(value, bytes):
        for item in value:
            yield from _strings(item)


def ensure_no_secrets(payload: Any) -> None:
    """Raise ``secret_in_payload`` when any string in the payload has the shape of a credential."""

    if any(_CREDENTIAL_RE.search(text) for text in _strings(payload)):
        raise WorldError(
            ERR_SECRET_IN_PAYLOAD,
            "the payload contains a credential",
            "Remove the value. Store it with set_secret and refer to it by name (procedure manifest: secrets[]).",
        )


__all__ = ["ensure_no_secrets"]
