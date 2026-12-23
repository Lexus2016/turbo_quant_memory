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
# \\uXXXX (a pair for a character beyond the basic plane), \\xXX, an HTML reference, an ASCII percent code,
# and any other run of backslashes.
_ESCAPE_LAYERS = 4
_LINE_CHARS = str.maketrans("\a\b\f\n\r\t\v", "abfnrtv")
_ANY_ESCAPE_RE = re.compile(
    r"\\+u([dD][89abAB][0-9a-fA-F]{2})\\+u([dD][c-fC-F][0-9a-fA-F]{2})"
    r"|\\+u([0-9a-fA-F]{4})|\\+x([0-9a-fA-F]{2})|&#[xX]0*([0-9a-fA-F]{1,5});|%([0-7][0-9a-fA-F])"
    r"|&#0*([0-9]{1,6});|\\+"
)
# A stored value such as "postgres" or "admin" is also an ordinary word. Refusing every text that
# holds it would stop learning, so only values that cannot be a word are looked for.
_MIN_VAULT_CHARS = 6
_WORD_CHARS = 16
_MIN_DIGITS = 8  # a shorter number, such as 100000 or 1,500.75, turns up in ordinary data
_NUMBER_RE = re.compile(r"[-+]?[\d.,_ ]+")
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


def plain_view(text: str) -> tuple[str, list[int]]:
    """``text`` with its escapes undone, and where in ``text`` each character of the result begins.

    A program may escape any character it likes, so the variants of a secret
    cannot all be listed; undoing the escapes leaves one. Backslashes are left
    out: before an escape, one that belongs to the secret looks like one more
    level of nesting. For the same reason a line break becomes the letter that
    escapes write it with. The last position is the end of the text.
    """

    view, starts = _undone_once(text)
    for _ in range(_ESCAPE_LAYERS - 1):  # %5C%75 and the like: undoing one escape can complete another
        if _ANY_ESCAPE_RE.search(view) is None:
            break
        view, inner = _undone_once(view)
        starts = [starts[position] for position in inner]
    return view.translate(_LINE_CHARS), starts


def _undone_once(text: str) -> tuple[str, list[int]]:
    view: list[str] = []
    starts: list[int] = []
    cursor = 0
    for match in _ANY_ESCAPE_RE.finditer(text):
        view.append(text[cursor:match.start()])
        starts.extend(range(cursor, match.start()))
        shown = _undone(match).replace("\\", "")
        view.append(shown)
        starts.extend([match.start()] * len(shown))
        cursor = match.end()
    view.append(text[cursor:])
    starts.extend(range(cursor, len(text) + 1))
    return "".join(view), starts


def _undone(match: re.Match[str]) -> str:
    high, low, *codes, decimal = match.groups()
    if high:
        return chr(0x10000 + ((int(high, 16) - 0xD800) << 10) + int(low, 16) - 0xDC00)
    code = next((item for item in codes if item), None)
    if code is not None:
        return chr(int(code, 16))
    return chr(int(decimal)) if decimal else ""


def plain_secrets(secrets: Iterable[str]) -> list[str]:
    """What to look for in a ``plain_view``, longest first."""

    views = {plain_view(value.strip())[0] for value in secrets}
    return sorted((view for view in views if len(view) >= _MIN_FORM_CHARS), key=len, reverse=True)


def mask(text: str, secrets: Iterable[str]) -> str:
    """Replace every form of every secret, longest first so that no part of one is left behind."""

    return _replace(text, *_wanted(secrets))


def mask_json(value: Any, secrets: Iterable[str]) -> Any:
    """Mask the names and texts of decoded JSON."""

    return _mask_node(value, *_wanted(secrets))


def _wanted(secrets: Iterable[str]) -> tuple[list[str], list[str]]:
    values = list(secrets)
    return sorted({form for value in values for form in secret_forms(value)}, key=len, reverse=True), plain_secrets(values)


def _replace(text: str, forms: Sequence[str], plain: Sequence[str]) -> str:
    for form in forms:
        text = text.replace(form, MASK)
    if _ANY_ESCAPE_RE.search(text) is None:
        return text
    for secret in plain:
        view, starts = plain_view(text)
        parts, cursor, found = [], 0, view.find(secret)
        while found >= 0:
            end = found + len(secret)
            parts += [text[cursor:starts[found]], MASK]
            cursor, found = starts[end], view.find(secret, end)
        text = "".join([*parts, text[cursor:]])
    return text


def _mask_node(node: Any, forms: Sequence[str], plain: Sequence[str]) -> Any:
    if isinstance(node, str):
        return _replace(node, forms, plain)
    if isinstance(node, Mapping):
        return {_replace(str(name), forms, plain): _mask_node(item, forms, plain) for name, item in node.items()}
    if isinstance(node, list):
        return [_mask_node(item, forms, plain) for item in node]
    return node


def _strings(value: Any) -> Iterator[str]:
    """Every text and number in a payload, in no particular order. A loop, so that no nesting is too deep."""

    waiting = [value]
    while waiting:
        item = waiting.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, Mapping):
            yield from map(str, item)
            waiting.extend(item.values())
        elif isinstance(item, Sequence) and not isinstance(item, bytes):
            waiting.extend(item)
        elif isinstance(item, (int, float)) and not isinstance(item, bool):
            yield str(item)


def ensure_no_secrets(world: WorldStore, payload: Any) -> None:
    """Raise ``secret_in_payload`` when a string holds a well-known credential or a value from the project's vault."""

    texts = list(_strings(payload))
    # Line breaks become spaces before a text is stored, which can put a broken secret together again.
    whole = "\0".join([*texts, *(one_line(text) for text in texts)])
    view = plain_view(whole)[0]
    if _CREDENTIAL_RE.search(whole) or _CREDENTIAL_RE.search(view):
        raise _refusal("a credential")
    for name, value in vault_values(world).items():
        if any(form in whole for form in secret_forms(value)) or any(form in view for form in plain_secrets([value])):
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
    if _NUMBER_RE.fullmatch(value) and sum(char.isdigit() for char in value) < _MIN_DIGITS:
        return len(value) + 1
    return _MIN_VAULT_CHARS


__all__ = ["MASK", "ensure_no_secrets", "mask", "mask_json", "plain_secrets", "plain_view", "secret_forms", "vault_values"]
