"""Keep secrets out of the world model: refuse payloads that carry one, mask one in a program's output."""

from __future__ import annotations

import base64
import configparser
import html
import json
import re
import textwrap
import tomllib
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from datetime import date
from datetime import time as clock
from html.entities import html5
from itertools import islice
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, quote_plus, unquote

import yaml

from .schema import ERR_SECRET_IN_PAYLOAD, WorldError, one_line

if TYPE_CHECKING:
    from .store import WorldStore

MASK = "***"
_MIN_FORM_CHARS = 4
_ESCAPE_RE = re.compile("%[0-9A-F]{2}")
_ESCAPE_LAYERS = 6
_SAME_CHARS = str.maketrans("\a\b\f\n\r\t\v ", "abfnrtv+")
_LINE_ESCAPE_RE = re.compile(r"\\[nrt]")
# Which parts of a composed secret are secrets of their own: the value decides. A name can only add secrecy,
# never take it away, so no name can open a field that holds a key.
_PASSWORD_NAME_RE = re.compile(r"password|passwd|passphrase|pwd|(?-i:(?<![a-z])pw|Pw|pW|PW)$|пароль|pass(?:es)?$", re.IGNORECASE)
_SECRET_NAME_RE = re.compile(
    r"secret|(?<!max)(?<!max_)(?<!min_)tokens?$|(?:api|access|private|auth)[-_ ]?keys?$", re.IGNORECASE
)
# password_changed, secret_docs: such a name says more, so a date or an address in it is what it seems.
_BARE_NAME_RE = re.compile(r"(?:password|passwd|passphrase|pwd|(?-i:(?<![a-z])pw|Pw|pW|PW)|пароль|pass|secret|token|key)(?:s|es)?$", re.IGNORECASE)
# password_policy: {length: 8} is about passwords and holds none. The word comes after "password" and starts
# there: config_passwords and platform_passwords do hold them.
_ABOUT_PASSWORDS_RE = re.compile(
    r"(?i:password|passwd|passphrase|pwd|пароль|pass|pw)s?(?:.*(?:[-_. ]|(?<=[a-z0-9])(?=[A-Z])))?"
    r"(?i:polic|rule|setting|option|config|require|valid|reset|hash|encod|strength|length|expir|histor|hint|manager|field|form)"
)
_LONGEST_NAME = 200
_DATE_RE = re.compile(r"\d{2}\.\d{2}\.\d{4}|\d{4}/\d{2}/\d{2}|\d{4}-\d{2}-\d{2}(?:[T ][\d:.]+ ?(?:Z|[+-]\d{2}:?\d{2})?)?")
_HOST = r"(?:[a-z0-9-]+\.)+[a-z]{2,24}"
_URL_RE = re.compile(r"[a-z][a-z0-9+.:-]*://(.*)", re.DOTALL)  # also jdbc:postgresql://
_ADDRESS_RE = re.compile(
    rf"[^@\s:/]+@(?:(?i:{_HOST})|localhost)|{_HOST}(?::\d+)?|\[?[0-9a-f]{{0,4}}(?::[0-9a-f]{{0,4}}){{2,7}}(?:\]:\d+)?"
)
# An address to a person who reads it: 10.0.0.5:8200, localhost:5432, Vault.Example.com. Such a value must look ordinary too.
_ANY_ADDRESS_RE = re.compile(
    r"\d{1,3}(?:\.\d{1,3}){3}(?::\d{1,5})?|localhost(?::\d{1,5})?|(?:[A-Za-z0-9-]+\.){2,}[A-Za-z]{2,24}(?::\d{1,5})?"
)
# Formats in which people get a password or a key, although every piece of it could be a word or a number:
# Google and Apple app passwords, Safari's suggestions, bytes in hex.
_KEY_SHAPE_RE = re.compile(
    r"[a-z]{4}([- ]?)[a-z]{4}\1[a-z]{4}\1[a-z]{4}|(?=.*\d)(?=.*[A-Z])[A-Za-z0-9]{6}(?:-[A-Za-z0-9]{6}){2}"
    r"|[0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){7,}"
)
_LOGIN_RE = re.compile(r"://([^\s/?#@:]*)(?::([^\s/?#]*))?@")
# Drivers also take a password with a raw "/", "?" or "#". What starts like ":443/" and
# goes on as a path to "/@" is a port.
_LOOSE_LOGIN_RE = re.compile(r"://([^\s/?#@:]*):(?!\d{2,5}/(?:[^\s\"']*/)?@)([^\s\"']{1,500})@")
# name= or name: with a space; after a quoted name, as in JSON, the space may be missing. Also name => "value".
_NAME = r"""([\w.-]+)(?:["'][ \t]*(?:=>?|:)|[ \t]*(?:=(?:>(?=[ \t]*["']))?|:[ \t]))"""
_PAIR_RE = re.compile(rf"(?<![\w.-]){_NAME}[ \t]*")
# How a value may be enclosed. A format escapes its own sign with a backslash, by doubling it, or not at all.
_ENCLOSED = tuple(re.compile(pattern, re.DOTALL) for pattern in (
    r'"([^"]{0,8192})"', r"'([^']{0,8192})'", r"\{([^{}\n]{0,8192})\}",
    r'"([^"\\]{0,8192}(?:\\.[^"\\]{0,8192}){1,2048})"', r"'([^'\\]{0,8192}(?:\\.[^'\\]{0,8192}){1,2048})'",
    r'"([^"]{0,8192}(?:""[^"]{0,8192}){1,2048})"', r"'([^']{0,8192}(?:''[^']{0,8192}){1,2048})'",
    r"\{([^}\n]{0,512}(?:\}\}[^}\n]{0,512}){0,64})\}", r'"""\n?(.{0,4096}?)"""', r"'''\n?(.{0,4096}?)'''",
))
_XML_PAIR_RE = re.compile(r"""\b(?:key|name)=["']([^"'<>]{1,200})["'][^<>]{0,200}?\bvalue=["']([^"'<>]{1,4096})["']""", re.IGNORECASE)
_BARE_RE = re.compile(r"""[^\s;&,"']*""")
_AFTER_QUOTES = ("", *" \t\n;&,})]>/")
_MORE_PAIRS_RE = re.compile(rf"""[\s;&,"'{{\[(]{_NAME}""")
_MOST_PAIRS = 4  # a password that looks like more pairs than that is a line of pairs
# Where an unquoted value may end: with the line, at a semicolon, at an ampersand, at a space.
_READINGS = tuple(re.compile(pattern) for pattern in (r"[^\n]{1,4096}", r"[^;\n]{1,4096}", r"[^&\s]{1,4096}", r"\S{1,4096}"))
_BLOCK_HEAD = r"(?<![\w.-])([\w.-]+):[ \t]*[|>][-+\d]*[ \t]*(?:#[^\n]*)?\n"
# To the first line indented less than the first one.
_BLOCK_RE = re.compile(_BLOCK_HEAD + r"((?:[ \t]*\n)*([ \t]+)[^\n]*(?:\n(?:\3[^\n]*|[ \t]*(?=\n)))*)")
# What JSON with comments has and JSON has not. Texts are matched to be left alone.
_JSON_COMMENT_RE = re.compile(r'("(?:[^"\\]|\\.)*(?:"|\Z))|//[^\n]*|/\*.{0,8192}?\*/', re.DOTALL)
_JSON_COMMA_RE = re.compile(r'("(?:[^"\\]|\\.)*(?:"|\Z))|,(?=\s*[}\]])', re.DOTALL)
_YAML_RE = re.compile(r"^[ \t]*- |:(?:[ \t]|$)", re.MULTILINE)
_COMMENT_RE = re.compile(r"[ \t]#.*")
_INI_COMMENT_RE = re.compile(r"(?<!\s)\s+[;#].*", re.DOTALL)
_JSON = json.JSONDecoder(strict=False)
_LABELS = ("name", "key", "parameterkey")
_LABELLED = ("value", "parametervalue")
_NO_ESCAPE_RE = re.compile(r"(?<!\\)\\(?=[A-Za-z])(?![nrt]|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}|x[0-9a-fA-F]{2})")  # SQL01\SQLEXPRESS
_CONTINUED_RE = re.compile(r"\\\r?\n[ \t]*")
_BASE64_RE = re.compile(r"(?:[A-Za-z0-9+/]{4}){2,}(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?|[A-Za-z0-9+/]{4,}={1,2}")
_MOST_CONTAINERS = 100_000
_DOTTED_RE = re.compile(r"(?:[\w-]{1,64}\.){100}")  # a.b.c = 1 is a table for every dot
# Settings and types under a name of a password, as in password: {type: string, required: true}.
_SWITCHES = frozenset({"true", "false", "null", "none", "yes", "no", "on", "off", "string", "number", "integer", "boolean", "password"})
# A file, a folder three levels deep, or the name of a variable that holds the password: DB_PASSWORD.
_PATH_RE = re.compile(
    r"(?:~|\.{1,2})?/?[\w.-]+(?:/[\w.-]+)*/[\w-]+\.[a-z]{1,5}|(?:~|\.{1,2})?(?:/[\w.-]+){3,}|[A-Za-z]:(?:\\[\w. -]+){2,}|[A-Z]+(?:_[A-Z]+)+"
)
# Under a name that promises one, any path will do: password_file: /etc/shadow, secrets_dir: /run/secrets.
_PATH_NAME_RE = re.compile(r"(?:file|path|dir|directory|folder|location|mount)s?$", re.IGNORECASE)
_ANY_PATH_RE = re.compile(r"(?:~|\.{1,2})?(?:/[\w.-]+)+/?|[A-Za-z]:\\[\w.\\ -]+")
_MOST_PREPARED_CHARS = 2048
_CLOSING = " \t\n\"',;:)]}>/"
_DEEPEST_FIELD = 8  # texts inside texts: JSON in an .env file, a connection string in it, a URL in that
# Between the pieces of a text in any format, and inside such a piece.
_PIECES_RE = re.compile(r"""[\s"'`=;,&(){}\[\]<>\\\u00ab\u00bb\u2018-\u201f\u2026\u2010-\u2015]+""")
# First only where a login or an address is divided, so that a password with other signs in it stays whole.
_SMALL_PIECES_RES = (re.compile(r"[@:/?#|]+"), re.compile(r"[^\w+=.~-]+"))
_RUNS_RE = re.compile(r"[^\W_]+")
# Letters, digits and two such signs inside: Sum!mer$24 is a password, %Y-%m-%dT%H and v2/**/*.ts are not.
_SIGNED_RE = re.compile(r"(?=.*\d)(?=.*[^\W\d_])(?:.*(?:[!$^#]|%(?![A-Za-z(])|\*(?![*/.]))){2}.*", re.DOTALL)
_MIN_PIECE_CHARS = 8
# Words of prose and source code: Argon2id, 1Password, MinimumWorkingSetSize, AUTOINCREMENT.
_LONG_NAME_RE = re.compile(r"\d?[^\W\d_]{4,24}\d{0,4}[a-z]{0,2}")
_BETWEEN_WORDS_RE = re.compile(r"[\s,;]+")
_AROUND_PIECES = "*+%~^$!?.,:#@|/-_"
_AROUND_WORDS = "@#<>()\"'!?*.:^~=%"  # also ^18.2.0 and >=3.11
_REFERENCE_RE = re.compile(r"@?[\w.-]+(?:/[\w.-]+)+@v?[\w.-]+")  # actions/checkout@v4
_PLUS_WORDS_RE = re.compile(r"(?:[A-Za-z]{2,}|\d{1,4})(?:\+(?:[A-Za-z]{2,}|\d{1,4}))+")  # ODBC+Driver+18, as URLs write spaces
_SEPARATORS_RE = re.compile("[-_./:'\u2019&()\\\\]+")
# A piece of an ordinary name: deploy42, 2xlarge, AWS, TLSv1, PostgreSQL, utf8mb4.
_PIECE_RE = re.compile(
    r"\d{1,12}|\d{1,8}[a-z]{0,8}|[A-Z]{1,8}v?\d{0,4}|(?![A-Z]{13})[^\W\d_]{2,20}\d{0,6}|[a-z]\d{0,4}|(?=[a-z0-9]{1,8}$)[a-z]+\d[a-z]+\d?"
)
_WORD_RUNS_RE = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])")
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
    return [_valid(text[1:-1].strip() if piece else text) for text in texts]


