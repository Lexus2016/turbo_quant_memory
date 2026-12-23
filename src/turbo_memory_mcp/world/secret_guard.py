"""Keep secrets out of the world model: refuse payloads that carry one, mask one in a program's output."""

from __future__ import annotations

import base64
import html
import json
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from html.entities import html5
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, quote_plus

from .schema import ERR_SECRET_IN_PAYLOAD, WorldError, one_line

if TYPE_CHECKING:
    from .store import WorldStore

MASK = "***"
_MIN_FORM_CHARS = 4
_ESCAPE_RE = re.compile("%[0-9A-F]{2}")
_ESCAPE_LAYERS = 6
_SAME_CHARS = str.maketrans("\a\b\f\n\r\t\v ", "abfnrtv+")
_LINE_ESCAPE_RE = re.compile(r"\\[nrt]")
# A field of a JSON secret is a secret itself when its name has one of these words: apiKey, client_secret, tokens.
_NAME_WORDS_RE = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+")
_PASSWORD_WORDS = frozenset(["password", "passwd", "passphrase", "pass", "pwd", "secret"])
_SECRET_WORDS = _PASSWORD_WORDS | frozenset(
    ["key", "token", "credential", "auth", "authorization", "bearer", "jwt", "private", "cookie", "session"]
)
_JOINED_NAME_RE = re.compile(r"(?:api|access|auth|secret|private|client|refresh|bearer|signing|encryption|master)(?:key|token|secret)")
# ... unless the name says that it is about something else: token_uri, private_key_id, authDomain, max_tokens.
_PUBLIC_ENDS = frozenset([
    "id", "url", "uri", "name", "user", "username", "email", "mail", "type", "host", "port", "domain",
    "endpoint", "server", "address", "region", "algorithm", "scope", "expiry", "expires", "in", "at", "count",
    "limit", "path", "file", "source", "timeout", "ttl", "mode", "enabled", "version", "label", "prefix",
    "length", "size", "method", "provider", "database", "db", "bucket", "project", "tenant", "cluster",
    "schema", "table", "account", "org", "role", "zone",
])
_PUBLIC_STARTS = frozenset({"public", "max", "min", "num"})
_ADDRESS_RE = re.compile(r"[a-z][a-z0-9+.-]*://[^@\s?]*|[^@\s:/]+@[^@\s]+|(?:[a-z0-9-]+\.)+[a-z]{2,24}(?::\d+)?")
# How secret a field is by its name: not at all; perhaps, the value decides; a key; keys by label; a password; passwords by label.
_OPEN, _PERHAPS, _KEY, _KEYS, _PASSWORD, _PASSWORDS = range(6)
_HEX = "[0-9a-fA-F]"
# One escaped character: \uXXXX (a pair beyond the basic plane), \u{X}, \UXXXXXXXX, \xXX and %XX (several for one
# character in UTF-8), an octal code, a numeric or named HTML reference. Any other run of backslashes is a match too.
_ANY_ESCAPE_RE = re.compile(
    rf"\\+u([dD][89abAB]{_HEX}{{2}})\\+u([dD][c-fC-F]{_HEX}{{2}})"
    rf"|((?:\\+x|%)[c-dC-D]{_HEX}(?:\\+x|%)[89abAB]{_HEX}|(?:\\+x|%)[eE]{_HEX}(?:(?:\\+x|%)[89abAB]{_HEX}){{2}}"
    rf"|(?:\\+x|%)[fF][0-4](?:(?:\\+x|%)[89abAB]{_HEX}){{3}})"
    rf"|\\+u({_HEX}{{4}})|\\+U({_HEX}{{8}})"
    rf"|\\+u\{{({_HEX}{{1,6}})\}}|\\+x({_HEX}{{2}})|&#[xX]0*({_HEX}{{1,6}});|%([0-7]{_HEX})"
    r"|\\+([0-3][0-7]{2})|&#0*([0-9]{1,7});|&([a-zA-Z][a-zA-Z0-9]{1,30};)|\\+"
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


def _encoded(value: str) -> set[str]:
    """Base64 and hex: the encodings that leave nothing of the value readable."""

    raw = value.encode("utf-8")
    forms = {raw.hex(), raw.hex().upper()}
    for encode in (base64.b64encode, base64.urlsafe_b64encode):
        text = encode(raw).decode("ascii")
        forms.update({text, text.rstrip("=")})
        # Inside a longer text, such as "user:password", the same bytes encode differently at each of
        # three offsets. These are the characters that depend on nothing but the secret.
        for offset in range(3):
            shifted = encode(b"\0" * offset + raw).decode("ascii").rstrip("=")
            whole = (offset + len(raw)) * 8 // 6
            forms.add(shifted[-(-offset * 8 // 6):whole])
    return forms


def _json_of(value: str) -> tuple[Any, bool]:
    """A secret that is JSON, or a piece of it such as ``"user": "a", "password": "b"``; the flag marks a piece."""

    for text, piece in ((value, False), (f"{{{value}}}", True), (f"[{value}]", True)):
        try:
            return json.loads(text), piece
        except (ValueError, RecursionError):
            continue
    return None, False


def _layouts(value: str) -> list[str]:
    """How a program may write a JSON secret after reading it: other spacing, order of names, Python's own notation."""

    item, piece = _json_of(value)
    if not isinstance(item, (dict, list)):
        return []
    texts = [repr(item)]
    for indent, separators in ((None, None), (None, (",", ":")), (2, None), (4, None)):
        for ordered in (False, True):
            texts.append(json.dumps(item, ensure_ascii=False, indent=indent, separators=separators, sort_keys=ordered))
    return [text[1:-1].strip() if piece else text for text in texts]


def secret_parts(value: str, *, declared: bool) -> list[str]:
    """The passwords, keys and tokens inside a JSON secret, at any depth. Each is a secret of its own; the rest is not.

    A part of a secret that nobody declared must not look like an ordinary word, just like a whole value.
    """

    parts: list[str] = []
    waiting: list[tuple[Any, int]] = [(_json_of(value)[0], _OPEN)]
    while waiting:
        item, secrecy = waiting.pop()
        if isinstance(item, dict):
            waiting.extend((part, _secrecy(name, secrecy)) for name, part in item.items())
        elif isinstance(item, list):
            waiting.extend((part, secrecy) for part in item)
        elif secrecy and isinstance(item, (str, int, float)) and not isinstance(item, bool):
            text = (item if isinstance(item, str) else json.dumps(item)).strip()
            if secrecy < _PASSWORD and _ADDRESS_RE.fullmatch(text):
                continue
            least = _least_length(text)
            if declared and secrecy >= _KEY:
                least = _MIN_FORM_CHARS if secrecy >= _PASSWORD else _MIN_VAULT_CHARS
            if len(text) >= least:
                parts.append(text)
    return parts


def _secrecy(name: str, inside: int) -> int:
    """How secret a field is by its name and by what holds it.

    Inside ``api_keys`` or ``tokens`` a name is the label of a key, even
    ``mail``. Inside ``credentials`` or ``auth`` it may also be a user name.
    """

    words = [word.lower() for word in _NAME_WORDS_RE.findall(name)]
    if not words or inside == _PASSWORDS:
        return inside
    if words[-2:] not in (["secret", "id"], ["session", "id"]) and (words[-1] in _PUBLIC_ENDS or words[0] in _PUBLIC_STARTS):
        return min(inside, _PERHAPS)
    last = words[-1]
    if last in _PASSWORD_WORDS:
        return _PASSWORD
    if last.removesuffix("s") in _PASSWORD_WORDS:
        return _PASSWORDS
    if last != "credentials" and last not in _SECRET_WORDS and _is_secret_word(last.removesuffix("s")):
        return _KEYS
    if any(_is_secret_word(word) or _is_secret_word(word.removesuffix("s")) for word in words):
        return _KEY
    return inside if inside == _KEYS else min(inside, _PERHAPS)


def _is_secret_word(word: str) -> bool:
    return word in _SECRET_WORDS or _JOINED_NAME_RE.fullmatch(word) is not None


def secret_forms(value: str) -> set[str]:
    """The ways a program is likely to print a value: raw, escaped up to three times, base64 and hex."""

    value = value.strip()  # a value stored from a file often ends in a line break that no text repeats
    if not value:
        return set()
    forms = _encoded(value)
    for text in list(forms):
        forms.update({quote(text, safe=""), quote(text), text.replace("/", "\\/")})
    once = _escaped(value)
    twice = {form for text in once for form in _escaped(text)}
    forms.update({value}, once, twice, (json.dumps(text)[1:-1] for text in twice))
    return {form for form in forms if len(form) >= min(len(value), _MIN_FORM_CHARS)}


def plain_view(text: str) -> tuple[str, list[tuple[int, int]]]:
    """``text`` with its escapes undone, and which part of ``text`` each character of the result stands for.

    A program may escape any character it likes, so the variants of a secret
    cannot all be listed; undoing the escapes leaves one. Backslashes are left
    out: before an escape, one that belongs to the secret looks like one more
    level of nesting. For the same reason a line break becomes the letter that
    escapes write it with, and a space the plus of a URL query.
    """

    view, spans = _undone_once(text)
    for _ in range(_ESCAPE_LAYERS - 1):  # %5Cu0027, &amp;#39;: undoing one escape can complete another
        if _ANY_ESCAPE_RE.search(view) is None:
            break
        view, inner = _undone_once(view)
        spans = [(spans[first][0], spans[last - 1][1]) for first, last in inner]
    if "\\" in view:
        spans = [span for char, span in zip(view, spans, strict=True) if char != "\\"]
        view = view.replace("\\", "")
    return view.translate(_SAME_CHARS), spans


def _undone_once(text: str) -> tuple[str, list[tuple[int, int]]]:
    view: list[str] = []
    spans: list[tuple[int, int]] = []
    cursor = 0
    for match in _ANY_ESCAPE_RE.finditer(text):
        shown = _undone(match)
        if shown is None:
            continue  # only looks like an escape
        view += [text[cursor:match.start()], shown]
        spans.extend((position, position + 1) for position in range(cursor, match.start()))
        spans.extend([match.span()] * len(shown))
        cursor = match.end()
    view.append(text[cursor:])
    spans.extend((position, position + 1) for position in range(cursor, len(text)))
    return "".join(view), spans


def _undone(match: re.Match[str]) -> str | None:
    high, low, several, *codes, octal, decimal, name = match.groups()
    if high:
        return chr(0x10000 + ((int(high, 16) - 0xD800) << 10) + int(low, 16) - 0xDC00)
    if several:
        return bytes.fromhex(re.sub(r"\\+x|%", "", several)).decode("utf-8", errors="replace")
    if name:
        return html5.get(name)
    if octal:
        return chr(int(octal, 8))
    if decimal:
        codes = [f"{int(decimal):x}"]
    code = next((int(item, 16) for item in codes if item), None)
    if code is None:
        return ""
    return chr(code) if code < 0x110000 else None


def plain_secrets(secrets: Iterable[str]) -> list[str]:
    """What to look for in a ``plain_view``, longest first."""

    views: set[str] = set()
    for value in {value.strip() for value in secrets} - {""}:
        for text in (value, *_layouts(value)):
            views.add(plain_view(text)[0])
            views.update(_encoded(text))
    return sorted((view for view in views if len(view) >= _MIN_FORM_CHARS), key=len, reverse=True)


def mask(text: str, secrets: Iterable[str]) -> str:
    """Replace every form of every secret, longest first so that no part of one is left behind."""

    return _replace(text, *_wanted(secrets))


def mask_json(value: Any, secrets: Iterable[str]) -> Any:
    """Mask decoded JSON: names, texts, numbers, and any part that is itself a secret stored as JSON."""

    values = list(secrets)
    parsed = [item for item, piece in map(_json_of, values) if not piece and item is not None and not isinstance(item, bool)]
    # An answer has many small texts, so look first at all of them together for the few forms that occur.
    whole = "\0".join(_strings(value))
    return _mask_node(value, *_present(whole, *_wanted(values)), parsed)


def _present(text: str, forms: Sequence[str], plain: Sequence[str]) -> tuple[list[str], list[str]]:
    view = plain_view(text)[0]
    return [form for form in forms if form in text], [form for form in plain if form in view]


def masked_answer(text: str, secrets: Sequence[str]) -> tuple[Any, Any]:
    """Decode a program's answer; returns it as it is and masked.

    A secret that shows in ``text`` more often than in single values of the
    answer reaches over several of them and cannot be cut out. The whole answer
    is masked then.
    """

    decoded = json.loads(text)
    view = plain_view(text)[0]
    found = [
        value for value in secrets
        if any(form in text for form in secret_forms(value)) or any(form in view for form in plain_secrets([value]))
    ]
    given, plainly = text.count(MASK), json.dumps(decoded).count(MASK)
    for value in found:
        if mask(text, [value]).count(MASK) - given > json.dumps(mask_json(decoded, [value])).count(MASK) - plainly:
            return decoded, MASK
    return decoded, mask_json(decoded, secrets)


def _wanted(secrets: Iterable[str]) -> tuple[list[str], list[str]]:
    values = list(secrets)
    return sorted({form for value in values for form in secret_forms(value)}, key=len, reverse=True), plain_secrets(values)


def _replace(text: str, forms: Sequence[str], plain: Sequence[str]) -> str:
    for form in forms:
        text = text.replace(form, MASK)
    if _ANY_ESCAPE_RE.search(text) is None and not any(secret in text.translate(_SAME_CHARS) for secret in plain):
        return text
    view, spans = plain_view(text)
    for secret in plain:
        found = view.find(secret)
        if found < 0:
            continue
        parts, cursor = [], 0
        while found >= 0:
            end = found + len(secret)
            parts += [text[cursor:spans[found][0]], MASK]
            cursor, found = spans[end - 1][1], view.find(secret, end)
        text = "".join([*parts, text[cursor:]])
        view, spans = plain_view(text)
    return text


def _mask_node(node: Any, forms: Sequence[str], plain: Sequence[str], parsed: Sequence[Any]) -> Any:
    if any(type(node) is type(item) and node == item for item in parsed):
        return MASK
    if isinstance(node, str):
        return _replace(node, forms, plain)
    if isinstance(node, Mapping):
        return {_replace(str(name), forms, plain): _mask_node(item, forms, plain, parsed) for name, item in node.items()}
    if isinstance(node, list):
        return [_mask_node(item, forms, plain, parsed) for item in node]
    if isinstance(node, (int, float)) and not isinstance(node, bool):
        text = json.dumps(node)
        return node if _replace(text, forms, plain) == text else MASK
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
    if any(_CREDENTIAL_RE.search(text) for text in (whole, view, _LINE_ESCAPE_RE.sub(" ", whole))):
        raise _refusal("a credential")
    for name, values in vault_values(world).items():
        if any(form in whole for value in values for form in secret_forms(value)) or any(
            form in view for form in plain_secrets(values)
        ):
            raise _refusal(f"the value of the secret {name!r}")


def _refusal(what: str) -> WorldError:
    return WorldError(
        ERR_SECRET_IN_PAYLOAD, f"the payload contains {what}",
        "Remove the value. Store it with set_secret and refer to it by name (procedure manifest: secrets[]).",
    )


def vault_values(world: WorldStore) -> dict[str, list[str]]:
    """The vault values, with their secret parts, that cannot be mistaken for ordinary words. Read for one use only."""

    from ..secrets import SecretsStore

    vault = SecretsStore(world.memory.storage_root, world.memory.project.project_id)
    try:
        values = vault.values()
    except Exception:
        # A locked vault cannot be compared with. The check of shapes has run, and refusing
        # every write until the key is back would stop all learning.
        return {}
    return {
        name: [*([value] if len(value.strip()) >= _least_length(value.strip()) else []), *secret_parts(value, declared=False)]
        for name, value in values.items()
    }


def _least_length(value: str) -> int:
    if _WORDS_RE.fullmatch(value):
        # Words and camelCase names come in runs of three letters and more; kTqvRzmWpLsX does not.
        runs = _NAME_WORDS_RE.findall(value)
        return _MIN_VAULT_CHARS if len(runs) > 3 and sum(map(len, runs)) < 3 * len(runs) else _WORD_CHARS
    if _NUMBER_RE.fullmatch(value) and sum(char.isdigit() for char in value) < _MIN_DIGITS:
        return len(value) + 1
    return _MIN_VAULT_CHARS


__all__ = ["MASK", "ensure_no_secrets", "mask", "mask_json", "masked_answer", "plain_secrets", "plain_view", "secret_forms", "secret_parts", "vault_values"]
