"""Holding the distro open.

WSL idles an instance out about a minute after its last Windows-side command,
taking the localhost forward to the engine with it. The subtleties encoded here
were measured rather than reasoned about, so the tests pin the specific
mechanics — if someone swaps dbus-launch for something that looks equivalent,
or drops the brackets from the pgrep pattern, these fail.
"""

from __future__ import annotations

import fnmatch
import os
import pathlib
import re
import subprocess
import sys

import pytest

from bosun import flows, keepalive
from bosun.config import resolve
from bosun.exec import DryRunRunner, Result, Wsl, command_line
from bosun.keepalive import ARMED_NOW, KEEPALIVE_MARKER, LAUNCHER_NAME, KeepAlive
from fakes import FakeRunner, healthy_machine


class Registry:
    def __init__(self, values=None):
        self.values = dict(values or {})

    def get(self, name):
        return self.values.get(name)

    def set(self, name, command):
        self.values[name] = command
        return True

    def delete(self, name):
        return self.values.pop(name, None) is not None


def keeper(runner=None, registry=None, logs=None):
    return KeepAlive(
        runner or FakeRunner(), (logs if logs is not None else []).append, registry or Registry()
    )


# ── the arming mechanics ───────────────────────────────────────────────────


def test_the_marker_cannot_match_itself():
    """`pgrep -f` sees its own shell's command line, which contains the pattern.

    Without the brackets the probe always reports a keep-alive that is not
    there, so nothing ever gets armed — silently.
    """
    assert "--[f]ork" in KEEPALIVE_MARKER
    assert "--fork" not in KEEPALIVE_MARKER.replace("--[f]ork", "")


def test_arming_is_conditional():
    """Unconditional dbus-launch would leak one bus per poll, forever."""
    script = KeepAlive.arm_script()
    assert script.startswith("pgrep -f")
    assert "||" in script
    assert "dbus-launch" in script


def test_arming_reports_a_distinct_code_when_it_acted():
    """Otherwise 'already held' and 'the distro had died' look identical."""
    assert f"exit {ARMED_NOW}" in KeepAlive.arm_script()
    assert ARMED_NOW not in (0, 1, 2, 126, 127)


def test_the_arm_command_goes_through_wsl_exe():
    """WSL counts only processes created by a Windows-side invocation.

    A systemd unit or a wsl.conf boot command inside the instance does not
    count, which is why arming from the Windows side is the whole mechanism.
    """
    cmd = keeper().arm_command("Ubuntu-24.04")
    assert cmd[0] == "wsl.exe"
    assert "--exec" in cmd
    assert "dbus-launch" in " ".join(cmd)


@pytest.mark.parametrize("code", [0, ARMED_NOW])
def test_both_success_codes_are_accepted(code):
    runner = FakeRunner().on("dbus-launch", Result(code))
    assert keeper(runner).arm("Ubuntu-24.04") is True


def test_a_failure_to_arm_is_reported():
    logs: list[str] = []
    runner = FakeRunner().on("dbus-launch", Result(1, "", "no such distro"))
    assert keeper(runner, logs=logs).arm("Ubuntu-24.04") is False
    assert any("could not arm" in line for line in logs)


def test_disarm_does_not_stop_the_distro():
    """Turning the keep-alive off means stop holding it, not shut it down."""
    runner = FakeRunner()
    keeper(runner).disarm("Ubuntu-24.04")
    assert runner.ran("pkill")
    assert not runner.ran("--terminate")
    assert not runner.ran("--shutdown")


# ── the logon entry ────────────────────────────────────────────────────────


def test_the_logon_entry_runs_an_interpreter_not_a_script():
    """A launcher the shell has to interpret can be unavailable, and a hidden
    one that fails has nowhere to report it.

    Asserted against the running interpreter rather than a filename pattern:
    the executable is `python3.14` on a Linux CI runner and `pythonw.exe` on a
    Windows desktop, and the point is neither of those spellings — it is that
    the entry invokes an interpreter with a module, not a script file.
    """
    cmd = keeper().supervisor_command("Ubuntu-24.04")
    interpreter = pathlib.Path(cmd[0])

    assert interpreter.parent == pathlib.Path(sys.executable).parent
    assert interpreter.stem.startswith("python")
    assert "-m" in cmd, "runs a module, so there is no script file to be blocked"
    assert not any(part.endswith((".vbs", ".cmd", ".bat", ".ps1")) for part in cmd)


