r"""Pure editing of ``/etc/wsl.conf`` and ``.wslconfig``.

``wsl.conf`` is an INI file WSL reads at distro start. bosun needs two keys in
it: ``[boot] systemd=true`` (the engine's service unit needs systemd as PID 1)
and ``[user] default=<name>`` (so interactive shells land on the right account).

The editing is a set of string->string functions with no I/O, because this is
the step most likely to silently corrupt a working machine: the file may already
contain sections bosun knows nothing about — ``[network]``, ``[interop]``,
``[automount]`` — and clobbering them breaks DNS or drive mounts in ways that
surface much later. So every function here preserves unknown sections, comments,
blank lines and ordering, and the tests assert exactly that.

``set_key`` and ``remove_key`` also keep every line's own ending, which matters
for a file a person edits on Windows. A line ends at ``\n`` or ``\r\n`` and
nowhere else. ``with_systemd`` and ``with_default_user`` edit a file inside the
distro, and write it with ``\n`` throughout.
"""

from __future__ import annotations

import re


def _lines(text: str) -> list[str]:
    """The lines of ``text``, each with its ending.

    Not ``str.splitlines``, which also splits at characters such as U+2028 and
    form feed that are part of a comment here.
    """
    return re.findall(r"[^\n]*\n|[^\n]+", text)


def _ending(line: str) -> str:
    if line.endswith("\r\n"):
        return "\r\n"
    return "\n" if line.endswith("\n") else ""


def _lf(text: str) -> str:
    r"""``text`` with every line ending, the last included, as ``\n``."""
    return "".join(f"{line}\n" for line in text.splitlines())


def _is_section(line: str) -> bool:
    s = line.strip()
    return s.startswith("[") and s.endswith("]") and len(s) > 2


def _section_name(line: str) -> str:
    return line.strip()[1:-1].strip().lower()


def _key_of(line: str) -> str | None:
    """The key on an assignment line, or None for comments/blanks/sections."""
    s = line.strip()
    if not s or s.startswith("#") or s.startswith(";") or _is_section(s):
        return None
    key, sep, _ = s.partition("=")
    return key.strip().lower() if sep else None


def get(text: str, section: str, key: str) -> str | None:
    """Return the value of ``key`` in ``section``, or None if absent."""
    section, key = section.lower(), key.lower()
    current = ""
    for line in _lines(text):
        if _is_section(line):
            current = _section_name(line)
            continue
        if current == section and _key_of(line) == key:
            return line.split("=", 1)[1].strip()
    return None


def set_key(text: str, section: str, key: str, value: str) -> str:
    r"""Return ``text`` with ``section.key`` set to ``value``.

    Updates the key in place when present, appends it to an existing section
    when absent, and appends a whole new section when that is absent too.
    Everything else in the file is passed through untouched. A new line ends
    like the first line of the file, or with ``\n`` when that has no ending.
    """
    section, key_l = section.lower(), key.lower()
    lines = _lines(text)
    newline = (_ending(lines[0]) if lines else "") or "\n"
    current = ""
    # Index just past the last non-blank line of the target section, taking
    # its first occurrence when the header is repeated.
    insert_at: int | None = None
    appending = False

    for index, line in enumerate(lines):
        if _is_section(line):
            current = _section_name(line)
            appending = current == section and insert_at is None
        elif current == section and _key_of(line) == key_l:
            lines[index] = f"{key}={value}{_ending(line)}"
            return "".join(lines)
        if appending and line.strip():
            insert_at = index + 1

    added = [f"{key}={value}{newline}"]
    if insert_at is None:  # no such section anywhere: append one
        insert_at = len(lines)
        added.insert(0, f"[{section}]{newline}")
        if lines and lines[-1].strip():
            added.insert(0, newline)

    # Only a last line can lack an ending, and it needs one to be followed.
    if insert_at and not _ending(lines[insert_at - 1]):
        lines[insert_at - 1] += newline
    lines[insert_at:insert_at] = added
    return "".join(lines)


def remove_key(text: str, section: str, key: str) -> str:
    """Return ``text`` without ``section.key``; everything else untouched.

    The section header stays even when it ends up empty: removing it would
    also take any comments a person left under it.
    """
    section, key_l = section.lower(), key.lower()
    out: list[str] = []
    current = ""
    for line in _lines(text):
        if _is_section(line):
            current = _section_name(line)
        elif current == section and _key_of(line) == key_l:
            continue
        out.append(line)
    return "".join(out)


def with_systemd(text: str, enabled: bool = True) -> str:
    """Ensure ``[boot] systemd=`` reflects ``enabled``."""
    return set_key(_lf(text), "boot", "systemd", "true" if enabled else "false")


def with_default_user(text: str, user: str) -> str:
    """Ensure ``[user] default=<user>``."""
    return set_key(_lf(text), "user", "default", user)


def systemd_enabled(text: str) -> bool:
    """True when ``[boot] systemd`` is set to a truthy value."""
    return (get(text, "boot", "systemd") or "").strip().lower() in ("true", "1", "yes", "on")


def default_user(text: str) -> str | None:
    return get(text, "user", "default")
