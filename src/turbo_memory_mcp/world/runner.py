"""Run one procedure in its own process: JSON on stdin, JSON on stdout, bounded in time and output.

This is containment of accidents, not a sandbox. The code runs with the user's
rights; what is limited is the environment it sees, how long it lives, how much
output is kept, and that nothing it started outlives it.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any
from urllib.parse import quote, quote_plus

from .schema import EXIT_SERVICE_UNAVAILABLE, MAX_STREAM_BYTES
from .store import sha256_hex

MASK = "***"
_CHUNK = 65_536
_TREE_POLL_SECONDS = 0.2
_KILL_GRACE_SECONDS = 1.0
_KILL_ROUNDS = 20
_MIN_FORM_CHARS = 4
_ESCAPE_RE = re.compile("%[0-9A-F]{2}")
_LOCALE_NAMES = ("LANG", "LANGUAGE")
# Windows cannot start a process without the first two; the others are its HOME.
_WINDOWS_NAMES = ("SYSTEMROOT", "PATHEXT", "USERPROFILE", "HOMEDRIVE", "HOMEPATH")


@dataclass(frozen=True)
class Outcome:
    """What a finished process did. ``failure`` is None only when it exited with 0 in time."""

    exit_code: int | None
    stdout: str
    stderr: str
    stdout_truncated: bool
    failure: str | None
    unavailable: bool
    duration_ms: int


def child_environment(secrets: Mapping[str, str], environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """PATH, HOME, the locale and the declared secrets. Everything else stays with the parent."""

    source = os.environ if environ is None else environ
    names = ["PATH", "HOME", *_LOCALE_NAMES, *(name for name in source if name.startswith("LC_"))]
    if sys.platform == "win32":
        names.extend(_WINDOWS_NAMES)
    return {**{name: source[name] for name in names if name in source}, **secrets}


def _secret_forms(value: str) -> set[str]:
    """The ways a program is likely to print a value: raw, quoted, URL-encoded, base64 and hex."""

    raw = value.encode("utf-8")
    once = json.dumps(value)[1:-1]
    forms = {
        value, once, json.dumps(once)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1], repr(value)[1:-1],
        repr(raw)[2:-1], raw.hex(), raw.hex().upper(),
    }
    for encoded in (quote(value, safe=""), quote(value), quote_plus(value), quote_plus(value, safe="/")):
        forms.update({encoded, _ESCAPE_RE.sub(lambda match: match.group(0).lower(), encoded)})
    for encode in (base64.b64encode, base64.urlsafe_b64encode):
        text = encode(raw).decode("ascii")
        forms.update({text, text.rstrip("=")})
        # Inside a longer text, such as "user:password", the same bytes encode differently at each of
        # three offsets. These are the characters that depend on nothing but the secret.
        for offset in range(3):
            shifted = encode(b"\0" * offset + raw).decode("ascii").rstrip("=")
            whole = (offset + len(raw)) * 8 // 6
            forms.add(shifted[-(-offset * 8 // 6):whole])
    return {form for form in forms if len(form) >= min(len(value), _MIN_FORM_CHARS)}


def mask(text: str, secrets: Iterable[str]) -> str:
    """Replace every form of every secret, longest first so that no part of one is left behind."""

    forms = {form for value in secrets for form in _secret_forms(value)}
    for form in sorted(forms, key=len, reverse=True):
        text = text.replace(form, MASK)
    return text


class _Capture(threading.Thread):
    """Drain a pipe to its end, keeping only the first ``limit`` bytes, so a chatty child never blocks."""

    def __init__(self, stream: IO[bytes], limit: int) -> None:
        super().__init__(name="tqmemory-procedure-output", daemon=True)
        self._stream = stream
        self._limit = limit
        self.kept = bytearray()
        self.truncated = False
        self.start()

    def run(self) -> None:
        try:
            while chunk := os.read(self._stream.fileno(), _CHUNK):
                room = self._limit - len(self.kept)
                self.kept += chunk[:room]
                self.truncated = self.truncated or len(chunk) > room
        except (OSError, ValueError):
            return  # the pipe was closed under us after the kill


def _stream_text(capture: _Capture, secrets: Sequence[str], *, killed: bool) -> str:
    """Masked text of at most MAX_STREAM_BYTES. Masking comes first: a cut must not split a secret."""

    cut = capture.truncated or killed  # a process stopped in the middle of a write leaves half a secret

    text = mask(bytes(capture.kept).decode("utf-8", errors="replace"), secrets)
    if cut:
        text = _without_partial_secret(text.rstrip("\ufffd"), secrets)
    return text.encode("utf-8")[:MAX_STREAM_BYTES].decode("utf-8", errors="ignore")


def _without_partial_secret(text: str, secrets: Sequence[str]) -> str:
    """Drop an ending that is the beginning of a secret: the capture stopped inside it, so mask() missed it."""

    longest = 0
    for form in {form for value in secrets for form in _secret_forms(value)}:
        for size in range(min(len(form) - 1, len(text)), longest, -1):
            if text.endswith(form[:size]):
                longest = size
                break
    return text[: len(text) - longest]


def execute(
    code: bytes, code_sha256: str, payload: Any, *, timeout_s: float, secrets: Mapping[str, str],
    cwd: Path | None = None, environ: Mapping[str, str] | None = None,
) -> Outcome:
    """Run ``code`` with ``payload`` on stdin and wait for it and everything it started to be gone."""

    if sha256_hex(code) != code_sha256:
        raise ValueError("the code does not match its recorded hash")
    values = list(secrets.values())
    folder = Path(tempfile.mkdtemp(prefix="tqm-procedure-"))
    try:
        # Run a private copy of the bytes just checked: the stored file could change after the check.
        script = folder / "procedure.py"
        script.write_bytes(code)
        started = time.monotonic()
        tree = _ProcessTree(
            # -I ignores PYTHON* variables and the user's packages, -S leaves out installed ones.
            [sys.executable, "-I", "-S", "-X", "utf8", str(script)],
            env=child_environment(secrets, environ), cwd=cwd, marker=str(folder),
        )
        with tree:
            stdout = _Capture(tree.stdout, MAX_STREAM_BYTES)
            stderr = _Capture(tree.stderr, MAX_STREAM_BYTES)
            feeder = threading.Thread(target=_feed, args=(tree.stdin, payload), daemon=True)
            feeder.start()
            exit_code = tree.wait(timeout_s)
            tree.kill()  # on success too: a background child must not outlive the run
            for thread in (stdout, stderr, feeder):
                thread.join(_KILL_GRACE_SECONDS)
            duration_ms = int((time.monotonic() - started) * 1000)
            errors = _stream_text(stderr, values, killed=exit_code != 0)
            failure = None
            if exit_code is None:
                failure = f"timed out after {timeout_s:g} s"
            elif exit_code != 0:
                last = errors.strip().splitlines()[-1:] or [""]
                failure = f"exit code {exit_code}: {last[0][:300]}"
            return Outcome(
                exit_code=exit_code, stdout=_stream_text(stdout, values, killed=exit_code != 0), stderr=errors,
                stdout_truncated=stdout.truncated, failure=failure,
                unavailable=exit_code == EXIT_SERVICE_UNAVAILABLE, duration_ms=duration_ms,
            )
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _feed(stream: IO[bytes], payload: Any) -> None:
    rest = memoryview(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    try:
        while rest:  # an unbuffered pipe may take a part only
            rest = rest[stream.write(rest):]
        stream.close()
    except (OSError, ValueError):
        return  # the child exited or was killed without reading its input


class _ProcessTree:
    """A child process and every process it starts, ended together.

    On Windows a job object holds them all. On POSIX the process group holds
    most; a child that leaves it is found by its parent while that lives, and
    afterwards by ``marker``: a private folder name that every descendant
    inherits as the last entry of PATH. macOS hides the environment of its own
    system programs, so one of those that detaches itself twice can escape.
    """

    def __init__(self, argv: Sequence[str], *, env: Mapping[str, str], cwd: Path | None, marker: str) -> None:
        flags = 0
        if sys.platform == "win32":
            flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        self._marker = marker
        marked = {**env, "PATH": os.pathsep.join([env.get("PATH", os.defpath), marker])}
        # Unbuffered: closing a buffered pipe waits for a write that another thread is blocked in.
        self._process = subprocess.Popen(
            list(argv), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
            env=marked, cwd=cwd, start_new_session=sys.platform != "win32", creationflags=flags,
        )
        self._job: int | None = None
        self._seen: dict[int, str] = {}
        self._stop = threading.Event()
        self._ended = False
        if sys.platform == "win32":
            self._job = _windows_job(self._process)
        else:
            threading.Thread(target=self._watch, name="tqmemory-procedure-tree", daemon=True).start()

    def __enter__(self) -> _ProcessTree:
        return self

    def __exit__(self, *_: object) -> None:
        self.kill()
        for stream in (self.stdin, self.stdout, self.stderr):
            try:
                stream.close()
            except (OSError, ValueError):
                continue

    @staticmethod
    def _pipe(stream: IO[bytes] | None) -> IO[bytes]:
        if stream is None:
            raise RuntimeError("the process was started without a pipe")
        return stream

    @property
    def stdin(self) -> IO[bytes]:
        return self._pipe(self._process.stdin)

    @property
    def stdout(self) -> IO[bytes]:
        return self._pipe(self._process.stdout)

    @property
    def stderr(self) -> IO[bytes]:
        return self._pipe(self._process.stderr)

    def wait(self, timeout: float) -> int | None:
        try:
            return self._process.wait(timeout)
        except subprocess.TimeoutExpired:
            return None

    def _watch(self) -> None:
        """Remember descendants while their parents live."""

        while not self._stop.wait(_TREE_POLL_SECONDS):
            self._seen.update(_descendants(self._process.pid, self._seen))

    def kill(self) -> None:
        """End everything that is left. A second call does nothing."""

        if self._ended:
            return
        if sys.platform == "win32":
            _windows_kill(self._process, self._job)
        else:
            self._stop.set()
            if self._signal(self._members(), signal.SIGTERM):
                self._kill_survivors()
        self._process.wait()
        self._ended = True

    def _kill_survivors(self) -> None:
        if sys.platform == "win32":
            return
        deadline = time.monotonic() + _KILL_GRACE_SECONDS
        while time.monotonic() < deadline and self._group_alive():
            time.sleep(0.02)
        # Look again after every round: a process may start another one while it is being ended.
        for _ in range(_KILL_ROUNDS):
            if not self._signal(self._members(), signal.SIGKILL):
                break
            time.sleep(0.02)

    def _members(self) -> list[int]:
        """Living descendants outside the group, told from a reused pid by their start time."""

        table = _process_table()
        self._seen.update(_descendants(self._process.pid, self._seen, table))
        started = {pid: start for pid, _, start in table}
        known = {pid for pid, start in self._seen.items() if started.get(pid) == start}
        return sorted((known | _marked_processes(self._marker)) - {self._process.pid, os.getpid()})

    def _group_alive(self) -> bool:
        if sys.platform == "win32":
            return self._process.poll() is None
        self._process.poll()  # reap the leader, or its zombie keeps the group alive
        try:
            os.killpg(self._process.pid, 0)
        except (ProcessLookupError, PermissionError):
            return False
        return True

    def _signal(self, members: Sequence[int], sig: signal.Signals) -> bool:
        """Signal the group and the members outside it; False when nothing was left to signal."""

        if sys.platform == "win32":
            return False
        reached = False
        if self._group_alive():
            try:
                os.killpg(self._process.pid, sig)
                reached = True
            except (ProcessLookupError, PermissionError):
                pass
        for pid in members:
            try:
                os.kill(pid, sig)
                reached = True
            except (ProcessLookupError, PermissionError):
                continue
        return reached


def _process_table() -> list[tuple[int, int, str]]:
    """(pid, parent pid, start time) of every running process, zombies left out."""

    if sys.platform == "linux":
        return _linux_process_table()
    rows = []
    for line in _ps("pid=,ppid=,stat=,lstart="):
        fields = line.split(None, 3)
        if len(fields) == 4 and fields[0].isdigit() and fields[1].isdigit() and not fields[2].startswith("Z"):
            rows.append((int(fields[0]), int(fields[1]), fields[3].strip()))
    return rows


def _linux_process_table() -> list[tuple[int, int, str]]:
    rows = []
    for path in Path("/proc").glob("[0-9]*/stat"):
        try:
            # The program name may hold spaces and brackets, so read what follows its last bracket.
            fields = path.read_text(encoding="utf-8", errors="replace").rpartition(")")[2].split()
        except OSError:
            continue
        if len(fields) > 19 and fields[0] != "Z":
            rows.append((int(path.parent.name), int(fields[1]), fields[19]))
    return rows


def _marked_processes(marker: str) -> set[int]:
    """Processes whose environment carries ``marker``."""

    found = set()
    if sys.platform == "linux":
        for path in Path("/proc").glob("[0-9]*/environ"):
            try:
                if marker.encode() in path.read_bytes():
                    found.add(int(path.parent.name))
            except OSError:
                continue
        return found
    for line in _ps("pid=,stat=,command=", "-Eww"):
        fields = line.split(None, 2)
        if len(fields) == 3 and marker in fields[2] and not fields[1].startswith("Z"):
            found.add(int(fields[0]))
    return found


def _ps(columns: str, *options: str) -> list[str]:
    try:
        return subprocess.run(
            ["ps", "-A", *options, "-o", columns], capture_output=True, timeout=5, check=False,
        ).stdout.decode("utf-8", errors="replace").splitlines()
    except (OSError, subprocess.TimeoutExpired):
        return []


def _descendants(
    root: int, known: Mapping[int, str], table: Sequence[tuple[int, int, str]] | None = None
) -> dict[int, str]:
    rows = _process_table() if table is None else table
    started = {pid: start for pid, _, start in rows}
    family = {root, *(pid for pid, start in known.items() if started.get(pid) == start)}
    grown = True
    while grown:
        children = {pid for pid, parent, _ in rows if parent in family} - family
        family |= children
        grown = bool(children)
    return {pid: started[pid] for pid in family - {root} if pid in started}


def _windows_job(process: subprocess.Popen[bytes]) -> int | None:
    """Put the process into a job object that ends every member when it is closed."""

    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    class _BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD),
        ]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimits), ("IoInfo", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    kernel.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        return None
    limits = _ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    configured = kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    member = kernel.OpenProcess(0x0101, False, process.pid)  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
    # In a virtual environment python.exe is a launcher that starts the real interpreter. Should it win
    # the race with this call, that interpreter stays outside the job and only taskkill /T reaches it.
    assigned = bool(member and configured and kernel.AssignProcessToJobObject(job, member))
    if member:
        kernel.CloseHandle(wintypes.HANDLE(member))
    if not assigned:
        kernel.CloseHandle(wintypes.HANDLE(job))
        return None
    return int(job)


def _windows_kill(process: subprocess.Popen[bytes], job: int | None) -> None:
    if sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes

    if job is not None:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
        kernel.TerminateJobObject(wintypes.HANDLE(job), 1)
        kernel.CloseHandle(wintypes.HANDLE(job))
    elif process.poll() is None:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True, check=False)
    process.wait()


__all__ = ["MASK", "Outcome", "child_environment", "execute", "mask"]
