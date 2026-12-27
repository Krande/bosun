"""Where the programs bosun starts are found on the host.

Given a bare name, Windows' CreateProcess looks in the current directory before
System32 and PATH. A file called ``wsl.exe`` or ``diskpart.exe`` in whatever
directory bosun was started from would then run in place of the real one, and
diskpart runs elevated. ``shutil.which`` searches the current directory first as
well, so it is no substitute. The lookup here never does, and both the process
runner and the "is it installed" checks use it, so they cannot disagree.

Like CreateProcess, it adds only ``.exe`` to a bare name and does not read
PATHEXT. A batch file is never the answer: cmd.exe would run it, which looks for
the commands inside it in the current directory first, and gives characters such
as ``&`` in the arguments a meaning of their own.

Off Windows nothing searches the current directory, and nothing changes.
"""

from __future__ import annotations

import errno
import ntpath
import os
import shutil
import stat
from collections.abc import Iterator, Sequence


def find_program(name: str) -> str | None:
    """The path ``name`` resolves to, or None when there is no such program.

    For a bare name on Windows that is an .exe or .com file, never a batch file.
    """
    if os.name != "nt" or _has_directory(name):
        return shutil.which(name)
    filename = _windows_filename(name)
    if filename is None:
        return None
    for directory in _windows_directories(name):
        path = ntpath.join(directory, filename)
        if _is_file(path):
            return path
    return None


def resolved(cmd: Sequence[str]) -> list[str]:
    """``cmd`` with a bare program name replaced by its absolute path on Windows.

    Raises what starting a missing program raises, so the caller handles one
    case: falling back to the bare name would bring the directory search back.
    """
    argv = list(cmd)
    if os.name != "nt" or _has_directory(argv[0]):
        return argv
    path = find_program(argv[0])
    if path is None:
        # The fourth argument is the Windows error code, ignored elsewhere.
        raise FileNotFoundError(errno.ENOENT, "The system cannot find the file specified", None, 2)
    return [path, *argv[1:]]


def _has_directory(name: str) -> bool:
    # Also true for "C:tool.exe", which names a directory: the current one of C:.
    return ntpath.basename(name) != name


def _windows_directories(name: str) -> Iterator[str]:
    root = os.environ.get("SYSTEMROOT", "")
    if _is_absolute(root):
        system32 = ntpath.join(root, "System32")
        yield system32
        if name.lower() in ("powershell", "powershell.exe"):
            yield ntpath.join(system32, "WindowsPowerShell", "v1.0")

    for entry in os.environ.get("PATH", "").split(";"):
        directory = entry.strip('"')
        if _is_absolute(directory):
            yield directory


def _is_absolute(path: str) -> bool:
    """True for a path that means the same whatever the current directory is.

    Not ``isabs``: before Python 3.13 that accepts ``\\tools``, which depends on
    the current drive.
    """
    drive, rest = ntpath.splitdrive(path.replace("/", "\\"))
    return drive.startswith("\\\\") or (bool(drive) and rest.startswith("\\"))


def _windows_filename(name: str) -> str | None:
    """The file CreateProcess would look for, or None for one it should not start."""
    extension = ntpath.splitext(name)[1].lower()
    if not extension:
        return name + ".exe"
    return name if extension in (".exe", ".com") else None


def _is_file(path: str) -> bool:
    """True for a file, app execution aliases included.

    Those (winget is one) are reparse points that cannot be followed. ``os.stat``
    describes the alias itself then, as a regular file.
    """
    try:
        return stat.S_ISREG(os.stat(path).st_mode)
    except (OSError, ValueError):
        return False