def _valid(text: str) -> str:
    """Without halves of character pairs: JSON can hold them, but no output can."""

    return text.encode("utf-8", errors="replace").decode("utf-8")


def secret_parts(value: str, *, declared: bool) -> list[str]:
    """The parts of a composed secret that are secrets of their own.

    Composed are JSON at any depth, connection URLs and ``name=value`` or
    ``name: value`` lines. A random-looking piece is found in any other format
    too; only a password that could be a word needs its name to be recognized.
    A part is a secret when it does not look ordinary,
    and under the name of a password, secret or token also when it does. Such
    a value of a secret that nobody declared must still not be a mere word,
    just like a whole value.
    """

    value = value.removeprefix("\ufeff")  # Windows editors begin a file with it
    parts: list[str] = list(_random_pieces(value))
    item = _json_of(value)[0]
    waiting: list[_Field]
    if isinstance(item, (dict, list, str)):
        waiting = [(item, "", False, 0, True)]
    else:
        waiting = [*((inner, "", False, 1, True) for inner in _containers(value)), *_fields(value, 1)]
    seen: set[tuple[str, str, bool, bool]] = set()
    containers: dict[tuple[int, str, bool], Any] = {}
    while waiting:
        item, name, in_password, depth, exact = waiting.pop()
        if isinstance(item, (dict, list)):
            # YAML can name a part and use it many times, even inside itself. Kept, so that no id is given twice.
            place = (id(item), name, in_password)
            if place in containers or len(containers) >= _MOST_CONTAINERS:
                continue
            containers[place] = item
        if isinstance(item, dict):
            # {name: DB_PASSWORD, value: x}, as containers get their environment
            labels = [part for key, part in item.items() if str(key).lower() in _LABELS and isinstance(part, str)]
            labelled = [part for key, part in item.items() if str(key).lower() in _LABELLED]
            waiting.extend(_field(label, part, depth, exact=exact) for label in labels for part in labelled)
            waiting.extend(
                # passwords: {db: x} names passwords, password_policy: {length: 8} does not.
                (part, str(key), in_password or _names_passwords(str(key), part), depth, exact)
                for key, part in item.items()
            )
        elif isinstance(item, list):
            waiting.extend((part, name, in_password, depth, exact) for part in item)
        elif isinstance(item, (str, int, float, date, clock)) and not isinstance(item, bool):
            try:
                text = _valid(item if isinstance(item, str) else str(item)).strip()
            except ValueError:
                continue  # a number of thousands of digits; what it is written as has been read as a text
            text = text.replace("\b", "\\b").replace("\f", "\\f")  # TOML reads ACME\billing so
            if (text, name, in_password, exact) in seen:
                continue
            seen.add((text, name, in_password, exact))
            parts += _judged(text, name, in_password, declared=declared)
            if exact and depth < _DEEPEST_FIELD and (decoded := _decoded(text)):
                parts += _random_pieces(decoded)
                waiting.append((decoded, name, in_password, depth + 1, True))  # a Kubernetes Secret
            if isinstance(item, str) and depth < _DEEPEST_FIELD:
                waiting += [(inner, name, in_password, depth + 1, True) for inner in (_containers(text) if exact else [])]
                waiting += _fields(text, depth + 1)
    return list(dict.fromkeys(parts))


