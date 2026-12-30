"""--dry-run must not change the machine.

Regression tests for a bug found by running `bosun up --dry-run` against a live
distro: DryRunRunner inferred read-vs-write from the command string, and
`bash -lc` contains `-l`, which was on the read-only hint list. So every command
sent into WSL looked like a read unless it happened to also contain one of a few
write keywords — and `systemctl restart docker` did not, so the dry run
restarted the service. Neither did `docker system prune -af`.

Callers now declare `read_only` explicitly and the default is "this writes", so
an unmarked command is skipped rather than executed. These tests pin the
dangerous commands specifically, plus the general rule.
"""

from __future__ import annotations

import contextlib

import pytest

from bosun import flows, provision, vhdx
from bosun.config import resolve
from bosun.engines import DOCKER
from bosun.exec import BosunError, DryRunRunner, Result, Wsl, command_line
from bosun.keepalive import LAUNCHER_NAME, KeepAlive
from fakes import FakeRunner, healthy_machine


@pytest.fixture(autouse=True)
def host_cli_present(monkeypatch):
    monkeypatch.setattr("bosun.client.have", lambda _name: True)


def dry(inner=None):
    return DryRunRunner(inner or FakeRunner())


# ── the specific commands that escaped before ──────────────────────────────

DANGEROUS = [
    "systemctl restart docker",
    "systemctl enable docker",
    "systemctl stop unattended-upgrades.service",
    "docker system prune -af",
    "apt-get -y purge docker.io",
    "usermod -aG docker dev",
    "fstrim -av",
    "dpkg --configure -a",
    "rm -rf /etc/docker",
]


@pytest.mark.parametrize("script", DANGEROUS)
def test_mutating_shell_commands_are_skipped(script):
    inner = FakeRunner()
    Wsl(dry(inner), "Ubuntu-24.04").sh(script, user="root")
    assert inner.calls == [], f"dry run executed: {script}"


@pytest.mark.parametrize(
    "cmd",
    [
        ["wsl.exe", "--shutdown"],
        ["wsl.exe", "--unregister", "Ubuntu-24.04"],
        ["diskpart"],
        ["docker", "context", "create", "bosun", "--docker", "host=tcp://127.0.0.1:2375"],
        ["docker", "context", "rm", "-f", "bosun"],
        ["pixi", "global", "install", "docker-cli"],
    ],
)
def test_mutating_host_commands_are_skipped(cmd):
    inner = FakeRunner()
    dry(inner).run(cmd)
    assert inner.calls == [], f"dry run executed: {' '.join(cmd)}"


def test_bash_lc_alone_does_not_make_a_command_a_read():
    """`bash -lc` contains `-l`, which is what broke the old inference."""
    inner = FakeRunner()
    Wsl(dry(inner), "Ubuntu-24.04").sh("anything at all", user="root")
    assert inner.calls == []


def test_writing_a_file_is_skipped():
    inner = FakeRunner()
    Wsl(dry(inner), "Ubuntu-24.04").write_file("/etc/docker/daemon.json", "{}")
    assert inner.calls == []


# ── declared reads still execute, so a dry run reports real state ──────────


def test_declared_reads_execute():
    inner = FakeRunner().out("whoami", "dev\n")
    assert Wsl(dry(inner), "Ubuntu-24.04").sh("whoami", read_only=True).out == "dev"
    assert inner.calls


def test_probes_execute():
    inner = FakeRunner().out("wsl.exe -l -q", "Ubuntu-24.04\n")
    assert dry(inner).run(["wsl.exe", "-l", "-q"], read_only=True).out == "Ubuntu-24.04"


def test_ok_is_read_only_by_default():
    """A probe answered by a synthetic success sends the run down a false branch."""
    inner = FakeRunner().on("command -v docker", Result(1))
    assert Wsl(dry(inner), "Ubuntu-24.04").ok("command -v docker") is False
    assert inner.calls


def test_read_file_executes():
    inner = FakeRunner().out("cat /etc/wsl.conf", "[boot]\nsystemd=true\n")
    assert "systemd=true" in Wsl(dry(inner), "Ubuntu-24.04").read_file("/etc/wsl.conf")


# ── whole flows ────────────────────────────────────────────────────────────


def test_up_changes_nothing_under_dry_run():
    inner = healthy_machine()
    flows.up(dry(inner), resolve(), lambda _: None, prompt=False)
    for joined in inner.displays:
        for forbidden in (
            "apt-get",
            "systemctl restart",
            "systemctl enable",
            "usermod",
            "--shutdown",
            "context create",
            "install -o",
        ):
            assert forbidden not in joined, f"dry run executed: {joined}"


