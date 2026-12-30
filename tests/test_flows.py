"""End-to-end flows against a scripted machine.

These are the tests that would have caught the ordering bugs: that wsl.conf is
written before systemd is required, that a group change forces a restart, and
that a healthy machine is left completely alone on a second run.
"""

from __future__ import annotations

import contextlib

import pytest

from bosun import flows, provision
from bosun.config import resolve
from bosun.engines import UnsupportedEngine
from bosun.exec import ABSENT, BosunError, Result
from fakes import FakeRunner, healthy_machine


@pytest.fixture(autouse=True)
def host_cli_present(monkeypatch):
    """Pin the host-PATH probe so these tests do not depend on the dev box."""
    monkeypatch.setattr("bosun.client.have", lambda _name: True)


def log_to(sink: list[str]):
    return sink.append


def test_up_succeeds_on_a_healthy_machine():
    runner = healthy_machine()
    out: list[str] = []
    assert flows.up(runner, resolve(), log_to(out), prompt=False) == 0
    assert "Done." in out


def test_up_is_idempotent_on_a_provisioned_machine():
    """The whole point of re-runnability: no writes, no restarts, no downtime."""
    runner = healthy_machine()
    # daemon.json already says exactly what bosun wants.
    from bosun import daemonjson
    from bosun.engines import DOCKER

    runner.out("cat /etc/docker/daemon.json", daemonjson.render("", resolve(), DOCKER))
    runner.out(
        "cat /etc/systemd/system/docker.service.d/bosun.conf", daemonjson.systemd_override(DOCKER)
    )

    flows.up(runner, resolve(), lambda _: None, prompt=False)

    assert not runner.ran("systemctl restart docker")
    assert not runner.ran("wsl.exe --shutdown")
    assert not runner.ran("apt-get")


def test_up_stops_at_a_broken_daemon_json_before_writing_anything():
    """Even where earlier steps have work to do: wsl.conf, and a WSL restart."""
    runner = healthy_machine(in_group=False)
    runner.out("cat /etc/wsl.conf", "")
    runner.out("cat /etc/docker/daemon.json", '{"debug": true,}')
    with pytest.raises(BosunError, match=r"/etc/docker/daemon\.json.*line 1 column"):
        flows.up(runner, resolve(), lambda _: None, prompt=False)
    assert not runner.ran("write ")
    assert not runner.ran("usermod")
    assert not runner.ran("wsl.exe --shutdown")


@pytest.mark.parametrize(
    "answer", [Result(ABSENT, "", "timed out", timed_out=True), Result(4294967295), Result(1)]
)
def test_up_stops_when_it_cannot_tell_whether_there_is_a_daemon_json(answer):
    runner = healthy_machine(in_group=False).out("cat /etc/wsl.conf", "")
    runner.on("/etc/docker/daemon.json", answer)
    with pytest.raises(BosunError, match=r"could not find out whether /etc/docker/daemon\.json"):
        flows.up(runner, resolve(), lambda _: None, prompt=False)
    assert all(runner.read_flags), "something was changed"


def test_up_restarts_wsl_when_group_membership_changes():
    """Group membership is only read at login, so the restart is mandatory."""
    runner = healthy_machine(in_group=False)
    flows.up(runner, resolve(), lambda _: None, prompt=False)
    assert runner.ran("usermod -aG docker")
    assert runner.ran("wsl.exe --shutdown")


def test_up_fails_clearly_when_systemd_never_comes_up():
    runner = healthy_machine(systemd=False)
    with pytest.raises(BosunError, match="systemd"):
        flows.up(runner, resolve(), lambda _: None, prompt=False)


def test_up_skips_systemd_requirement_when_disabled():
    runner = healthy_machine(systemd=False)
    cfg = resolve(overrides={"distro": {"systemd": False}})
    # Still fails later for other reasons on a non-systemd box, but not on the
    # systemd precondition — which is what this asserts.
    try:
        flows.up(runner, cfg, lambda _: None, prompt=False)
    except BosunError as exc:
        assert "systemd is enabled" not in str(exc)


