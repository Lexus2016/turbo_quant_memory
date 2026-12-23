"""Keep secrets out of the world model: refuse payloads that carry one, mask one in a program's output."""

from __future__ import annotations

import base64
import html
import json
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, quote_plus

from .schema import ERR_SECRET_IN_PAYLOAD, WorldError, one_line

if TYPE_CHECKING:
    from .store import WorldStore

MASK = "***"
_MIN_FORM_CHARS = 4
_ESCAPE_RE = re.compile("%[0-9A-F]{2}")
# A stored value such as "postgres" or "admin" is also an ordinary word. Refusing every text that
# holds it would stop learning, so only values that cannot be a word are looked for.
_MIN_VAULT_CHARS = 6
_WORD_CHARS = 16
_MIN_DIGITS = 8  # a shorter number, such as 100000, turns up in ordinary data
_WORDS_RE = re.compile(r"[^\W\d_]+(?:[-_. ][^\W\d_]+)*(?:[-_.]\d{1,2})?")  # postgres, us-east-1
_CREDENTIAL_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|\b(?:sk|rk|pk)[-_](?:live|test|ant|proj)[-_][A-Za-z0-9_-]{16,}"
    r"|\bgh[pousr]_[A-Za-z0-9]{36,}|\bgithub_pat_[A-Za-z0-9_]{40,}"
    r"|\bxox[abprs]-[A-Za-z0-9-]{20,}|\bAKIA[0-9A-Z]{16}\b|\bAIza[0-9A-Za-z_-]{35}\b"
    r"|\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
)


def _escaped(text: str) -> set[str]:
    """One layer of the escaping that programs apply when they print a text."""

    layer = {
        json.dumps(text)[1:-1], json.dumps(text, ensure_ascii=False)[1:-1], text.replace("/", "\\/"), repr(text)[1:-1],
        repr(text.encode("utf-8"))[2:-1], html.escape(text), html.escape(text, quote=False),
        html.escape(text).replace("&#x27;", "&#39;"), html.escape(text).replace("&#x27;", "&apos;"),
        text.replace("'", "'\"'\"'"), text.replace("'", "'\\''"),
        json.dumps(text)[1:-1].replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"),
    }
    kept = ("", "/", "+=", "+=/")
    for encoded in (*(quote(text, safe=safe) for safe in kept), *(quote_plus(text, safe=safe) for safe in kept)):
        layer.update({encoded, _ESCAPE_RE.sub(lambda match: match.group(0).lower(), encoded)})
    return layer


def secret_forms(value: str) -> set[str]:
    """The ways a program is likely to print a value: raw, escaped up to three times, base64 and hex."""

    value = value.strip()  # a value stored from a file often ends in a line break that no text repeats
    if not value:
        return set()
    raw = value.encode("utf-8")
    forms = {raw.hex(), raw.hex().upper()}
    for encode in (base64.b64encode, base64.urlsafe_b64encode):
        text = encode(raw).decode("ascii")
        forms.update({text, text.rstrip("="), quote(text, safe=""), quote(text), text.replace("/", "\\/")})
        # Inside a longer text, such as "user:password", the same bytes encode differently at each of
        # three offsets. These are the characters that depend on nothing but the secret.
        for offset in range(3):
            shifted = encode(b"\0" * offset + raw).decode("ascii").rstrip("=")
            whole = (offset + len(raw)) * 8 // 6
            forms.add(shifted[-(-offset * 8 // 6):whole])
    once = _escaped(value)
    twice = {form for text in once for form in _escaped(text)}
    forms.update({value}, once, twice, (json.dumps(text)[1:-1] for text in twice))
    return {form for form in forms if len(form) >= min(len(value), _MIN_FORM_CHARS)}


def mask(text: str, secrets: Iterable[str]) -> str:
    """Replace every form of every secret, longest first so that no part of one is left behind."""

    return _replace(text, _longest_first(secrets))


def mask_json(value: Any, secrets: Iterable[str]) -> Any:
    """Mask decoded JSON too: any character may be written as ``\\uXXXX``, which hides a secret from ``mask``."""

    return _mask_node(value, _longest_first(secrets))


def _longest_first(secrets: Iterable[str]) -> list[str]:
    return sorted({form for value in secrets for form in secret_forms(value)}, key=len, reverse=True)


def _replace(text: str, forms: Sequence[str]) -> str:
    for form in forms:
        text = text.replace(form, MASK)
    return text


def _mask_node(node: Any, forms: Sequence[str]) -> Any:
    if isinstance(node, str):
        return _replace(node, forms)
    if isinstance(node, Mapping):
        return {_replace(str(name), forms): _mask_node(item, forms) for name, item in node.items()}
    if isinstance(node, list):
        return [_mask_node(item, forms) for item in node]
    return node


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
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        yield str(value)


def ensure_no_secrets(world: WorldStore, payload: Any) -> None:
    """Raise ``secret_in_payload`` when a string holds a well-known credential or a value from the project's vault."""

    texts = list(_strings(payload))
    # Line breaks become spaces before a text is stored, which can put a broken secret together again.
    whole = "\0".join([*texts, *(one_line(text) for text in texts)])
    if _CREDENTIAL_RE.search(whole):
        raise _refusal("a credential")
    for name, value in vault_values(world).items():
        if any(form in whole for form in secret_forms(value)):
            raise _refusal(f"the value of the secret {name!r}")


def _refusal(what: str) -> WorldError:
    return WorldError(
        ERR_SECRET_IN_PAYLOAD, f"the payload contains {what}",
        "Remove the value. Store it with set_secret and refer to it by name (procedure manifest: secrets[]).",
    )


def vault_values(world: WorldStore) -> dict[str, str]:
    """The vault values that cannot be mistaken for ordinary words. Read for one use and not kept."""

    from ..secrets import SecretsStore

    vault = SecretsStore(world.memory.storage_root, world.memory.project.project_id)
    try:
        values = vault.values()
    except Exception:
        # A locked vault cannot be compared with. The check of shapes has run, and refusing
        # every write until the key is back would stop all learning.
        return {}
    return {
        name: value for name, value in values.items()
        if len(value.strip()) >= _least_length(value.strip())
    }


def _least_length(value: str) -> int:
    if _WORDS_RE.fullmatch(value):
        return _WORD_CHARS
    return _MIN_DIGITS if value.isdigit() else _MIN_VAULT_CHARS


__all__ = ["MASK", "ensure_no_secrets", "mask", "mask_json", "secret_forms", "vault_values"]