@pytest.mark.parametrize("in_group", [True, False], ids=["restart", "group-restart"])
def test_dry_up_neither_waits_for_nor_fails_on_what_it_did_not_start(monkeypatch, in_group):
    """The engine is down and the endpoint closed, and both restarts are only printed."""
    unreachable(monkeypatch)
    inner = healthy_machine(in_group=in_group).fail("docker info")
    runner = dry(inner)
    logs: list[str] = []

    assert flows.up(runner, resolve(), logs.append, prompt=False) == 0

    assert "Done." in logs
    assert inner.count("docker info") == 1, "only the probe that decides on the restart"
    assert provision.time.monotonic() == (0 if in_group else 3), "3s is the WSL restart's own"
    assert runner.skipped
    assert all(inner.read_flags)


def test_dry_restart_does_not_wait_for_a_stray_daemon_it_left_running():
    inner = FakeRunner().out("pgrep -x dockerd", "738\n")
    logs: list[str] = []
    provision.restart_engine(Wsl(dry(inner), "Ubuntu-24.04"), DOCKER, logs.append)
    assert provision.time.monotonic() == 0
    assert not any("SIGKILL" in line for line in logs)


def test_shrink_changes_nothing_under_dry_run():
    """The destructive one: prune and diskpart both ran for real before."""
    inner = healthy_machine()
    runner = dry(inner)
    # diskpart is skipped under dry run, so the compaction check reports failure.
    # That is the correct outcome here; what matters is what never ran.
    with contextlib.suppress(BosunError):
        flows.shrink(runner, resolve(overrides={"vhdx": {"path": __file__}}), lambda _: None)
    for joined in inner.displays:
        assert "prune" not in joined
        assert "diskpart" not in joined
        assert "fstrim" not in joined


def test_down_does_not_unregister_under_dry_run():
    inner = healthy_machine()
    runner = dry(inner)
    cfg = resolve(overrides={"distro": {"name": "Ubuntu-24.04"}})
    flows.down(runner, cfg, lambda _: None, lambda _: True, assume_yes=True)
    assert any("--unregister" in cmd for cmd in runner.skipped)
    assert not inner.ran("--unregister")


def test_skipped_commands_are_recorded():
    runner = dry()
    runner.run(["wsl.exe", "--shutdown"])
    assert runner.skipped == [["wsl.exe", "--shutdown"]]


# ── the marking itself ─────────────────────────────────────────────────────


def test_diagnose_marks_every_probe_read_only():
    """`bosun status` must work under --dry-run, so all of it must be declared."""
    from bosun import diagnose

    runner = healthy_machine()
    diagnose.run_checks(runner, resolve(), DOCKER)
    assert all(runner.read_flags), "a status check was not marked read_only"


def test_engine_probes_are_marked_read_only():
    runner = healthy_machine()
    wsl = Wsl(runner, "Ubuntu-24.04")
    provision.engine_present(wsl, DOCKER)
    provision.service_unit_present(wsl, DOCKER)
    assert all(runner.read_flags)


def test_apt_is_never_marked_read_only():
    runner = FakeRunner()
    wsl = Wsl(runner, "Ubuntu-24.04")
    provision.run_apt(wsl, "apt-get update", lambda _: None)
    assert not any(runner.read_flags)


def test_vhdx_cleanup_is_never_marked_read_only():
    runner = FakeRunner()
    wsl = Wsl(runner, "Ubuntu-24.04")
    vhdx.reclaim_inside(wsl, DOCKER, lambda _: None)
    prune = [f for d, f in zip(runner.displays, runner.read_flags, strict=False) if "prune" in d]
    assert not any(prune)


# ── the keep-alive ─────────────────────────────────────────────────────────
#
# It writes a file and registry values directly, not through a subprocess, so
# DryRunRunner cannot intercept those: asserting on commands alone misses them.

SETTING_WSL = "WSL version: 3.0.5.0\n"
DBUS_WSL = "WSL version: 2.1.5.0\n"
BOTH_PATHS = pytest.mark.parametrize("version", [SETTING_WSL, DBUS_WSL], ids=["setting", "dbus"])

WITHOUT_SETTING = b"# mine\r\n[wsl2]\r\nmemory=8GB\r\n"
WITH_SETTING = WITHOUT_SETTING + b"[general]\r\ninstanceIdleTimeout=-1\r\n"


