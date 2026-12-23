"""The shell command that reaches this very installation."""

from __future__ import annotations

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
    if found and Path(sys.executable).parent in {Path(found).parent, Path(found).resolve().parent}:
        return _NAME
    direct = [sys.executable, "-m", "turbo_memory_mcp"]
    return subprocess.list2cmdline(direct) if sys.platform == "win32" else shlex.join(direct)


__all__ = ["cli_command"]