def _is_about_passwords(name: str) -> bool:
    return len(name) <= _LONGEST_NAME and _ABOUT_PASSWORDS_RE.search(name) is not None


def _names_passwords(name: str, part: Any) -> bool:
    if isinstance(part, (dict, list)) and _is_about_passwords(name):
        return False
    return _PASSWORD_NAME_RE.search(name) is not None


def _judged(text: str, name: str, in_password: bool, *, declared: bool) -> list[str]:
    """``text`` if it is a secret under this name, and nothing otherwise."""

    if text.lower() in _SWITCHES:
        return []
    if in_password or _SECRET_NAME_RE.search(name):
        path = _PATH_RE if _PATH_NAME_RE.search(name) is None else _ANY_PATH_RE
        kinds = (_DATE_RE, _URL_RE, _ADDRESS_RE, _ANY_ADDRESS_RE, _PATH_RE, path)
        plain = _is_ordinary(text) and any(kind.fullmatch(text) for kind in kinds)
        secret = not plain or _BARE_NAME_RE.search(name) is not None
        # A longer reading may end in the sign that closes the value: that makes no secret of a mere word.
        least = _MIN_FORM_CHARS if declared else _least_length(text.rstrip(_CLOSING))
    else:
        secret = not _is_ordinary(text)
        least = _MIN_VAULT_CHARS
    return [text] if secret and len(text) >= least else []