class Host:
    """One machine's keep-alive state, and a dry run of a flow against it."""

    def __init__(self, monkeypatch, home, version, *, active, wslconfig=None):
        self.home = home
        self.wslconfig = home / ".wslconfig"
        if wslconfig is not None:
            self.wslconfig.write_bytes(wslconfig)

        self.values = {LAUNCHER_NAME: "old command"} if active else {}
        self.registry_writes: list[str] = []
        host = self

        class RunKey:
            def get(self, name):
                return host.values.get(name)

            def set(self, name, command):
                host.registry_writes.append(f"set {name}")
                return True

            def delete(self, name):
                host.registry_writes.append(f"delete {name}")
                return True

        monkeypatch.setattr("bosun.keepalive.WindowsRunKey", RunKey)
        monkeypatch.setattr("bosun.keepalive.pathlib.Path.home", lambda: home)
        monkeypatch.setenv("LOCALAPPDATA", str(home))

        self.inner = healthy_machine().out("wsl.exe --version", version)
        self.inner.out("Win32_Process", "4242\n" if active else "")
        self.inner.on("pgrep -f 'dbus-daemon", Result(0 if active else 1))
        self.before = self.state()
        self.logs: list[str] = []

    def state(self):
        files = {p.name: p.read_bytes() for p in self.home.iterdir() if p.is_file()}
        return files, dict(self.values)

    def up(self):
        flows.up(dry(self.inner), resolve(), self.logs.append, prompt=False, home=self.home)

    def keepalive(self, action):
        flows.keepalive(dry(self.inner), resolve(), self.logs.append, action)

    def would(self, text):
        return [line for line in self.logs if line.startswith("[dry-run] would") and text in line]

    def assert_untouched(self):
        assert self.state() == self.before
        assert self.registry_writes == []
        assert self.inner.spawned == []
        for forbidden in ("Stop-Process", "dbus-launch true", "pkill", "--shutdown"):
            assert not self.inner.ran(forbidden), f"dry run executed: {forbidden}"
        assert all(self.inner.read_flags)

        for line in self.logs:
            if line.startswith("[dry-run]"):
                continue
            for claim in (
                "set [general]",
                "removed",
                "registered: ",
                "stopped",
                "armed the",
                "keep-alive armed",
                "released",
                "takes effect",
                "idle the distro out",
            ):
                assert claim not in line, f"claims a change that was not made: {line}"


@pytest.fixture
def home(tmp_path):
    path = tmp_path / "home"
    path.mkdir()
    return path


@BOTH_PATHS
@pytest.mark.parametrize("active", [False, True], ids=["inactive", "active"])
@pytest.mark.parametrize(
    "wslconfig", [None, WITHOUT_SETTING, WITH_SETTING], ids=["no-file", "unset", "set"]
)
@pytest.mark.parametrize("command", ["up", "on", "off"])
def test_keepalive_is_untouched_under_dry_run(
    monkeypatch, home, version, active, wslconfig, command
):
    host = Host(monkeypatch, home, version, active=active, wslconfig=wslconfig)
    if command == "up":
        host.up()
    else:
        host.keepalive(command)
    host.assert_untouched()


@pytest.mark.parametrize("wslconfig", [None, WITHOUT_SETTING], ids=["no-file", "unset"])
def test_dry_up_shows_the_setting_once_and_the_restart_it_causes(
    monkeypatch, home, capsys, wslconfig
):
    host = Host(monkeypatch, home, SETTING_WSL, active=False, wslconfig=wslconfig)
    host.up()
    assert len(host.would("set [general] instanceIdleTimeout=-1")) == 1
    assert "[dry-run] wsl.exe --shutdown" in capsys.readouterr().out
    assert not any("already set" in line for line in host.logs)


def test_dry_up_shows_no_restart_when_the_setting_is_there(monkeypatch, home, capsys):
    host = Host(monkeypatch, home, SETTING_WSL, active=False, wslconfig=WITH_SETTING)
    host.up()
    assert not host.would("")
    assert "--shutdown" not in capsys.readouterr().out


def test_dry_on_shows_the_setting_and_the_retired_supervisor(monkeypatch, home):
    host = Host(monkeypatch, home, SETTING_WSL, active=True)
    host.keepalive("on")
    assert len(host.would("")) == 4
    for text in ("set [general]", "stop the", "remove the logon item", "release the distro"):
        assert host.would(text), text


@pytest.mark.parametrize("command", ["up", "on"])
def test_dry_enable_shows_what_the_dbus_path_would_start(monkeypatch, home, command):
    host = Host(monkeypatch, home, DBUS_WSL, active=False)
    if command == "up":
        host.up()
    else:
        host.keepalive("on")
    assert len(host.would("")) == 3
    assert not any("supervisor running" in line for line in host.logs)
    for text in ("arm the", "register the logon item", "start the"):
        assert host.would(text), text


def test_dry_up_assumes_the_dbus_package_it_would_have_installed(monkeypatch, home):
    """The install is skipped, so probing again would only find it missing."""
    host = Host(monkeypatch, home, DBUS_WSL, active=False)
    host.inner.on("command -v dbus-launch", Result(1))
    host.up()
    assert not any("dbus-launch is missing" in line for line in host.logs)
    assert host.would("arm the")