def test_up_installs_the_engine_when_absent():
    runner = healthy_machine()
    runner.on("command -v docker", Result(ABSENT))
    runner.on("list-unit-files", Result(ABSENT))
    # The engine never appears on PATH in this fake, so the run ends in the
    # honest failure rather than a false success — what matters is that it
    # tried to install before giving up.
    with pytest.raises(BosunError, match="not on PATH"):
        flows.up(runner, resolve(), lambda _: None, prompt=False)
    assert runner.ran("apt-get")


def test_engine_install_falls_back_to_the_upstream_repo():
    """Distro packages are tried first; the vendor repo is the fallback."""
    runner = healthy_machine()
    runner.on("command -v docker", Result(ABSENT))
    runner.on("list-unit-files", Result(ABSENT))
    with pytest.raises(BosunError):
        flows.up(runner, resolve(), lambda _: None, prompt=False)
    assert runner.ran("download.docker.com")
    assert runner.ran("apt-get -y purge docker.io")


def test_up_rejects_an_unimplemented_engine_before_touching_anything():
    """Refusing up front beats half-provisioning a machine."""
    runner = FakeRunner()
    with pytest.raises(UnsupportedEngine, match="not implemented"):
        flows.up(runner, resolve(overrides={"engine": {"name": "podman"}}), lambda _: None)
    assert runner.calls == []


def test_unix_mode_creates_no_context():
    runner = healthy_machine()
    cfg = resolve(overrides={"engine": {"expose": "unix"}})
    flows.up(runner, cfg, lambda _: None, prompt=False)
    assert not runner.ran("context create")


def test_up_reports_the_endpoint_and_context():
    runner = healthy_machine()
    out: list[str] = []
    flows.up(runner, resolve(), log_to(out), prompt=False)
    joined = "\n".join(out)
    assert "tcp://127.0.0.1:2375" in joined
    assert "bosun" in joined


def test_up_carries_on_when_the_client_config_is_unusable(tmp_path, monkeypatch):
    monkeypatch.setattr("bosun.client.find_program", lambda name: f"/opt/bin/{name}")
    config = tmp_path / ".docker" / "config.json"
    config.parent.mkdir()
    config.write_bytes(b"{ not json")
    runner = healthy_machine().out("docker-cli-plugin-metadata", '{"SchemaVersion": "0.1.0"}')
    out: list[str] = []

    assert flows.up(runner, resolve(), log_to(out), prompt=False, home=tmp_path) == 0

    assert "Done." in out
    assert any("warning" in line and str(config) in line for line in out)
    assert config.read_bytes() == b"{ not json"


# ── up: the engine or its endpoint does not answer ─────────────────────────


SILENT = Result(1, "", "Cannot connect to the Docker daemon")


def engine_machine(*, answers=True, after_restart=True, after_shutdown=True, **kwargs):
    """A healthy machine whose engine starts or stops answering at a restart."""
    state = {"up": answers}

    def becomes(value):
        def change(_joined):
            state["up"] = value
            return Result(0)

        return change

    runner = healthy_machine(**kwargs)
    runner.on("docker info", lambda _: Result(0) if state["up"] else SILENT)
    runner.on("systemctl restart docker", becomes(after_restart))
    runner.on("wsl.exe --shutdown", becomes(after_shutdown))
    return runner.out("journalctl -u docker", "dockerd: made-up reason\n")


def endpoint(monkeypatch, *answers, takes=0):
    """Script the Windows-side connects; the last answer repeats. Returns the attempts.

    Each connect takes ``takes`` seconds of the virtual clock.
    """
    attempts = []

    def connect(address, **_kwargs):
        attempts.append(address)
        provision.time.sleep(takes)
        if not answers[min(len(attempts), len(answers)) - 1]:
            raise OSError("connection refused")
        return contextlib.nullcontext()

    monkeypatch.setattr("bosun.client.socket.create_connection", connect)
    return attempts


def assert_silent_engine_error(error, out):
    message = str(error.value)
    assert "docker is not responding: waited 60s for docker.service" in message
    assert "dockerd: made-up reason" in message
    assert "Done." not in out


def test_up_fails_when_the_engine_stays_silent_after_its_restart():
    runner = engine_machine(answers=False, after_restart=False)
    out: list[str] = []
    with pytest.raises(BosunError) as error:
        flows.up(runner, resolve(), out.append, prompt=False)
    assert_silent_engine_error(error, out)
    assert runner.count("systemctl restart docker") == 1


