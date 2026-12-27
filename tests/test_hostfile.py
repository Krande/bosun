"""Files on the Windows side: every byte bosun does not change stays.

``.wslconfig`` is a person's own file, saved by whichever editor or shell they
use, so these compare bytes rather than decoded text.
"""

from __future__ import annotations

import codecs
import os
import stat

import pytest

from bosun import cli, hostfile
from bosun.exec import BosunError
from bosun.keepalive import LAUNCHER_NAME, KeepAlive, write_idle_setting
from fakes import FakeRunner, healthy_machine

WSL_3 = "WSL version: 3.0.5.0\n"

ENCODINGS = pytest.mark.parametrize(
    ("bom", "encoding"),
    [
        (b"", "utf-8"),
        (codecs.BOM_UTF8, "utf-8"),
        (codecs.BOM_UTF16_LE, "utf-16-le"),
    ],
    ids=["utf-8", "utf-8-bom", "utf-16-le"],
)
NEWLINES = pytest.mark.parametrize("nl", ["\r\n", "\n"], ids=["crlf", "lf"])

REFUSED = {
    "cp1252": "# nøte\r\n[wsl2]\r\nmemory=4GB\r\n".encode("cp1252"),
    "utf-16-le-no-bom": "[wsl2]\r\nmemory=4GB\r\n".encode("utf-16-le"),
    "utf-16-be-bom": codecs.BOM_UTF16_BE + "[wsl2]\r\nmemory=4GB\r\n".encode("utf-16-be"),
    "utf-32-le-bom": codecs.BOM_UTF32_LE + "[wsl2]\n".encode("utf-32-le"),
    "utf-32-be-bom": codecs.BOM_UTF32_BE + "[wsl2]\n".encode("utf-32-be"),
    "utf-16-odd-length": codecs.BOM_UTF16_LE + "[wsl2]\n".encode("utf-16-le") + b"x",
    "binary": bytes(range(256)),
}
EVERY_REFUSED = pytest.mark.parametrize("data", list(REFUSED.values()), ids=list(REFUSED))


def config(home, data):
    path = home / ".wslconfig"
    path.write_bytes(data)
    return path


def write(home, *, enabled=True, dry_run=False):
    return write_idle_setting([].append, home, enabled=enabled, dry_run=dry_run)


@pytest.fixture
def replaced(monkeypatch):
    """The files moved into place, so "not written" can be told from "same bytes"."""
    calls = []
    real = os.replace

    def spy(source, target):
        calls.append(target)
        real(source, target)

    monkeypatch.setattr("bosun.hostfile.os.replace", spy)
    return calls


# ── editing ────────────────────────────────────────────────────────────────


@ENCODINGS
@NEWLINES
@pytest.mark.parametrize(
    ("before", "enabled", "after"),
    [
        (
            "# nøte\n[wsl2]\nmemory=4GB\n",
            True,
            "# nøte\n[wsl2]\nmemory=4GB\n\n[general]\ninstanceIdleTimeout=-1\n",
        ),
        (
            "# nøte\n[general]\ninstanceIdleTimeout=60000\n[wsl2]\nmemory=4GB\n",
            True,
            "# nøte\n[general]\ninstanceIdleTimeout=-1\n[wsl2]\nmemory=4GB\n",
        ),
        (
            "# nøte\n[general]\ninstanceIdleTimeout=-1\n[wsl2]\nmemory=4GB\n",
            False,
            "# nøte\n[general]\n[wsl2]\nmemory=4GB\n",
        ),
    ],
    ids=["set", "change", "remove"],
)
def test_the_encoding_and_line_endings_are_kept(
    tmp_path, bom, encoding, nl, before, enabled, after
):
    path = config(tmp_path, bom + before.replace("\n", nl).encode(encoding))

    assert write(tmp_path, enabled=enabled) is True

    assert path.read_bytes() == bom + after.replace("\n", nl).encode(encoding)