def test_the_logon_entry_names_the_distro():
    assert "Ubuntu-24.04" in keeper().supervisor_command("Ubuntu-24.04")


@pytest.mark.parametrize("safe_path", [True, False], ids=["as-registered", "without-P"])
def test_the_supervisor_imports_nothing_from_the_current_directory(tmp_path, safe_path):
    """It inherits the directory bosun was run from. The second case shows that
    the planted files are loaded when nothing prevents it."""
    planted = tmp_path / "planted"
    (planted / "bosun").mkdir(parents=True)
    leave_a_trace = "import pathlib\npathlib.Path(__file__).with_suffix('.ran').touch()\n"
    for name in ("bosun/__init__.py", "bosun/__main__.py", "tomllib.py"):
        (planted / name).write_text(leave_a_trace)

    cmd = keeper().supervisor_command("Ubuntu-24.04")
    python = cmd[: cmd.index("bosun") + 1]
    assert python[1:] == ["-P", "-m", "bosun"]
    if not safe_path:
        python.remove("-P")
    env = {k: v for k, v in os.environ.items() if k != "PYTHONSAFEPATH"}
    env["PYTHONPATH"] = str(pathlib.Path(keepalive.__file__).parent.parent)

    res = subprocess.run(
        [*python, "--help"], cwd=planted, env=env, capture_output=True, text=True, timeout=60
    )

    assert res.returncode == 0, res.stderr
    traces = sorted(p.stem for p in planted.rglob("*.ran"))
    assert traces == ([] if safe_path else ["__init__", "__main__"])


def without_safe_path(distro):
    """The command line that earlier versions registered and started."""
    return command_line([p for p in keeper().supervisor_command(distro) if p != "-P"])


def test_a_supervisor_with_either_command_line_is_recognised():
    runner = FakeRunner()
    keeper(runner).supervisor_running()
    pattern = re.search(r"-like '([^']+)'", runner.calls[0][-1]).group(1)
    current = command_line(keeper().supervisor_command("Ubuntu-24.04"))
    for line in (current, without_safe_path("Ubuntu-24.04")):
        assert fnmatch.fnmatch(line, pattern), line
    assert not fnmatch.fnmatch("python.exe -m bosun up", pattern)


def test_up_rewrites_a_logon_item_with_the_earlier_command(monkeypatch):
    monkeypatch.setattr("bosun.client.have", lambda _n: True)
    old = without_safe_path("Ubuntu-24.04")
    registry = Registry({LAUNCHER_NAME: old})
    monkeypatch.setattr("bosun.keepalive.WindowsRunKey", lambda: registry)
    runner = healthy_machine().out("wsl.exe --version", "WSL version: 2.1.5.0\n")
    logs: list[str] = []

    flows.up(DryRunRunner(runner), resolve(), logs.append, prompt=False)
    assert any("would register the logon item" in line for line in logs)
    assert registry.values == {LAUNCHER_NAME: old}

    flows.up(runner, resolve(), logs.append, prompt=False)
    expected = command_line(keeper().supervisor_command("Ubuntu-24.04"))
    assert registry.values == {LAUNCHER_NAME: expected}


def test_registering_is_visible_and_reversible():
    registry = Registry()
    keep = keeper(registry=registry)

    assert keep.is_registered() is False
    assert keep.register("Ubuntu-24.04") is True
    assert keep.is_registered() is True
    assert keep.unregister() is True
    assert keep.is_registered() is False


def test_a_registry_failure_is_reported_not_swallowed():
    class Refusing(Registry):
        def set(self, name, command):
            return False

    logs: list[str] = []
    assert keeper(registry=Refusing(), logs=logs).register("Ubuntu-24.04") is False
    assert any("could not register" in line for line in logs)


# ── the supervisor ─────────────────────────────────────────────────────────


def test_the_supervisor_query_filters_by_process_name():
    """Without the filter, the PowerShell running the query matches itself —
    so a supervisor always looks present and none is ever started."""
    runner = FakeRunner()
    keeper(runner).supervisor_running()
    script = " ".join(runner.calls[0])
    assert "pythonw.exe" in script
    assert "Win32_Process" in script


def test_the_supervisor_is_found_by_command_line_not_a_pid_file():
    """A pid file goes stale across a crash and reports a dead supervisor."""
    runner = FakeRunner().out("Win32_Process", "4242\n")
    assert keeper(runner).supervisor_running() is True


