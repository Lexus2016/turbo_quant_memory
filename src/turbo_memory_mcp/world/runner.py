"""Run one procedure in its own process: JSON on stdin, JSON on stdout, bounded in time and output.

This is containment of accidents, not a sandbox. The code runs with the user's
rights; what is limited is the environment it sees, how long it lives, how much
output is kept, and that nothing it started outlives it.
"""

from __future__ import annotations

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
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

from .schema import EXIT_SERVICE_UNAVAILABLE, MAX_STREAM_BYTES
from .secret_guard import MASK, mask, plain_secrets, plain_view, secret_forms
from .store import sha256_hex

_CHUNK = 65_536
_ESCAPE_START_RE = re.compile(r"\\+|[%&]")
_LONGEST_ESCAPE = 40
_TREE_POLL_SECONDS = 0.2
_KILL_GRACE_SECONDS = 1.0
_KILL_ROUNDS = 20
_LOCALE_NAMES = ("LANG", "LANGUAGE")
# Windows cannot start a process without the first two; the others are its HOME.
_WINDOWS_NAMES = ("SYSTEMROOT", "PATHEXT", "USERPROFILE", "HOMEDRIVE", "HOMEPATH")


@dataclass(frozen=True)
class Outcome:
    """What a finished process did. ``failure`` is None only when it exited with 0 in time."""

    exit_code: int | None
    stdout: str
    raw_stdout: str = field(repr=False)  # unmasked, for decoding only: it must never be stored or shown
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

    raw = len(text) - _begun(text, {form for value in secrets for form in secret_forms(value)})
    wanted = plain_secrets(secrets)
    if not wanted:
        return text[:raw]
    # Only the end matters. One character may take up to _LONGEST_ESCAPE; a cut one may be the last thing in the text.
    offset = max(len(text) - _LONGEST_ESCAPE * (len(wanted[0]) + 2), 0)
    tail = text[offset:]
    keep = len(tail)
    for end in (len(tail), *_cut_escapes(tail)):
        view, spans = plain_view(tail[:end])
        begun = _begun(view, wanted)
        if begun:
            keep = min(keep, spans[len(view) - begun][0])
    return text[: min(raw, offset + keep)]


def _cut_escapes(text: str) -> list[int]:
    """Where an escape that the end of ``text`` cuts off may have started, at most the last few places."""

    recent = max(len(text) - _LONGEST_ESCAPE, 0)
    return [match.start() for match in _ESCAPE_START_RE.finditer(text, recent)][-6:]


def _begun(text: str, forms: Iterable[str]) -> int:
    """How many of the last characters of ``text`` begin one of the forms."""

    longest = 0
    for form in forms:
        # Only where the last character of the text occurs in the form can a beginning of it end the text.
        end = form.rfind(text[-1:], longest, min(len(form) - 1, len(text)))
        while end >= longest and text:
            if text.endswith(form[: end + 1]):
                longest = end + 1
                break
            end = form.rfind(text[-1], longest, end)
    return longest