def test_up_restarts_an_engine_that_is_silent_after_the_group_restart():
    runner = engine_machine(after_shutdown=False, in_group=False)
    out: list[str] = []
    assert flows.up(runner, resolve(), out.append, prompt=False) == 0
    assert runner.count("systemctl restart docker") == 1
    assert "Done." in out


def test_up_fails_when_the_engine_is_silent_after_the_group_restart_and_its_own():
    runner = engine_machine(after_shutdown=False, after_restart=False, in_group=False)
    out: list[str] = []
    with pytest.raises(BosunError) as error:
        flows.up(runner, resolve(), out.append, prompt=False)
    assert "docker is responding" in out, "it answered before the WSL restart"
    assert_silent_engine_error(error, out)
    assert runner.count("systemctl restart docker") == 1


def test_up_succeeds_when_the_restart_brings_the_engine_back():
    runner = engine_machine(answers=False)
    out: list[str] = []
    assert flows.up(runner, resolve(), out.append, prompt=False) == 0
    assert runner.count("systemctl restart docker") == 1
    assert "Done." in out
    assert not any("not responding" in line for line in out), "the first probe only decides"


@pytest.mark.parametrize("takes", [0, 5], ids=["refused", "timing-out"])
def test_up_finishes_its_steps_but_fails_when_the_endpoint_stays_closed(monkeypatch, takes):
    attempts = endpoint(monkeypatch, False, takes=takes)
    runner = engine_machine().out("context ls", "default\n")
    runner.on("command -v kubectl", Result(1)).out("dl.k8s.io", "v1.31.4\n")
    cfg = resolve(overrides={"kubernetes": {"enabled": True}})
    out: list[str] = []

    assert flows.up(runner, cfg, out.append, prompt=False) == 1

    assert len(attempts) > 2
    # The first check, then 15s of polling that one last pause and try can overrun.
    assert 15 <= provision.time.monotonic() <= takes + 15 + 1 + takes
    assert runner.count("systemctl restart docker") == 1
    assert runner.ran("context create bosun")
    assert runner.ran("pkgs.k8s.io")
    assert runner.ran("dbus-launch true")
    assert "Done." not in out
    assert "cannot reach tcp://127.0.0.1:2375" in out[-1]
    assert "wsl --shutdown" in out[-1]


@pytest.mark.parametrize("refused", [1, 5], ids=["at-once", "later"])
def test_up_succeeds_when_the_endpoint_opens_after_the_restart(monkeypatch, refused):
    attempts = endpoint(monkeypatch, *[False] * refused, True)
    runner = engine_machine()
    out: list[str] = []
    assert flows.up(runner, resolve(), out.append, prompt=False) == 0
    assert len(attempts) == refused + 1, "polling stops at the first success"
    assert runner.count("systemctl restart docker") == 1
    assert "Done." in out


def test_up_does_not_check_an_endpoint_in_unix_mode(monkeypatch):
    attempts = endpoint(monkeypatch, False)
    cfg = resolve(overrides={"engine": {"expose": "unix"}})
    assert flows.up(engine_machine(), cfg, lambda _: None, prompt=False) == 0
    assert attempts == []


def test_a_missing_host_cli_does_not_fail_up(monkeypatch):
    monkeypatch.setattr("bosun.client.have", lambda _name: False)
    out: list[str] = []
    assert flows.up(engine_machine(), resolve(), out.append, prompt=False) == 0
    assert any("cannot install docker" in line for line in out)
    assert "Done." in out


# ── down ───────────────────────────────────────────────────────────────────


def exact():
    """A config naming the distro healthy_machine() has, which down insists on."""
    return resolve(overrides={"distro": {"name": "Ubuntu-24.04"}})


def test_down_requires_confirmation():
    runner = healthy_machine()
    assert flows.down(runner, exact(), lambda _: None, lambda _: False) == 1
    assert not runner.ran("--unregister")


def test_down_unregisters_when_confirmed():
    runner = healthy_machine()
    assert flows.down(runner, exact(), lambda _: None, lambda _: True) == 0
    assert runner.ran("--unregister Ubuntu-24.04")


