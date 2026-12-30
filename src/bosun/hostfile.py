"""Reading and replacing text files on the Windows side.

Read here: UTF-8, with or without a byte order mark, and UTF-16 little-endian
with one. A file is written back the way it was read, and one in any other
encoding is left alone: guessing would damage it.
"""

from __future__ import annotations

import codecs
import errno
import os
import pathlib
import shutil
import tempfile
from dataclasses import dataclass

from .exec import BosunError


@dataclass(frozen=True)
class HostText:
    """A file's text, and what it takes to write it back the same way.

    Line endings are part of ``text``: nothing translates them.
    """

    text: str = ""
    encoding: str = "utf-8"
    bom: bytes = b""


# No UTF-16 big-endian: WSL opens .wslconfig as L"rt,ccs=UTF-8", where the C
# runtime fails with EINVAL on that mark and WSL ignores the whole file. An edit
# would have no effect while bosun reported the distro as held.
_BOMS = (
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
)


def read(path: pathlib.Path) -> HostText:
    """Read ``path``. A missing file reads as an empty UTF-8 one."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return HostText()
    except OSError as exc:
        raise BosunError(f"cannot read {path}: {exc.strerror or exc}") from exc

    bom, encoding = next(
        ((bom, encoding) for bom, encoding in _BOMS if data.startswith(bom)), (b"", "utf-8")
    )
    try:
        text = data[len(bom) :].decode(encoding)
    except UnicodeDecodeError:
        text = None
    # NUL is valid UTF-8, so UTF-16 without a mark would otherwise pass as text.
    if text is None or "\0" in text:
        raise BosunError(
            f"cannot read {path}: its encoding is not one that both bosun and WSL read, so "
            "the file was left as it is. Open it in Notepad, choose 'Save as' with the encoding UTF-8, "
            "then run the command again."
        )
    return HostText(text, encoding, bom)


def write(path: pathlib.Path, content: HostText) -> None:
    """Replace ``path`` in one step, so an interrupted write cannot truncate it."""
    data = content.bom + content.text.encode(content.encoding)
    try:
        target = pathlib.Path(os.path.realpath(path))  # keep a symlink, update what it points at
        exists = target.exists()
        if exists and not os.access(target, os.W_OK):
            # Replacing needs no write permission on the file itself; respect it anyway.
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(target))

        fd, name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
        tmp = pathlib.Path(name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            if exists:
                shutil.copymode(target, tmp)
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
    except OSError as exc:
        raise BosunError(f"cannot write {path}: {exc.strerror or exc}") from exc