def execute(
    code: bytes, code_sha256: str, payload: Any, *, timeout_s: float, secrets: Mapping[str, str],
    also_masked: Iterable[str] = (),
    cwd: Path | None = None, environ: Mapping[str, str] | None = None,
) -> Outcome:
    """Run ``code`` with ``payload`` on stdin and wait for it and everything it started to be gone.

    ``also_masked`` are values the program was not given but may know from elsewhere, such as a ``.env`` file.
    """

    if sha256_hex(code) != code_sha256:
        raise ValueError("the code does not match its recorded hash")
    values = [*secrets.values(), *also_masked]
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
            killed = exit_code is None or exit_code < 0
            errors = _stream_text(stderr, values, killed=killed)
            failure = None
            if exit_code is None:
                failure = f"timed out after {timeout_s:g} s"
            elif exit_code != 0:
                last = errors.strip().splitlines()[-1:] or [""]
                failure = f"exit code {exit_code}: {last[0][:300]}"
            return Outcome(
                exit_code=exit_code, stdout=_stream_text(stdout, values, killed=killed), stderr=errors,
                raw_stdout=bytes(stdout.kept).decode("utf-8", errors="replace"),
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
    most, and ``_Lineage`` finds those that left it. What can still escape is a
    process on macOS that detaches itself twice within a fraction of a second
    and either replaces its environment or is a program of the system itself
    (``/bin/sleep``), whose environment macOS does not show.
    """

    def __init__(self, argv: Sequence[str], *, env: Mapping[str, str], cwd: Path | None, marker: str) -> None:
        flags = 0
        if sys.platform == "win32":
            flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        self._marker = marker
        self._lineage = _Lineage()  # notes which children we already have, so before the start
        marked = {**env, "PATH": os.pathsep.join([env.get("PATH", os.defpath), marker])}
        # Unbuffered: closing a buffered pipe waits for a write that another thread is blocked in.
        self._process = subprocess.Popen(
            list(argv), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
            env=marked, cwd=cwd, start_new_session=sys.platform != "win32", creationflags=flags,
        )
        self._job: int | None = None
        self._stop = threading.Event()
        self._ended = False
        if sys.platform == "win32":
            self._job = _windows_job(self._process)
        else:
            self._lineage.follow(self._process.pid)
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
            self._lineage.members(quick=True)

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
        self._lineage.reap()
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
        """Every living descendant."""

        return sorted((self._lineage.members() | _marked_processes(self._marker)) - {self._process.pid, os.getpid()})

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


class _Lineage:
    """Descendants of one process, also after their parents are gone.

    macOS keeps the unique id of the original parent with every process. Linux
    hands orphans to the nearest ancestor that asked for them, which is this
    process. Elsewhere a child is known only if it was seen while its parent
    lived.
    """

    def __init__(self) -> None:
        self._root = 0
        self._seen: dict[int, str] = {}
        self._ids: set[int] = set()
        self._strangers: set[int] = set()
        self._own: set[int] = set()
        self._lock = threading.Lock()  # the watcher and kill() both look for members
        if sys.platform == "linux":
            import ctypes

            ctypes.CDLL(None).prctl(36, 1, 0, 0, 0)  # PR_SET_CHILD_SUBREAPER
            self._own = {pid for pid, parent, _ in _process_table() if parent == os.getpid()}

    def follow(self, root: int) -> None:
        self._root = root
        ids = _darwin_ids(root)
        self._ids = {ids[0]} if ids is not None else set()

    def members(self, *, quick: bool = False) -> set[int]:
        """Living descendants. ``quick`` skips processes already known to be strangers."""

        with self._lock:
            family = self._darwin_family(quick) if sys.platform == "darwin" else self._table_family()
        return family - {self._root}

    def _darwin_family(self, quick: bool) -> set[int]:
        found = []
        for pid in _darwin_pids():
            ids = None if quick and pid in self._strangers else _darwin_ids(pid)
            if ids is not None:
                found.append((*ids, pid))
        family = set()
        for own_id, parent_id, pid in sorted(found):  # ids only grow, so a parent comes before its child
            if own_id in self._ids or parent_id in self._ids:
                self._ids.add(own_id)
                family.add(pid)
            else:
                self._strangers.add(pid)
        return family

    def _table_family(self) -> set[int]:
        table = _process_table()
        started = {pid: start for pid, _, start in table}
        family = {self._root, *(pid for pid, start in self._seen.items() if started.get(pid) == start)}
        if sys.platform == "linux":
            family |= {pid for pid, parent, _ in table if parent == os.getpid() and pid not in self._own}
        grown = True
        while grown:
            children = {pid for pid, parent, _ in table if parent in family} - family
            family |= children
            grown = bool(children)
        self._seen.update({pid: started[pid] for pid in family - {self._root} if pid in started})
        return family

    def reap(self) -> None:
        """Collect the exit status of orphans that were handed to this process."""

        if sys.platform != "linux":
            return
        with self._lock:
            seen = list(self._seen)
        for pid in seen:
            try:
                os.waitpid(pid, os.WNOHANG)
            except (ChildProcessError, PermissionError):
                continue


def _darwin_pids() -> list[int]:
    if sys.platform != "darwin":
        return []
    import ctypes

    library = ctypes.CDLL("/usr/lib/libproc.dylib")
    room = library.proc_listallpids(None, 0) + 64
    pids = (ctypes.c_int * room)()
    count = library.proc_listallpids(pids, ctypes.sizeof(pids))
    return [pid for pid in pids[: max(count, 0)] if pid > 0]


def _darwin_ids(pid: int) -> tuple[int, int] | None:
    """The unique id of a process and of the process that started it; neither is ever reused."""

    if sys.platform != "darwin":
        return None
    import ctypes

    ids = (ctypes.c_uint64 * 7)()  # struct proc_uniqidentifierinfo: a 16-byte uuid, own id, parent id, reserved
    size = ctypes.sizeof(ids)
    # 17 is PROC_PIDUNIQIDENTIFIERINFO
    read = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidinfo(pid, 17, ctypes.c_uint64(0), ids, size)
    return (int(ids[2]), int(ids[3])) if read == size else None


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