def test_down_skips_the_prompt_with_assume_yes():
    runner = healthy_machine()

    def never(_):
        raise AssertionError("should not have prompted")

    assert flows.down(runner, exact(), lambda _: None, never, assume_yes=True) == 0


def test_down_removes_the_stale_context():
    """A context pointing at a deleted distro breaks every later client command."""
    runner = healthy_machine()
    flows.down(runner, exact(), lambda _: None, lambda _: True, assume_yes=True)
    assert runner.ran("context rm")


def test_down_on_a_clean_machine_is_a_noop():
    runner = FakeRunner().out("wsl.exe -l -q", "")
    out: list[str] = []
    assert flows.down(runner, exact(), log_to(out), lambda _: True) == 0
    assert "nothing to do" in "\n".join(out)


@pytest.mark.parametrize("assume_yes", [True, False])
def test_down_leaves_a_merely_similar_distro_alone(assume_yes):
    """Adopting a near match is fine for reuse, never for deletion."""
    runner = healthy_machine("Ubuntu-22.04")
    out: list[str] = []

    def never(_):
        raise AssertionError("should not have prompted")

    assert flows.down(runner, exact(), log_to(out), never, assume_yes=assume_yes) != 0

    assert not runner.ran("--unregister")
    assert not runner.ran("--shutdown")
    assert not runner.ran("context")
    joined = "\n".join(out)
    assert "'Ubuntu-24.04'" in joined
    assert "--distro Ubuntu-22.04" in joined


def test_down_picks_the_exact_name_among_similar_ones():
    runner = healthy_machine().out("wsl.exe -l -q", "Ubuntu-22.04\nUbuntu-24.04\n")
    assert flows.down(runner, exact(), lambda _: None, lambda _: True) == 0
    assert runner.count("--unregister") == 1
    assert runner.ran("--unregister Ubuntu-24.04")


def test_down_reports_an_unregister_failure():
    runner = healthy_machine()
    runner.on("--unregister", Result(1, "", "access denied"))
    with pytest.raises(BosunError, match="access denied"):
        flows.down(runner, exact(), lambda _: None, lambda _: True, assume_yes=True)


# ── status ─────────────────────────────────────────────────────────────────


def test_status_passes_on_a_healthy_machine():
    runner = healthy_machine()
    assert flows.status(runner, resolve(), lambda _: None) == 0


def test_status_fails_and_names_the_first_problem():
    runner = healthy_machine()
    runner.out("systemctl is-active docker", "inactive\n")
    out: list[str] = []
    assert flows.status(runner, resolve(), log_to(out)) == 1
    assert "First failure" in "\n".join(out)


def test_status_changes_nothing():
    """A diagnostic that mutates the machine is not a diagnostic."""
    runner = healthy_machine()
    flows.status(runner, resolve(), lambda _: None)
    for joined in runner.displays:
        for forbidden in ("apt-get", "systemctl restart", "usermod", "--unregister", "--shutdown"):
            assert forbidden not in joined


def test_status_on_a_machine_with_no_distro():
    runner = FakeRunner().out("wsl.exe -l -q", "")
    assert flows.status(runner, resolve(), lambda _: None) == 1


# ── shrink ─────────────────────────────────────────────────────────────────


def test_shrink_clean_only_skips_the_compaction():
    runner = healthy_machine()
    assert flows.shrink(runner, resolve(), lambda _: None, clean_only=True) == 0
    assert runner.ran("fstrim")
    assert not runner.ran("diskpart")


def test_shrink_trims_before_compacting():
    """Compaction only reclaims blocks the filesystem has already released."""
    runner = healthy_machine()
    runner.out("diskpart", "DiskPart successfully compacted the virtual disk file")
    flows.shrink(runner, resolve(overrides={"vhdx": {"path": __file__}}), lambda _: None)
    # displays, not calls: Wsl.sh base64-encodes scripts on the way out.
    order = runner.displays
    assert next(i for i, c in enumerate(order) if "fstrim" in c) < next(
        i for i, c in enumerate(order) if "diskpart" in c
    )