# A value, its name, whether that or a name above it says "password", how many texts it was taken out of,
# and whether it is known where it ends. Only such a value is worth a parser.
_Field = tuple[Any, str, bool, int, bool]


def _fields(text: str, depth: int) -> list[_Field]:
    """The named values of a text such as ``host=db password=x``, an .env file or the query of a URL."""

    text = text.replace("\r\n", "\n")
    fields = _logins(text, depth)
    fields += [_field(block.group(1), textwrap.dedent(block.group(2)), depth) for block in _BLOCK_RE.finditer(text)]
    fields += [_field(pair.group(1), _from_html(pair.group(2)), depth, exact=True) for pair in _XML_PAIR_RE.finditer(text)]
    match = _PAIR_RE.search(text)
    while match is not None:
        name, start = match.group(1), match.end()
        enclosed = [found for found in (pattern.match(text, start) for pattern in _ENCLOSED) if found is not None]
        for found in enclosed:
            inside, closing = found.group(1), text[found.end() - 1]
            forms = {inside, _unescaped(inside), inside.replace(closing * 2, closing), inside.replace("%%", "%"), _from_html(inside)}
            fields += [_field(name, form, depth, exact=True) for form in forms]
        if text[start:start + 1] in ("{", "["):
            try:  # JSON says itself where it ends
                fields.append(_field(name, _JSON.raw_decode(text, start)[0], depth, exact=True))
            except (ValueError, RecursionError):
                pass
        # Not behind an enclosed value but inside it: it may hold pairs, or end later than it seems to.
        end = _end_of_word(text, start)
        match = _PAIR_RE.search(text, start if "=" in text[start:end] and end - start < 256 else end)  # --env=NAME=value
        if any(text[found.end():found.end() + 1] in _AFTER_QUOTES for found in enclosed):
            continue  # the quotes say where it ends
        # Nothing says where the value ends, so every reading of it counts: a password may hold any separator.
        readings = {text[start:_end_of_word(text, start)]}
        for pattern in _READINGS:
            longer = pattern.match(text, start)
            if longer is None:
                continue
            line = longer.group().strip()
            following = [more.start() for more in islice(_MORE_PAIRS_RE.finditer(line), _MOST_PAIRS + 1)]
            readings.add(_COMMENT_RE.sub("", line[:following[0]] if following else line).strip())
            if len(following) <= _MOST_PAIRS and (_PASSWORD_NAME_RE.search(name) or _SECRET_NAME_RE.search(name)):
                # What looks like more pairs or a comment may belong to the password too. Not to be split again.
                fields += [_field(name, form, _DEEPEST_FIELD) for form in {line, line.rstrip("\"'")}]
        for reading in readings:
            plain = _unquoted(reading)
            single = plain.replace("%%", "%")  # INI doubles it
            fields += [_field(name, form, depth) for form in {plain, plain.rstrip("\"')]}>/"), single}]
    return fields