@ENCODINGS
@NEWLINES
def test_set_then_remove_gives_the_original_bytes(tmp_path, bom, encoding, nl):
    original = bom + "[general]\n# nøte\n\n[wsl2]\nmemory=4GB".replace("\n", nl).encode(encoding)
    path = config(tmp_path, original)

    write(tmp_path)
    write(tmp_path, enabled=False)

    assert path.read_bytes() == original


def test_each_line_keeps_its_own_ending(tmp_path):
    path = config(tmp_path, b"# a\r\n[general]\n# b\r\n\n[wsl2]\r\nmemory=4GB\n")

    write(tmp_path)

    # The new line ends like the first one.
    assert path.read_bytes() == (
        b"# a\r\n[general]\n# b\r\ninstanceIdleTimeout=-1\r\n\n[wsl2]\r\nmemory=4GB\n"
    )


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (b"[general]", b"[general]\ninstanceIdleTimeout=-1\n"),
        (
            b"[wsl2]\r\nmemory=4GB",
            b"[wsl2]\r\nmemory=4GB\r\n\r\n[general]\r\ninstanceIdleTimeout=-1\r\n",
        ),
        (b"[general]\r\ninstanceIdleTimeout=0", b"[general]\r\ninstanceIdleTimeout=-1"),
    ],
    ids=["appended-to-section", "appended-section", "changed-in-place"],
)
def test_a_missing_final_newline(tmp_path, before, after):
    path = config(tmp_path, before)

    write(tmp_path)

    assert path.read_bytes() == after


@pytest.mark.parametrize("separator", ["\u2028", "\u0085", "\x0c", "\x0b", "\r"])
def test_only_newlines_end_a_line(tmp_path, separator):
    comment = f"# nøte{separator}instanceIdleTimeout=-1\n".encode()
    path = config(tmp_path, comment + b"[general]\n")

    assert write(tmp_path) is True, "the text in the comment is not the setting"

    assert path.read_bytes() == comment + b"[general]\ninstanceIdleTimeout=-1\n"


@pytest.mark.parametrize(
    "line", [b"instanceIdleTimeout=-1", b"InstanceIdleTimeout = -1"], ids=["plain", "spaced"]
)
def test_a_key_that_is_already_right_is_not_written(tmp_path, replaced, line):
    original = b"[general]\r\n" + line
    path = config(tmp_path, original)

    assert write(tmp_path) is False

    assert path.read_bytes() == original
    assert not replaced


@pytest.mark.parametrize("original", [None, b"", b"[wsl2]\nmemory=4GB"])
def test_removing_an_absent_key_writes_nothing(tmp_path, replaced, original):
    if original is not None:
        config(tmp_path, original)

    assert write(tmp_path, enabled=False) is False

    assert not replaced
    assert (tmp_path / ".wslconfig").exists() is (original is not None)


@pytest.mark.parametrize("original", [None, b""], ids=["missing", "empty"])
def test_a_new_file_is_utf_8_without_a_mark(tmp_path, original):
    if original is not None:
        config(tmp_path, original)

    write(tmp_path)

    assert (tmp_path / ".wslconfig").read_bytes() == b"[general]\ninstanceIdleTimeout=-1\n"


# ── refusing ───────────────────────────────────────────────────────────────


@EVERY_REFUSED
@pytest.mark.parametrize("enabled", [True, False], ids=["set", "remove"])
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry", "real"])
def test_an_unreadable_encoding_is_refused(tmp_path, replaced, data, enabled, dry_run):
    path = config(tmp_path, data)

    with pytest.raises(BosunError) as error:
        write(tmp_path, enabled=enabled, dry_run=dry_run)

    assert str(path) in str(error.value)
    assert "left as it is" in str(error.value)
    assert "UTF-8" in str(error.value)
    assert path.read_bytes() == data
    assert not replaced


def test_a_file_that_cannot_be_read_is_named(tmp_path):
    (tmp_path / ".wslconfig").mkdir()

    with pytest.raises(BosunError, match="cannot read") as error:
        write(tmp_path)

    assert str(tmp_path / ".wslconfig") in str(error.value)


# ── writing ────────────────────────────────────────────────────────────────