def test_starting_the_supervisor_detaches_it():
    runner = FakeRunner().out("Win32_Process", "")
    assert keeper(runner).start_supervisor("Ubuntu-24.04") is True
    assert runner.spawned, "the supervisor must outlive the bosun run"


def test_an_already_running_supervisor_is_not_started_twice():
    runner = FakeRunner().out("Win32_Process", "4242\n")
    assert keeper(runner).start_supervisor("Ubuntu-24.04") is True
    assert not runner.spawned


def test_the_supervisor_probe_is_read_only():
    runner = FakeRunner()
    keeper(runner).supervisor_running()
    assert runner.marked_read_only("Win32_Process")


# ── enable / disable / describe ────────────────────────────────────────────


def test_enable_warns_when_dbus_launch_is_missing():
    """Without it the endpoint dies a minute later, so saying nothing is worse."""
    runner = healthy_machine().on("command -v dbus-launch", Result(1))
    logs: list[str] = []
    keeper(runner, logs=logs).enable(Wsl(runner, "Ubuntu-24.04"), "Ubuntu-24.04")
    assert any("dbus-launch is missing" in line for line in logs)
    assert not runner.ran("dbus-launch true")


def test_disable_stops_the_supervisor_before_releasing():
    """The other order lets the supervisor re-arm within the poll interval,
    so the command looks like it did nothing."""
    runner = FakeRunner().out("Win32_Process", "4242\n")
    keep = keeper(runner, registry=Registry({"bosun-keepalive": "x"}))
    keep.disable(Wsl(runner, "Ubuntu-24.04"), "Ubuntu-24.04")

    order = runner.displays
    stop = next(i for i, d in enumerate(order) if "Stop-Process" in d)
    release = next(i for i, d in enumerate(order) if "pkill" in d)
    assert stop < release


def test_describe_reports_each_part_separately():
    runner = FakeRunner().out("Win32_Process", "")
    text = keeper(runner, registry=Registry()).describe(Wsl(runner, "Ubuntu-24.04"), True)
    assert "NOT supervised" in text
    assert "NOT re-armed at logon" in text


def test_describe_notices_a_stopped_distro():
    runner = FakeRunner()
    assert "distro stopped" in keeper(runner).describe(Wsl(runner, "Ubuntu-24.04"), False)


# ── wiring ─────────────────────────────────────────────────────────────────


def test_up_enables_the_keepalive(monkeypatch):
    monkeypatch.setattr("bosun.client.have", lambda _n: True)
    runner = healthy_machine()
    flows.up(runner, resolve(), lambda _: None, prompt=False)
    assert runner.ran("dbus-launch"), "up must leave the endpoint holding"


def test_keepalive_can_be_switched_off_in_config(monkeypatch):
    monkeypatch.setattr("bosun.client.have", lambda _n: True)
    runner = healthy_machine()
    cfg = resolve(overrides={"keepalive": {"enabled": False}})
    flows.up(runner, cfg, lambda _: None, prompt=False)
    assert not runner.ran("dbus-launch")


def test_the_keepalive_flow_reports_status():
    runner = healthy_machine()
    logs: list[str] = []
    assert flows.keepalive(runner, resolve(), logs.append, "status") == 0
    assert any("keep-alive:" in line for line in logs)


def test_the_keepalive_flow_needs_a_distro():
    runner = FakeRunner().out("wsl.exe -l -q", "")
    logs: list[str] = []
    assert flows.keepalive(runner, resolve(), logs.append, "status") == 1


# ── the .wslconfig setting (current WSL) ───────────────────────────────────

WSL_3 = "WSL version: 3.0.5.0\nKernel version: 6.6.87.2-1\n"
WSL_2_1 = "WSL version: 2.1.5.0\nKernel version: 5.15.146.1-2\n"


def modern(runner=None):
    return (runner or FakeRunner()).out("wsl.exe --version", WSL_3)


def test_version_is_parsed_from_localised_output():
    from bosun.keepalive import wsl_version

    runner = FakeRunner().out("--version", "WSL-versjon: 3.0.5.0\nKjerneversjon: 6.6\n")
    assert wsl_version(runner) == (3, 0, 5)