def _end_of_word(text: str, start: int) -> int:
    match = _BARE_RE.match(text, start)
    return start if match is None else match.end()


def _from_html(text: str) -> str:
    try:
        return html.unescape(text)
    except ValueError:
        return text  # a character number of thousands of digits


def _unescaped(text: str) -> str:
    """The text that a quoted text with escapes stands for."""

    if "\\" not in text:
        return text
    try:
        read = str(json.loads(f'"{text}"', strict=False))
    except ValueError:
        read = "\b"
    if "\b" not in read and "\f" not in read:
        return read
    # Not escapes at all, as in ACME\billing.
    return re.sub(r"\\([^A-Za-z])", r"\1", _LINE_ESCAPE_RE.sub("\n", text), flags=re.DOTALL)


def _random_pieces(text: str) -> Iterator[str]:
    """The random-looking pieces of a text, whatever its format: keys, tokens, the lines of a private key."""

    text = _NO_ESCAPE_RE.sub(" ", text)
    for _ in range(_ESCAPE_LAYERS):
        shown = _undone_once(_LINE_ESCAPE_RE.sub("\n", text))[0]
        if shown == text:
            break
        text = shown
    for piece in dict.fromkeys(_PIECES_RE.split(text)):
        if _is_random_piece(piece):
            # With the signs around it, which a password may begin or end with, and without them.
            small = [part for pattern in _SMALL_PIECES_RES for part in pattern.split(piece)]
            for part in (piece, piece.removeprefix("-p"), *small, *_RUNS_RE.findall(piece)):
                yield from filter(_is_random_piece, dict.fromkeys((part, part.strip(_AROUND_PIECES))))


