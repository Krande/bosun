"""Which file a program name starts on Windows, with the platform faked."""

from __future__ import annotations

import ntpath
import os
import shutil
import stat
import types

import pytest

from bosun import exec as bosun_exec
from bosun import programs
from bosun.exec import SubprocessRunner, have
from bosun.programs import find_program, resolved

CWD = r"C:\work"
SYSTEM32 = r"C:\Windows\System32"
POWERSHELL = SYSTEM32 + r"\WindowsPowerShell\v1.0"
TOOLS = r"C:\Tools"
ALIASES = r"C:\Users\dev\AppData\Local\Microsoft\WindowsApps"


class FakeWindows:
    """A file system and a process launcher, both working on Windows paths."""

    def __init__(self, monkeypatch):
        self.files: set[str] = set()
        self.directories: set[str] = set()
        self.started: list[list[str]] = []
        self.monkeypatch = monkeypatch
        environ = {"SYSTEMROOT": r"C:\Windows", "PATH": f"{SYSTEM32};{TOOLS}"}
        # In place of the module's `os`: changing os.name itself breaks pathlib.
        self.os = types.SimpleNamespace(name="nt", environ=environ, stat=self.stat)
        monkeypatch.setattr(programs, "os", self.os)
        monkeypatch.setattr(bosun_exec.subprocess, "Popen", self.popen)
        monkeypatch.setattr(bosun_exec.subprocess, "run", self.popen)

    def add(self, *paths: str) -> None:
        self.files |= {p.lower() for p in paths}

    def env(self, **values: str) -> None:
        self.os.environ.update(values)

    def stat(self, path):
        # Resolved as Windows does, so a relative path does reach the planted file.
        full = ntpath.normpath(ntpath.join(CWD, path)).lower()
        if full in self.directories:
            return types.SimpleNamespace(st_mode=stat.S_IFDIR | 0o777)
        if full in self.files:
            return types.SimpleNamespace(st_mode=stat.S_IFREG | 0o777)
        raise FileNotFoundError(path)

    def popen(self, argv, **_):
        self.started.append(argv)
        return types.SimpleNamespace(returncode=0, communicate=lambda *_a, **_k: (b"out", b""))


@pytest.fixture
def windows(monkeypatch):
    return FakeWindows(monkeypatch)


def test_a_file_in_the_current_directory_is_ignored(windows):
    windows.add(rf"{CWD}\wsl.exe", rf"{SYSTEM32}\wsl.exe")
    assert SubprocessRunner().run(["wsl.exe", "--version"]).ok
    assert windows.started == [[rf"{SYSTEM32}\wsl.exe", "--version"]]


@pytest.mark.parametrize("name", ["wsl.exe", "diskpart", "docker"])
def test_a_file_only_in_the_current_directory_is_not_found(windows, name):
    windows.add(rf"{CWD}\{name}", rf"{CWD}\{name}.exe")
    assert not have(name)
    assert SubprocessRunner().run([name]).returncode == 127
    assert windows.started == []


def test_system32_wins_over_path(windows):
    windows.env(PATH=f"{TOOLS};{SYSTEM32}")
    windows.add(rf"{TOOLS}\diskpart.exe", rf"{SYSTEM32}\diskpart.exe")
    assert find_program("diskpart") == rf"{SYSTEM32}\diskpart.exe"


def test_powershell_is_found_in_its_own_directory(windows):
    windows.env(PATH=TOOLS)
    windows.add(rf"{TOOLS}\powershell.exe", rf"{POWERSHELL}\powershell.exe")
    windows.add(rf"{POWERSHELL}\other.exe")
    assert find_program("powershell.exe") == rf"{POWERSHELL}\powershell.exe"
    assert find_program("other.exe") is None


@pytest.mark.parametrize(
    "entry", ["", ".", "bin", r"..\work", r"\work", "/work", "C:", r"C:bin", '""', r"%UNSET%\bin"]
)
def test_path_entries_that_depend_on_the_current_directory_are_skipped(windows, entry):
    windows.add(rf"{CWD}\docker.exe", rf"{CWD}\bin\docker.exe", rf"{CWD}\%UNSET%\bin\docker.exe")
    windows.env(PATH=entry)
    assert find_program("docker") is None
    windows.add(rf"{TOOLS}\docker.exe")
    windows.env(PATH=f"{entry};{TOOLS}")
    assert find_program("docker") == rf"{TOOLS}\docker.exe"


@pytest.mark.parametrize("root", ["", "Windows", r"\Windows"])
def test_a_system_root_that_is_not_absolute_is_skipped(windows, root):
    windows.add(rf"{CWD}\System32\wsl.exe", rf"{CWD}\Windows\System32\wsl.exe")
    windows.add(r"C:\Windows\System32\wsl.exe")
    windows.env(SYSTEMROOT=root, PATH=TOOLS)
    assert find_program("wsl.exe") is None


@pytest.mark.parametrize(
    "entry",
    [TOOLS, TOOLS + "\\", f'"{TOOLS}"', "C:/Tools", r"\\server\share\bin", r"\\server\share"],
)
def test_an_absolute_path_entry_is_searched(windows, entry):
    expected = ntpath.join(entry.strip('"'), "docker.exe")
    windows.add(ntpath.normpath(expected))
    windows.env(PATH=entry)
    assert find_program("docker") == expected
    assert have("docker")