def test_dry_on_reports_an_active_dbus_keepalive_as_it_is(monkeypatch, home):
    host = Host(monkeypatch, home, DBUS_WSL, active=True)
    host.values[LAUNCHER_NAME] = command_line(
        KeepAlive(host.inner, host.logs.append).supervisor_command("Ubuntu-24.04")
    )
    host.keepalive("on")
    assert not host.would("")


@BOTH_PATHS
def test_dry_off_shows_what_it_would_undo(monkeypatch, home, version):
    host = Host(monkeypatch, home, version, active=True, wslconfig=WITH_SETTING)
    host.keepalive("off")
    for text in ("stop the", "remove the logon item", "release the distro"):
        assert len(host.would(text)) == 1, text
    assert len(host.would("remove [general]")) == (1 if version == SETTING_WSL else 0)


@BOTH_PATHS
def test_dry_off_shows_nothing_when_there_is_nothing_to_undo(monkeypatch, home, version):
    host = Host(monkeypatch, home, version, active=False)
    host.keepalive("off")
    assert not host.would("")


def test_dry_supervise_neither_loops_nor_writes_its_log(monkeypatch, home):
    host = Host(monkeypatch, home, DBUS_WSL, active=False)
    # Without the guard the loop polls forever; fail on the first wait instead.
    monkeypatch.setattr("bosun.keepalive.time.sleep", lambda _s: pytest.fail("supervising"))
    host.keepalive("supervise")
    assert host.would("supervise")
    host.assert_untouched()


def test_stopping_the_supervisor_is_not_marked_read_only():
    runner = FakeRunner().out("Win32_Process", "4242\n")
    assert KeepAlive(runner, lambda _: None).stop_supervisor() is True
    stops = [
        flag
        for shown, flag in zip(runner.displays, runner.read_flags, strict=True)
        if "Stop-Process" in shown
    ]
    assert stops == [False]


# ── the Windows side of the endpoint ───────────────────────────────────────
#
# Found on a live machine: the engine was listening inside the distro, `ss`
# confirmed it, and Windows still got connection refused. WSL relays Windows
# localhost into the distro, and the relay misses a listener that came up while
# the distro was still booting — which is exactly what systemd does at boot.
# A check run inside the distro reports healthy for a setup that does not work.


def unreachable(monkeypatch):
    def boom(*_a, **_k):
        raise OSError("connection refused")

    monkeypatch.setattr("bosun.client.socket.create_connection", boom)


def test_reachability_is_measured_from_windows(monkeypatch):
    from bosun import client

    assert client.endpoint_reachable(resolve()) is True
    unreachable(monkeypatch)
    assert client.endpoint_reachable(resolve()) is False


@pytest.mark.parametrize(
    ("host", "dialled"), [("0.0.0.0", "127.0.0.1"), ("::", "127.0.0.1"), ("[::1]", "::1")]
)
def test_the_checks_dial_an_address_a_client_can_connect_to(monkeypatch, host, dialled):
    from bosun import diagnose

    seen = []

    def refuse(address, **_kwargs):
        seen.append(address)
        raise OSError

    monkeypatch.setattr("bosun.client.socket.create_connection", refuse)
    runner = healthy_machine()
    cfg = resolve(overrides={"engine": {"expose": "tls", "host": host}})
    diagnose.run_checks(runner, cfg, DOCKER)
    assert seen == [(dialled, 2376)]
    assert runner.ran(f"/dev/tcp/{dialled}/2376")


def test_unix_mode_has_nothing_to_reach(monkeypatch):
    from bosun import client

    unreachable(monkeypatch)
    cfg = resolve(overrides={"engine": {"expose": "unix"}})
    assert client.endpoint_reachable(cfg) is True


def test_status_fails_when_windows_cannot_reach_the_engine(monkeypatch):
    """The check that used to pass while docker was unusable from Windows."""
    from bosun import diagnose

    unreachable(monkeypatch)
    checks = diagnose.run_checks(healthy_machine(), resolve(), DOCKER)
    failed = [c.name for c in checks if c.required and not c.ok]

    assert "endpoint reachable from Windows" in failed
    assert not diagnose.healthy(checks)


def test_up_restarts_the_engine_when_windows_cannot_reach_it(monkeypatch):
    """Restarting once the distro is fully up is what makes the relay notice."""
    unreachable(monkeypatch)
    runner = healthy_machine()
    logs: list[str] = []

    flows.up(runner, resolve(), logs.append, prompt=False)

    assert runner.ran("systemctl restart docker")
    assert any("not reachable from Windows" in line for line in logs)
    assert any("warning" in line for line in logs), "must not claim success when it failed"