def _is_random_piece(piece: str) -> bool:
    piece = piece.strip(_AROUND_PIECES)
    if len(piece) < _MIN_PIECE_CHARS or _is_ordinary(piece) or not any(map(str.isalpha, piece)):
        return False
    # Words joined by other signs, as in source code, are no key; a crowd of single characters is.
    runs = _RUNS_RE.findall(piece)
    return _SIGNED_RE.fullmatch(piece) is not None or sum(map(len, runs)) < 3 * len(runs) or not all(
        _is_name(run) or (_LONG_NAME_RE.fullmatch(run) and not _looks_random(run, 3)) for run in runs
    )


def _field(name: str, item: Any, depth: int, *, exact: bool = False) -> _Field:
    return item, name, _names_passwords(name, item), depth, exact


def _logins(text: str, depth: int) -> list[_Field]:
    """User names and passwords of the URLs in a text, as they are written and decoded."""

    fields: list[_Field] = []
    for match in _LOGIN_RE.finditer(text):
        user, password = match.group(1), match.group(2) or ""
        fields += [(form, "", False, depth, False) for form in {user, unquote(user)}]
        fields += [_field("password", form, depth) for form in {password, unquote(password)}]
    for match in _LOOSE_LOGIN_RE.finditer(text):
        password = match.group(2)
        if any(char in password for char in "/?#"):
            # Drivers disagree whether the first or the last "@" ends it.
            fields += [_field("password", form, depth) for form in {password, password.partition("@")[0]}]
    return fields


class _IniReader(configparser.RawConfigParser):
    def optionxform(self, optionstr: str) -> str:
        return optionstr  # names keep their case


def _ini_secrets(text: str) -> dict[str, dict[str, list[str]]]:
    """What INI and .properties say under the names of passwords and secrets.

    Nothing else: any line with a colon would do for a setting, a date or an address too.
    """

    whole = _CONTINUED_RE.sub("", text)  # .properties go on after a backslash
    for form in dict.fromkeys((whole, f"[.]\n{whole}")):  # .properties and .env have no sections
        reader = _IniReader(strict=False, default_section="\0")
        try:
            reader.read_string(form)
        except configparser.MissingSectionHeaderError:
            continue
        except configparser.ParsingError:
            pass  # raised after the last line; what could be read is there
        return {
            section: {
                key: _ini_readings(value) for key, value in reader.items(section)
                if any(_PASSWORD_NAME_RE.search(name) or _SECRET_NAME_RE.search(name) for name in (section, key))
                and (" --" not in key or _PASSWORD_NAME_RE.search(section))  # a command, not a name
                and not (value[:1] in ("{", "[") and _is_about_passwords(key))
            }
            for section in reader.sections()
        }
    return {}


