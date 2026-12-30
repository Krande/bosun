"""The script behind Wsl.write_file, run for real in this machine's own bash."""

from __future__ import annotations

import os
import pathlib
import shutil
import stat
import subprocess
import sys

import pytest

from bosun.exec import Result, Wsl

pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or shutil.which("bash") is None, reason="needs a native bash"
)

CONTENT = "tricky 'quotes' $HOME `id` \\backslashes\n\u00e6\u00f8\u00e5\nno newline at the end"


class LocalBash:
    """Runs what Wsl sends into the distro here, with some of its text replaced."""

    def __init__(self, replace: dict[str, str] | None = None):
        self.replace = replace or {}

    def run(self, cmd, *, timeout=None, **_):
        script = cmd[-1]
        if self.replace:
            decoded = subprocess.run(
                ["bash", "-c", script.removesuffix(" | bash -l")], capture_output=True, text=True
            ).stdout
            for old, new in self.replace.items():
                assert old in decoded
                decoded = decoded.replace(old, new)
            script = decoded
        res = subprocess.run(["bash", "-lc", script], capture_output=True, timeout=timeout)
        return Result(res.returncode, res.stdout.decode(), res.stderr.decode())


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    """Where mktemp puts its files, so that a leftover can be seen."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    path = tmp_path / "scratch"
    path.mkdir()
    monkeypatch.setenv("TMPDIR", str(path))
    return path


def write(target, *, runner=None, content=CONTENT, mode="0640"):
    owner = f"{os.getuid()}:{os.getgid()}"
    return Wsl(runner or LocalBash(), "Ubuntu-24.04").write_file(
        str(target), content, mode=mode, owner=owner
    )


@pytest.mark.parametrize("mode", ["0644", "0600"])
def test_the_content_and_mode_arrive_and_nothing_is_left(tmp_path, scratch, mode):
    target = tmp_path / "target.conf"
    target.write_text("previous")

    res = write(target, mode=mode)

    assert res.ok, res.stderr
    assert target.read_bytes() == CONTENT.encode()
    assert stat.S_IMODE(target.stat().st_mode) == int(mode, 8)
    assert list(scratch.iterdir()) == []


def test_a_path_with_shell_syntax_is_one_path(tmp_path, scratch):
    target = tmp_path / "it's $HOME; touch injected"
    assert write(target).ok
    assert target.read_bytes() == CONTENT.encode()


def test_a_failed_install_keeps_its_exit_code_and_leaves_nothing(tmp_path, scratch):
    failing = tmp_path / "failing-install"
    failing.write_text("#!/bin/sh\nexit 7\n")
    failing.chmod(0o755)

    res = write(tmp_path / "target", runner=LocalBash({"/usr/bin/install": str(failing)}))

    assert res.returncode == 7
    assert not (tmp_path / "target").exists()
    assert list(scratch.iterdir()) == []


def test_a_missing_directory_is_an_error_and_leaves_nothing(tmp_path, scratch):
    assert not write(tmp_path / "missing" / "target").ok
    assert list(scratch.iterdir()) == []


def test_nothing_is_written_without_a_scratch_file(tmp_path, scratch):
    target = tmp_path / "target"
    target.write_text("previous")
    scratch.rmdir()

    assert not write(target).ok
    assert target.read_text() == "previous"


def test_a_planted_symlink_is_not_followed(tmp_path, scratch):
    """A name made of the process id and a counter can be guessed in advance."""
    victim = tmp_path / "victim"
    victim.write_text("untouched")
    names = [f"bosun_{os.getpid()}_{n}" for n in range(200)]
    links = [d / name for d in (scratch, pathlib.Path("/tmp")) for name in names]
    try:
        for link in links:
            link.symlink_to(victim)

        assert write(tmp_path / "target").ok

        assert victim.read_text() == "untouched"
        assert all(link.is_symlink() for link in links)
    finally:
        for link in links:
            link.unlink(missing_ok=True)
    assert (tmp_path / "target").read_bytes() == CONTENT.encode()