def test_unknown_version_falls_back_to_dbus():
    from bosun.keepalive import idle_setting_supported

    assert not idle_setting_supported(FakeRunner().fail("--version"))
    assert not idle_setting_supported(FakeRunner().out("--version", WSL_2_1))
    assert idle_setting_supported(modern())


def test_enable_writes_the_setting_and_nothing_else(tmp_path):
    runner = modern()
    keep = KeepAlive(runner, [].append, Registry(), home=tmp_path)
    assert keep.enable(Wsl(runner, "Ubuntu-26.04"), "Ubuntu-26.04") is True

    text = (tmp_path / ".wslconfig").read_text(encoding="utf-8")
    assert "[general]" in text and "instanceIdleTimeout=-1" in text
    assert not runner.ran("dbus-launch")
    assert not runner.spawned, "no supervisor when the setting does the job"


def test_enable_is_idempotent(tmp_path):
    runner = modern()
    keep = KeepAlive(runner, [].append, Registry(), home=tmp_path)
    keep.enable(Wsl(runner, "Ubuntu-26.04"), "Ubuntu-26.04")
    assert keep.enable(Wsl(runner, "Ubuntu-26.04"), "Ubuntu-26.04") is False


def test_enable_preserves_other_wslconfig_settings(tmp_path):
    original = "# mine\n[wsl2]\nmemory=8GB\ndnsTunneling=true\n"
    (tmp_path / ".wslconfig").write_text(original, encoding="utf-8")
    runner = modern()
    KeepAlive(runner, [].append, Registry(), home=tmp_path).enable(
        Wsl(runner, "Ubuntu-26.04"), "Ubuntu-26.04"
    )
    text = (tmp_path / ".wslconfig").read_text(encoding="utf-8")
    assert text.startswith(original)
    assert text.endswith("[general]\ninstanceIdleTimeout=-1\n")


def test_enable_retires_the_old_supervisor(tmp_path):
    runner = modern().out("Win32_Process", "4242\n")
    registry = Registry({"bosun-keepalive": "x"})
    KeepAlive(runner, [].append, registry, home=tmp_path).enable(
        Wsl(runner, "Ubuntu-26.04"), "Ubuntu-26.04"
    )
    assert runner.ran("Stop-Process")
    assert "bosun-keepalive" not in registry.values


def test_disable_removes_only_the_setting(tmp_path):
    (tmp_path / ".wslconfig").write_text(
        "[wsl2]\nmemory=8GB\n[general]\ninstanceIdleTimeout=-1\n", encoding="utf-8"
    )
    runner = modern()
    KeepAlive(runner, [].append, Registry(), home=tmp_path).disable(None, None)
    text = (tmp_path / ".wslconfig").read_text(encoding="utf-8")
    assert "instanceIdleTimeout" not in text
    assert "memory=8GB" in text


def test_describe_reports_the_setting(tmp_path):
    runner = modern()
    keep = KeepAlive(runner, [].append, Registry(), home=tmp_path)
    assert "NOT held" in keep.describe(None, True)
    keep.enable(Wsl(runner, "Ubuntu-26.04"), "Ubuntu-26.04")
    assert "held by .wslconfig" in keep.describe(None, True)


def test_up_writes_the_setting_before_restarting_wsl(monkeypatch, tmp_path):
    """Read at VM start, so it has to share up's WSL restart to take effect."""
    monkeypatch.setattr("bosun.client.have", lambda _n: True)
    runner = modern(healthy_machine())
    flows.up(runner, resolve(), lambda _: None, prompt=False, home=tmp_path)
    assert "instanceIdleTimeout=-1" in (tmp_path / ".wslconfig").read_text(encoding="utf-8")
    assert runner.ran("--shutdown")
    assert not runner.ran("dbus-launch")


def test_the_log_is_rotated_rather_than_growing(tmp_path, monkeypatch):
    log = tmp_path / "keepalive.log"
    log.write_text("x" * (65 * 1024), encoding="utf-8")
    monkeypatch.setattr("bosun.keepalive.log_path", lambda: log)

    keeper().note("after rotation")

    assert log.read_text(encoding="utf-8").count("after rotation") == 1
    assert log.stat().st_size < 1024


def test_a_log_that_cannot_be_written_does_not_stop_the_supervisor(monkeypatch):
    monkeypatch.setattr(
        "bosun.keepalive.log_path", lambda: __import__("pathlib").Path("/nope/nope/x.log")
    )
    keeper().note("this must not raise")