def test_an_app_execution_alias_is_found(windows):
    """os.stat reports the alias itself as a regular file, with no size."""
    windows.add(rf"{ALIASES}\winget.exe")
    windows.env(PATH=f"{SYSTEM32};{ALIASES}")
    assert find_program("winget") == rf"{ALIASES}\winget.exe"


def test_a_directory_is_not_a_program(windows):
    windows.directories.add(rf"{SYSTEM32}\docker.exe".lower())
    windows.add(rf"{TOOLS}\docker.exe")
    assert find_program("docker") == rf"{TOOLS}\docker.exe"


@pytest.mark.parametrize("extension", ["cmd", "bat"])
def test_a_batch_file_alone_is_not_found_and_not_started(windows, extension):
    """cmd.exe would run it, and look in the current directory for what it calls."""
    windows.add(rf"{TOOLS}\docker.{extension}")
    assert not have("docker")
    assert SubprocessRunner().run(["docker", "info"]).returncode == 127
    assert SubprocessRunner().spawn(["docker", "info"]) is False
    assert windows.started == []


def test_a_batch_file_does_not_hide_a_program_later_on_path(windows):
    windows.env(PATH=rf"C:\First;{TOOLS}")
    windows.add(r"C:\First\docker.cmd", rf"{TOOLS}\docker.exe")
    assert SubprocessRunner().run(["docker"]).ok
    assert windows.started == [[rf"{TOOLS}\docker.exe"]]


@pytest.mark.parametrize("name", ["pixi.cmd", "pixi.BAT", "pixi.vbs", "pixi.1"])
def test_a_name_with_another_extension_is_not_found(windows, name):
    windows.add(rf"{TOOLS}\{name}", rf"{TOOLS}\{name}.exe")
    assert not have(name)
    assert SubprocessRunner().run([name]).returncode == 127
    assert windows.started == []


@pytest.mark.parametrize("name", ["tool.exe", "tool.com", "TOOL.EXE"])
def test_a_name_with_a_program_extension_is_looked_up_as_it_is(windows, name):
    windows.add(rf"{TOOLS}\{name}")
    assert find_program(name) == rf"{TOOLS}\{name}"


@pytest.mark.parametrize("pathext", ["", ".CMD", ".CMD;.EXE", ".COM;.EXE;.BAT;.CMD;.VBS"])
def test_pathext_changes_nothing(windows, pathext):
    windows.env(PATHEXT=pathext)
    windows.add(rf"{TOOLS}\pixi.cmd", rf"{TOOLS}\pixi.com")
    assert find_program("pixi") is None
    windows.add(rf"{TOOLS}\pixi.exe")
    assert find_program("pixi") == rf"{TOOLS}\pixi.exe"


def test_a_program_that_is_not_found_is_reported_and_never_started(windows, capsys):
    runner = SubprocessRunner(verbose=True)
    res = runner.run(["docker", "info"])
    assert (res.returncode, res.stdout, res.timed_out) == (127, "", False)
    assert "cannot find the file" in res.stderr
    assert runner.spawn(["docker", "info"]) is False
    assert windows.started == []
    assert "$ docker info" in capsys.readouterr().err


def test_a_detached_program_is_resolved_too(windows, capsys):
    windows.add(rf"{CWD}\docker.exe", rf"{TOOLS}\docker.exe")
    assert SubprocessRunner(verbose=True).spawn(["docker", "info"]) is True
    assert windows.started == [[rf"{TOOLS}\docker.exe", "info"]]
    assert "(detached) docker info" in capsys.readouterr().err


@pytest.mark.parametrize("path", [r"C:\Other\tool.exe", r"bin\tool.exe", "bin/tool", "C:tool.exe"])
def test_a_program_with_a_directory_is_used_as_is(windows, path):
    assert resolved([path, "x"]) == [path, "x"]
    assert SubprocessRunner().run([path, "x"]).ok
    assert windows.started == [[path, "x"]]


def test_ending_a_process_tree_starts_the_taskkill_of_the_system(windows, monkeypatch):
    windows.add(rf"{CWD}\taskkill.exe", rf"{SYSTEM32}\taskkill.exe")
    monkeypatch.setattr(bosun_exec.os, "name", "nt")
    bosun_exec.kill_tree(types.SimpleNamespace(pid=42, kill=lambda: pytest.fail("not the tree")))
    monkeypatch.undo()
    assert windows.started == [[rf"{SYSTEM32}\taskkill.exe", "/F", "/T", "/PID", "42"]]


def test_without_taskkill_the_child_alone_is_ended(windows, monkeypatch):
    windows.add(rf"{CWD}\taskkill.exe")
    killed = []
    monkeypatch.setattr(bosun_exec.os, "name", "nt")
    bosun_exec.kill_tree(types.SimpleNamespace(pid=42, kill=lambda: killed.append(True)))
    monkeypatch.undo()
    assert killed and windows.started == []


@pytest.mark.skipif(os.name == "nt", reason="the behaviour off Windows")
def test_off_windows_the_name_is_passed_on(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: f"/opt/bin/{name}")
    assert resolved(["docker", "info"]) == ["docker", "info"]
    assert find_program("docker") == "/opt/bin/docker"
    assert have("docker")