def test_shrink_reports_a_diskpart_failure_that_exited_zero():
    """diskpart reports failures in stdout while still exiting 0."""
    runner = healthy_machine()
    runner.out("diskpart", "Virtual Disk Service error: The process cannot access the file")
    with pytest.raises(BosunError, match="Administrator"):
        flows.shrink(runner, resolve(overrides={"vhdx": {"path": __file__}}), lambda _: None)


def prunes(runner):
    return [shown for shown in runner.displays if "prune" in shown]


FULL_PRUNE = ["docker system prune -af"]
SAFE_PRUNE = ["docker image prune -f", "docker builder prune -f"]


@pytest.mark.parametrize("clean_only", [False, True])
@pytest.mark.parametrize(("prune_all", "expected"), [(False, SAFE_PRUNE), (True, FULL_PRUNE)])
def test_shrink_prunes_everything_only_when_asked(clean_only, prune_all, expected):
    """The full prune deletes stopped containers and tagged images."""
    runner = healthy_machine()
    runner.out("diskpart", "DiskPart successfully compacted the virtual disk file")
    logs: list[str] = []
    cfg = resolve(overrides={"vhdx": {"path": __file__}})

    assert flows.shrink(runner, cfg, logs.append, clean_only=clean_only, prune_all=prune_all) == 0

    assert prunes(runner) == expected
    assert runner.ran("diskpart") is not clean_only
    logged = next(line for line in logs if "pruning" in line)
    assert ("--prune-all" in logged) is not prune_all
    assert ("dangling" in logged) is not prune_all


def test_shrink_prunes_only_what_is_safe_by_default():
    runner = healthy_machine()
    flows.shrink(runner, resolve(), lambda _: None, clean_only=True)
    assert prunes(runner) == SAFE_PRUNE


@pytest.mark.parametrize(("prune_all", "expected"), [(False, SAFE_PRUNE), (True, FULL_PRUNE)])
def test_a_failed_prune_warns_and_the_shrink_goes_on(prune_all, expected):
    runner = healthy_machine().fail(" prune ", "cannot reach the daemon")
    runner.out("diskpart", "DiskPart successfully compacted the virtual disk file")
    logs: list[str] = []
    cfg = resolve(overrides={"vhdx": {"path": __file__}})

    assert flows.shrink(runner, cfg, logs.append, prune_all=prune_all) == 0

    warnings = [line for line in logs if line.startswith("warning:")]
    assert [w for w, cmd in zip(warnings, expected, strict=True) if cmd in w] == warnings
    assert all("cannot reach the daemon" in w for w in warnings)
    assert runner.ran("fstrim")
    assert runner.ran("diskpart")


def test_shrink_without_a_distro_fails_clearly():
    runner = FakeRunner().out("wsl.exe -l -q", "")
    with pytest.raises(BosunError, match="registered"):
        flows.shrink(runner, resolve(), lambda _: None)


# ── a listing that fails ───────────────────────────────────────────────────

TIMED_OUT = Result(124, "", "timed out after 20s", timed_out=True)


@pytest.fixture
def silent_wsl(registered_distros):
    """A machine with a distro whose wsl.exe does not answer a listing."""
    registered_distros(1)
    return healthy_machine().on("wsl.exe -l", TIMED_OUT)


@pytest.mark.parametrize(
    "command",
    [
        lambda r: flows.up(r, resolve(), lambda _: None, prompt=False),
        lambda r: flows.down(r, exact(), lambda _: None, lambda _: True, assume_yes=True),
        lambda r: flows.shrink(r, resolve(), lambda _: None),
        lambda r: flows.keepalive(r, resolve(), lambda _: None, "on"),
        lambda r: flows.kube(r, resolve(), lambda _: None, "setup"),
    ],
    ids=["up", "down", "shrink", "keepalive", "kube"],
)
def test_a_failed_listing_stops_the_command_unchanged(silent_wsl, command):
    with pytest.raises(BosunError, match="timed out after 20s"):
        command(silent_wsl)
    assert all(silent_wsl.read_flags), "something was changed"


