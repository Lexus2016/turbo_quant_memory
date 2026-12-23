"""The shell command that reaches this very installation."""

from __future__ import annotations

import filecmp
import shlex
import shutil
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

_NAME = "turbo-memory-mcp"


@lru_cache(maxsize=1)
def cli_command() -> str:
    """``turbo-memory-mcp`` when that name leads here, else the full path of this interpreter.

    An older copy earlier on PATH would not know the ``procedure`` command, and
    a server started by ``uvx`` or from a virtual environment may not be on PATH at all.
    """

    found = shutil.which(_NAME)
    if found and _leads_here(Path(found)):
        return _NAME
    # Agents on Windows mostly use Git Bash, where an unquoted backslash disappears; every shell takes the slash.
    direct = [Path(sys.executable).as_posix(), "-m", "turbo_memory_mcp"]
    return subprocess.list2cmdline(direct) if sys.platform == "win32" else shlex.join(direct)


def _leads_here(found: Path) -> bool:
    """Whether a launcher belongs to this installation: it lies in it, links into it or is a copy of its own one."""

    home = Path(sys.executable).parent
    if home in {found.parent, found.resolve().parent}:
        return True
    try:
        # uv copies launchers on Windows; each names its interpreter, so equal bytes mean the same one.
        return filecmp.cmp(found, home / found.name, shallow=False)
    except OSError:
        return False


__all__ = ["cli_command"]