def test_a_failed_replace_leaves_the_file_and_no_temporary(tmp_path, monkeypatch):
    path = config(tmp_path, b"[wsl2]\nmemory=4GB\n")

    def fail(*_):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr("bosun.hostfile.os.replace", fail)

    with pytest.raises(BosunError, match="cannot write") as error:
        write(tmp_path)

    assert str(path) in str(error.value)
    assert path.read_bytes() == b"[wsl2]\nmemory=4GB\n"
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == [".wslconfig"]


def test_the_mode_is_kept(tmp_path):
    path = config(tmp_path, b"")
    path.chmod(0o640)

    write(tmp_path)

    assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_a_read_only_file_is_not_replaced(tmp_path, monkeypatch):
    path = config(tmp_path, b"[wsl2]\n")
    monkeypatch.setattr("bosun.hostfile.os.access", lambda *_: False)

    with pytest.raises(BosunError, match="cannot write"):
        write(tmp_path)

    assert path.read_bytes() == b"[wsl2]\n"


def test_a_symlink_is_followed(tmp_path):
    target = tmp_path / "kept" / "wslconfig"
    target.parent.mkdir()
    target.write_bytes(b"[wsl2]\n")
    link = tmp_path / ".wslconfig"
    link.symlink_to(target)

    hostfile.write(link, hostfile.HostText("[general]\n"))

    assert link.is_symlink()
    assert target.read_bytes() == b"[general]\n"


# ── the commands ───────────────────────────────────────────────────────────


class Registry:
    def __init__(self):
        self.values = {LAUNCHER_NAME: "old command"}

    def get(self, name):
        return self.values.get(name)

    def set(self, name, command):
        self.values[name] = command
        return True

    def delete(self, name):
        return self.values.pop(name, None) is not None


@pytest.fixture
def machine(monkeypatch, tmp_path):
    """A current WSL whose .wslconfig is cp1252, with an old supervisor running."""
    home = tmp_path / "home"
    home.mkdir()
    path = config(home, REFUSED["cp1252"])
    runner = healthy_machine().out("wsl.exe --version", WSL_3).out("Win32_Process", "4242\n")
    registry = Registry()
    monkeypatch.setattr("bosun.cli.SubprocessRunner", lambda **_: runner)
    monkeypatch.setattr("bosun.client.have", lambda _name: True)
    monkeypatch.setattr("bosun.keepalive.WindowsRunKey", lambda: registry)
    monkeypatch.setattr("bosun.keepalive.pathlib.Path.home", lambda: home)
    return path, runner, registry


@pytest.mark.parametrize(
    "argv",
    [["up"], ["up", "--dry-run"], ["keepalive", "on"], ["keepalive", "off"]],
    ids=" ".join,
)
def test_a_refused_file_stops_the_command_without_a_traceback(machine, capsys, argv):
    path, _, _ = machine

    assert cli.main(argv) == 1

    error = capsys.readouterr().err
    assert f"bosun: cannot read {path}" in error
    assert "Traceback" not in error
    assert path.read_bytes() == REFUSED["cp1252"]


def test_keepalive_off_releases_the_distro_before_reporting(machine, capsys):
    _, runner, registry = machine

    assert cli.main(["keepalive", "off"]) == 1

    assert runner.ran("Stop-Process")
    assert LAUNCHER_NAME not in registry.values
    assert "logon item removed" in capsys.readouterr().out


def test_keepalive_status_says_why_it_does_not_know(machine, capsys):
    path, _, _ = machine

    assert cli.main(["keepalive"]) == 0

    assert f"keep-alive: unknown - cannot read {path}" in capsys.readouterr().out


def test_status_reports_everything_else(machine, capsys):
    cli.main(["status"])

    out = capsys.readouterr()
    assert "bosun status" in out.out
    assert "All required checks passed." in out.out or "First failure" in out.out
    assert "Traceback" not in out.err


def test_describe_does_not_raise(tmp_path):
    config(tmp_path, REFUSED["binary"])
    keep = KeepAlive(FakeRunner().out("wsl.exe --version", WSL_3), [].append, home=tmp_path)

    assert "cannot read" in keep.describe(None, True)