def test_status_reports_a_failed_listing_as_a_failed_check(silent_wsl):
    out: list[str] = []
    assert flows.status(silent_wsl, resolve(), log_to(out)) == 1
    [line] = [ln for ln in "\n".join(out).splitlines() if "distro registered ." in ln]
    assert "timed out after 20s" in line


def test_repair_recovers_before_it_lists(silent_wsl):
    """It exists for a WSL that does not answer, so it must get that far."""
    with pytest.raises(BosunError, match="could not list"):
        flows.repair(silent_wsl, resolve(), lambda _: None)
    order = silent_wsl.displays
    assert order.index("wsl.exe --shutdown") < order.index("wsl.exe -l -q")


def test_repair_goes_on_once_the_listing_works_again(registered_distros):
    registered_distros(1)
    runner = healthy_machine()

    def listing(_joined):
        return Result(0, "Ubuntu-24.04\n") if runner.ran("--shutdown") else TIMED_OUT

    runner.on("wsl.exe -l -q", listing)
    assert flows.repair(runner, resolve(), lambda _: None) == 0


@pytest.mark.parametrize("listing", [Result(0), TIMED_OUT, Result(127, "", "no wsl.exe")])
def test_up_installs_on_a_machine_without_a_distro(listing):
    """Including one without WSL, where the listing itself cannot work."""
    runner = healthy_machine().on("wsl.exe -l", listing)
    flows.up(runner, resolve(), lambda _: None, prompt=False)
    assert runner.ran("wsl.exe --install -d Ubuntu-26.04 --no-launch")


# ── a distro named by the user ─────────────────────────────────────────────


@pytest.fixture
def similar_only():
    """Only Ubuntu-22.04 is registered, and exact() names Ubuntu-24.04."""
    return healthy_machine("Ubuntu-22.04")


def test_up_installs_the_named_distro_and_leaves_a_similar_one_alone(similar_only):
    flows.up(similar_only, exact(), lambda _: None, prompt=False)
    assert similar_only.ran("wsl.exe --install -d Ubuntu-24.04")
    assert not any("Ubuntu-22.04" in " ".join(call) for call in similar_only.calls)


@pytest.mark.parametrize(
    "command",
    [
        lambda r: flows.status(r, exact(), lambda _: None),
        lambda r: flows.keepalive(r, exact(), lambda _: None, "on", distro_name="Ubuntu-24.04"),
        lambda r: flows.kube(r, exact(), lambda _: None, "setup"),
        lambda r: flows.repair(r, exact(), lambda _: None),
    ],
    ids=["status", "keepalive", "kube", "repair"],
)
def test_no_command_uses_a_similar_distro_instead(similar_only, command):
    assert command(similar_only) == 1
    assert not any("-d" in call for call in similar_only.calls)


def test_shrink_does_not_use_a_similar_distro_instead(similar_only):
    with pytest.raises(BosunError, match=r"Ubuntu-24\.04"):
        flows.shrink(similar_only, exact(), lambda _: None)
    assert not any("-d" in call for call in similar_only.calls)


def test_down_uses_the_registered_spelling():
    cfg = resolve(overrides={"distro": {"name": "ubuntu-24.04"}})
    runner = healthy_machine()
    assert flows.down(runner, cfg, lambda _: None, lambda _: True) == 0
    assert runner.ran("--unregister Ubuntu-24.04")


def test_the_logon_item_supervises_without_a_listing(silent_wsl, monkeypatch):
    """At logon WSL may not answer yet, and the supervisor does its own retries."""
    supervised = []
    monkeypatch.setattr(
        "bosun.keepalive.KeepAlive.supervise", lambda _self, name: supervised.append(name) or 0
    )
    name = "Ubuntu-24.04"
    assert flows.keepalive(silent_wsl, exact(), lambda _: None, "supervise", distro_name=name) == 0
    assert supervised == [name]
    assert not silent_wsl.ran("wsl.exe -l")


def test_the_keepalive_of_a_distro_that_is_gone_can_be_turned_off():
    runner = FakeRunner().out("wsl.exe -l -q", "").fail("-u root -- true")
    out: list[str] = []
    args = (runner, exact(), log_to(out), "off")
    assert flows.keepalive(*args, distro_name="Ubuntu-24.04") == 0
    assert any("NOT re-armed at logon" in line for line in out)