def _ini_readings(value: str) -> list[str]:
    """A value with and without what may be a comment, and with the "%" that INI doubles."""

    forms = {value, _INI_COMMENT_RE.sub("", value)}
    return sorted({_unquoted(form) for text in forms for form in (text, text.replace("%%", "%"))})


def _unquoted(text: str) -> str:
    return text[1:-1] if len(text) > 1 and text[0] == text[-1] and text[0] in "\"'" else text


def _decoded(text: str) -> str:
    """What a text in base64 says, if that is a text too."""

    text = "".join(text.split())  # the base64 command breaks its lines, YAML folds them
    if _BASE64_RE.fullmatch(text) is None:
        return ""
    try:
        decoded = base64.b64decode(text, validate=True).decode("utf-8").strip()
    except ValueError:
        return ""
    return decoded if all(char.isprintable() or char in "\r\n\t" for char in decoded) else ""


def _containers(text: str) -> list[Any]:
    """What the parsers of JSON, JSON with comments, TOML and YAML make of a text; empty when none can read it."""

    plain = _JSON_COMMENT_RE.sub(r"\1", text).strip() if text.lstrip()[:1] in ("{", "[", "/") else ""
    if plain[:1] in ("{", "["):
        for form in (text, _JSON_COMMA_RE.sub(r"\1", plain)):
            try:
                return [json.loads(form, strict=False)]
            except (ValueError, RecursionError):
                continue
    found: list[Any] = []
    if "=" in text and _DOTTED_RE.search(text) is None:
        try:
            found.append(tomllib.loads(text))
        except (ValueError, OverflowError, RecursionError):
            pass
    if _YAML_RE.search(text) is not None or text[:1] in ("{", "["):
        try:
            # Every value stays the text it is written as. In Python, not in C, where deep nesting is not caught.
            found += [item for item in yaml.load_all(text, Loader=yaml.BaseLoader) if isinstance(item, (dict, list))]
        except (yaml.YAMLError, ValueError, OverflowError, RecursionError):
            pass
    # A text that YAML reads is no INI, and neither is one long line.
    if not found and ("=" in text or ":" in text) and ("\n" in text or len(text) <= 4096):
        found.append(_ini_secrets(text))
    return found


def _is_ordinary(text: str) -> bool:
    """Whether a value is plainly a name, a number, a date or an address rather than a key."""

    for _ in range(_ESCAPE_LAYERS):
        if "%" not in text or unquote(text) == text:
            break
        text = unquote(text)
    if _KEY_SHAPE_RE.fullmatch(text):
        return False
    if any(pattern.fullmatch(text) for pattern in (_NUMBER_RE, _DATE_RE, _ADDRESS_RE)):
        return True
    if _PLUS_WORDS_RE.fullmatch(text):
        return all(_is_name(word) for word in text.split("+"))
    if _REFERENCE_RE.fullmatch(text):
        return all(_is_ordinary(piece) for piece in re.split("[/@]", text) if piece)
    address = _URL_RE.fullmatch(text)
    if address is not None:
        # A webhook carries its key in the path, a link one in the query: every piece must be ordinary.
        # That leaves out "user:password@host" too, which is neither a name nor an address.
        return all(_is_ordinary(piece) for piece in re.split(r"[/?&=#]+", unquote(address.group(1))) if piece)
    words = [word.strip(_AROUND_WORDS) for word in _BETWEEN_WORDS_RE.split(text)]
    if words != [text]:  # Studio <no-reply@studio.example>, Hello, world!
        return all(_is_ordinary(word) for word in words if word)
    return all(_is_name(piece) for piece in _SEPARATORS_RE.split(text) if piece)


def _is_name(piece: str) -> bool:
    if piece.isalpha() and 20 < len(piece) <= 40:  # RootManageSharedAccessKey
        runs = _WORD_RUNS_RE.findall(piece)
        if 2 <= len(runs) <= len(piece) // 4 and max(map(len, runs)) <= 14:
            return True
    return _PIECE_RE.fullmatch(piece) is not None and not _looks_random(piece, 3.5)


def _looks_random(word: str, shortest_run: float) -> bool:
    """Words and camelCase names come in longer runs of letters than kTqvRzmWpLsX does."""

    runs = _WORD_RUNS_RE.findall(word)
    return len(runs) > 3 and sum(map(len, runs)) < shortest_run * len(runs)


def secret_forms(value: str) -> set[str]:
    """The ways a program is likely to print a value: raw, escaped up to three times, base64 and hex."""

    value = value.strip()  # a value stored from a file often ends in a line break that no text repeats
    if not value:
        return set()
    forms = _encoded(value)
    for text in list(forms):
        forms.update({quote(text, safe=""), quote(text), text.replace("/", "\\/")})
    forms.update({value}, _escaped(value))
    if len(value) <= _MOST_PREPARED_CHARS:
        # A longer one takes seconds to prepare in every form; plain_view finds it below these escapes as well.
        twice = {form for text in _escaped(value) for form in _escaped(text)}
        forms.update(twice, (json.dumps(text)[1:-1] for text in twice))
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

    return masker_for(value, secrets)(value)


def masker_for(value: Any, secrets: Iterable[str]) -> Callable[[Any], Any]:
    """A function that masks any part of ``value``: what to look for is worked out once for all of them."""

    values = list(secrets)
    parsed = [item for item, piece in map(_json_of, values) if not piece and item is not None and not isinstance(item, bool)]
    # An answer has many small texts, so look first at all of them together for the few forms that occur.
    whole = "\0".join(_strings(value))
    forms, plain = _present(whole, *_wanted(values))
    return lambda node: _mask_node(node, forms, plain, parsed)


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
    given, plainly = text.count(MASK), json.dumps(decoded).count(MASK)
    known = {value.strip() for value in secrets}
    for value in secrets:
        bare = _from_html(value).strip(_CLOSING)
        if bare != value.strip() and bare in known:
            continue  # the same secret with the sign that closed it in the vault; it is cut out without that sign
        plain = plain_secrets([value])
        if not any(char in form for form in plain for char in ",:[]{}\""):
            continue  # what separates two values of the answer is not in this secret
        if not any(form in view for form in plain) and not any(form in text for form in secret_forms(value)):
            continue
        if mask(text, [value]).count(MASK) - given > json.dumps(mask_json(decoded, [value])).count(MASK) - plainly:
            return decoded, MASK
    return decoded, mask_json(decoded, secrets)


def _wanted(secrets: Iterable[str]) -> tuple[list[str], list[str]]:
    values = list(secrets)
    return sorted({form for value in values for form in secret_forms(value)}, key=len, reverse=True), plain_secrets(values)


def _replace(text: str, forms: Sequence[str], plain: Sequence[str]) -> str:
    """Cut out everything found in the text as it was given, so that one find can never hide another."""

    cuts = [(at, at + len(form)) for form in forms for at in _finds(text, form)]
    if _ANY_ESCAPE_RE.search(text) is not None or any(secret in text.translate(_SAME_CHARS) for secret in plain):
        view, spans = plain_view(text)
        cuts += [(spans[at][0], spans[at + len(secret) - 1][1]) for secret in plain for at in _finds(view, secret)]
    if not cuts:
        return text
    parts, cursor, covered = [], 0, 0
    for start, end in sorted(cuts):
        if start >= covered:
            parts += [text[cursor:start], MASK]
        covered = cursor = max(covered, end)
    return "".join([*parts, text[cursor:]])


def _finds(text: str, wanted: str) -> Iterator[int]:
    at = text.find(wanted)
    while at >= 0:
        yield at
        at = text.find(wanted, at + len(wanted))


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
        return _MIN_VAULT_CHARS if value.isalpha() and _looks_random(value, 3) else _WORD_CHARS
    if _NUMBER_RE.fullmatch(value) and sum(char.isdigit() for char in value) < _MIN_DIGITS:
        return len(value) + 1
    return _MIN_VAULT_CHARS


__all__ = ["MASK", "ensure_no_secrets", "mask", "mask_json", "masked_answer", "masker_for", "plain_secrets", "plain_view", "secret_forms", "secret_parts", "vault_values"]
