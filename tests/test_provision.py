"""apt lock handling.

Regression tests for a bug found by running `bosun up --dry-run` on a real
machine: the original code probed for a busy apt by process name, which matched
snapd and snapfuse — daemons that run permanently and never hold the apt lock.
Every run therefore waited out its full patience window and then forced a dpkg
repair that nothing had asked for.

The replacement runs the command and reads the failure, so these tests pin the
retry behaviour rather than any particular way of detecting contention.
"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import shlex
import shutil

import pytest

from bosun import daemonjson, provision
from bosun.config import resolve
from bosun.exec import BosunError, Result, SubprocessRunner, Wsl
from fakes import FakeRunner

LOCKED = Result(
    100,
    "",
    "E: Could not get lock /var/lib/dpkg/lock-frontend. It is held by process 42\n"
    "E: Unable to acquire the dpkg frontend lock, is another process using it?",
)
BROKEN_MIRROR = Result(100, "", "E: Failed to fetch http://archive.ubuntu.com/... 404 Not Found")


def wsl_with(rule, result):
    return Wsl(FakeRunner().on(rule, result), "Ubuntu-24.04")


def test_lock_error_is_recognised():
    assert provision.is_lock_error(LOCKED)


def test_ordinary_failure_is_not_a_lock_error():
    assert not provision.is_lock_error(BROKEN_MIRROR)
    assert not provision.is_lock_error(Result(0, "done"))


def test_lock_markers_match_real_apt_wording():
    """The markers are matched against apt's actual output, so keep them honest."""
    for text in (
        "E: Could not get lock /var/lib/apt/lists/lock",
        "Unable to acquire the dpkg frontend lock",
        "is another process using it?",
        "Waiting for cache lock: Resource temporarily unavailable",
    ):
        assert provision.is_lock_error(Result(1, "", text)), text


def test_success_returns_immediately():
    runner = FakeRunner()
    wsl = Wsl(runner, "Ubuntu-24.04")
    res = provision.run_apt(wsl, "apt-get update", lambda _: None)
    assert res.ok
    assert runner.count("apt-get update") == 1


def test_non_lock_failure_does_not_retry():
    """Retrying a 404 six times just delays the real error by a minute."""
    runner = FakeRunner().on("apt-get update", BROKEN_MIRROR)
    wsl = Wsl(runner, "Ubuntu-24.04")
    res = provision.run_apt(wsl, "apt-get update", lambda _: None)
    assert not res.ok
    assert runner.count("apt-get update") == 1


def test_lock_contention_retries_then_forces():
    runner = FakeRunner().on("apt-get update", LOCKED)
    wsl = Wsl(runner, "Ubuntu-24.04")
    logs: list[str] = []
    provision.run_apt(wsl, "apt-get update", logs.append, attempts=3)

    # Three attempts, then the forced repair, then one final attempt.
    assert runner.count("apt-get update") == 4
    assert runner.ran("systemctl stop unattended-upgrades")
    assert runner.ran("dpkg --configure -a")
    assert any("retrying" in line for line in logs)


def test_retry_succeeds_without_forcing():
    """A lock that clears on its own must not trigger the dpkg repair."""
    calls = {"n": 0}

    def flaky(_joined):
        calls["n"] += 1
        return LOCKED if calls["n"] == 1 else Result(0, "Reading package lists... Done")

    runner = FakeRunner().on("apt-get update", flaky)
    wsl = Wsl(runner, "Ubuntu-24.04")
    res = provision.run_apt(wsl, "apt-get update", lambda _: None, attempts=4)

    assert res.ok
    assert calls["n"] == 2
    assert not runner.ran("dpkg --configure -a")


def test_running_snapd_does_not_cause_a_wait():
    """The original bug: snapd and snapfuse run permanently and matched the probe."""
    runner = FakeRunner()
    runner.out("pgrep", "112 snapfuse /var/lib/snapd/snaps/core.snap\n257 snapd\n")
    wsl = Wsl(runner, "Ubuntu-24.04")

    logs: list[str] = []
    res = provision.run_apt(wsl, "apt-get update", logs.append)

    assert res.ok
    assert not any("retrying" in line for line in logs)
    assert not runner.ran("dpkg --configure -a")


def test_apt_update_raises_with_the_underlying_message():
    wsl = wsl_with("apt-get", BROKEN_MIRROR)
    with pytest.raises(BosunError, match="404"):
        provision.apt_update(wsl, resolve(), lambda _: None)


DNS_BROKEN_BUT_EXIT_0 = Result(
    0,
    "",
    "W: Failed to fetch http://archive.ubuntu.com/ubuntu/dists/noble/InRelease  "
    "Temporary failure resolving 'archive.ubuntu.com'\n"
    "W: Some index files failed to download. They have been ignored, or old ones used instead.",
)


def test_apt_update_fails_on_fetch_warnings_even_with_exit_0():
    """apt-get update exits 0 when no mirror resolves; that must not pass as success."""
    wsl = wsl_with("apt-get", DNS_BROKEN_BUT_EXIT_0)
    with pytest.raises(BosunError, match="dnsTunneling"):
        provision.apt_update(wsl, resolve(), lambda _: None)


def test_apt_update_asks_apt_to_error_on_failed_fetches():
    runner = FakeRunner()
    provision.apt_update(Wsl(runner, "Ubuntu-24.04"), resolve(), lambda _: None)
    assert runner.ran("APT::Update::Error-Mode=any")


def test_dns_hint_is_not_shown_for_a_plain_mirror_error():
    wsl = wsl_with("apt-get", BROKEN_MIRROR)
    with pytest.raises(BosunError) as exc:
        provision.apt_update(wsl, resolve(), lambda _: None)
    assert "dnsTunneling" not in str(exc.value)


def test_apt_install_can_fail_softly():
    """The distro-packages attempt is allowed to fail; the upstream one is not."""
    wsl = wsl_with("apt-get", BROKEN_MIRROR)
    assert (
        provision.apt_install(wsl, resolve(), ["docker.io"], lambda _: None, check=False) is False
    )
    with pytest.raises(BosunError):
        provision.apt_install(wsl, resolve(), ["docker.io"], lambda _: None)


def test_no_process_probing_remains():
    """Guards against reintroducing the pre-flight probe in any form."""
    source = (provision.run_apt.__doc__ or "") + (provision.__doc__ or "")
    assert not hasattr(provision, "wait_for_apt")
    assert not hasattr(provision, "LOCK_HOLDERS")
    assert "snapd" not in source


# ── daemons systemd does not own ───────────────────────────────────────────
#
# Found on a live machine: a bare `dockerd` started by hand (the script bosun
# replaces fell back to `nohup dockerd &`) held the socket and port while
# systemctl reported the service failed. `docker ps` worked, `systemctl status`
# said dead, and a restart would have failed with address-in-use.

from bosun.engines import DOCKER  # noqa: E402


def machine_with_stray(pid="738", main_pid="0"):
    runner = FakeRunner()
    runner.out("systemctl show docker -p MainPID", f"{main_pid}\n")
    runner.out("pgrep -x dockerd", f"{pid}\n")
    return runner


def test_a_hand_started_daemon_is_detected():
    wsl = Wsl(machine_with_stray(), "Ubuntu-24.04")
    assert provision.stray_daemons(wsl, DOCKER) == ["738"]


def test_the_daemon_systemd_owns_is_not_a_stray():
    wsl = Wsl(machine_with_stray(pid="900", main_pid="900"), "Ubuntu-24.04")
    assert provision.stray_daemons(wsl, DOCKER) == []


def test_no_daemon_running_is_not_a_stray():
    runner = FakeRunner().on("pgrep -x dockerd", Result(1))
    assert provision.stray_daemons(Wsl(runner, "Ubuntu-24.04"), DOCKER) == []


def test_a_stray_is_stopped_before_the_restart():
    runner = machine_with_stray()
    # It exits after the TERM, so no SIGKILL should follow.
    calls = {"n": 0}

    def pgrep(_joined):
        calls["n"] += 1
        return Result(0, "738\n") if calls["n"] == 1 else Result(1)

    runner.on("pgrep -x dockerd", pgrep)
    wsl = Wsl(runner, "Ubuntu-24.04")
    assert provision.stop_stray_daemons(wsl, DOCKER, lambda _: None) is True
    assert runner.ran("kill 738")
    assert not runner.ran("kill -9")


def test_a_stray_that_ignores_sigterm_is_killed():
    runner = machine_with_stray()
    wsl = Wsl(runner, "Ubuntu-24.04")
    provision.stop_stray_daemons(wsl, DOCKER, lambda _: None)
    assert runner.ran("kill -9 738")


def test_restart_stops_a_stray_first():
    """Otherwise systemd's daemon cannot bind the port the stray still holds."""
    runner = machine_with_stray()
    wsl = Wsl(runner, "Ubuntu-24.04")
    provision.restart_engine(wsl, DOCKER, lambda _: None)
    order = runner.displays
    assert next(i for i, d in enumerate(order) if "kill 738" in d) < next(
        i for i, d in enumerate(order) if "systemctl restart docker" in d
    )


def test_nothing_is_killed_when_there_is_no_stray():
    runner = FakeRunner().on("pgrep -x dockerd", Result(1))
    wsl = Wsl(runner, "Ubuntu-24.04")
    assert provision.stop_stray_daemons(wsl, DOCKER, lambda _: None) is False
    assert not runner.ran("kill")


# ── daemon.json and the systemd drop-in ────────────────────────────────────

DAEMON_JSON = "/etc/docker/daemon.json"
DROP_IN = "/etc/systemd/system/docker.service.d/bosun.conf"


def configure(runner):
    return provision.configure_daemon(
        Wsl(runner, "Ubuntu-24.04"), resolve(), DOCKER, lambda _: None
    )


def test_missing_daemon_files_are_created_without_a_backup():
    runner = FakeRunner().missing(DAEMON_JSON).missing(DROP_IN)
    assert configure(runner) is True
    assert runner.ran(f"write {DAEMON_JSON}")
    assert runner.ran(f"write {DROP_IN}")
    assert not runner.ran("cp ")


@pytest.mark.parametrize("path", [DAEMON_JSON, DROP_IN])
def test_nothing_is_written_when_a_daemon_file_cannot_be_read(path):
    runner = FakeRunner().missing(DAEMON_JSON).missing(DROP_IN)
    runner.on(f"cat {path}", Result(124, "", "timed out", timed_out=True))
    runner.on(f"[ -e {path} ]", Result(0))
    with pytest.raises(BosunError, match=path):
        configure(runner)
    assert all(runner.read_flags), "something was written"


def test_daemon_json_is_backed_up_before_it_is_changed():
    runner = FakeRunner().out(f"cat {DAEMON_JSON}", '{"debug": true}').missing(DROP_IN)
    configure(runner)
    order = runner.displays
    backup = next(i for i, d in enumerate(order) if d.startswith("cp "))
    write = next(i for i, d in enumerate(order) if d.startswith(f"write {DAEMON_JSON}"))
    assert backup < write


def test_a_failed_backup_stops_the_write():
    runner = FakeRunner().out(f"cat {DAEMON_JSON}", '{"debug": true}').missing(DROP_IN)
    runner.fail(f"cp {DAEMON_JSON}", "No space left on device")
    with pytest.raises(BosunError, match="No space left"):
        configure(runner)
    assert not runner.ran("write ")


def test_daemon_json_that_does_not_parse_is_left_alone():
    runner = FakeRunner().out(f"cat {DAEMON_JSON}", '{"debug": true,}').missing(DROP_IN)
    with pytest.raises(BosunError, match="line 1 column"):
        configure(runner)
    assert all(runner.read_flags), "something was written"


@pytest.fixture
def local_distro(tmp_path, monkeypatch):
    """The real runner, with a wsl.exe on PATH that runs its command right here.

    Except that the systemd drop-in, which is outside tmp_path, is always correct.
    """
    if os.name == "nt" or shutil.which("bash") is None:
        pytest.skip("needs a native bash")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    shim = bindir / "wsl.exe"
    drop_in = tmp_path / "drop-in"
    drop_in.write_text(daemonjson.systemd_override(DOCKER))
    shim.write_text(
        '#!/bin/bash\nwhile [ "$1" != -- ]; do shift; done\nshift\n'
        f'[ "$*" = "cat {DROP_IN}" ] && exec cat {shlex.quote(str(drop_in))}\n'
        'exec "$@"\n'
    )
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir), prepend=os.pathsep)
    return Wsl(SubprocessRunner(), "Ubuntu-24.04")


@pytest.mark.parametrize(
    ("mark", "encoding"),
    [(b"\xef\xbb\xbf", "utf-8"), (b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be")],
)
def test_marked_daemon_json_keeps_its_keys_from_file_to_file(
    local_distro, tmp_path, monkeypatch, mark, encoding
):
    path = tmp_path / "daemon.json"
    text = '{"data-root": "/d\u00f8", "registry-mirrors": ["https://mirror.example"]}'
    original = mark + text.encode(encoding)
    path.write_bytes(original)
    monkeypatch.setattr(local_distro, "write_file", write_locally(tmp_path))
    spec = dataclasses.replace(DOCKER, daemon_json=str(path))

    def run(cfg):
        return provision.configure_daemon(local_distro, cfg, spec, lambda _: None)

    assert run(resolve()) is True
    first = json.loads(path.read_bytes())
    assert first["data-root"] == "/d\u00f8"
    assert first["registry-mirrors"] == ["https://mirror.example"]
    assert first["hosts"]

    # What it says is now right, so putting the mark back changes nothing.
    marked = mark + path.read_text("utf-8").encode(encoding)
    path.write_bytes(marked)
    assert run(resolve()) is False
    assert path.read_bytes() == marked

    # A later change keeps the first backup.
    assert run(resolve(overrides={"engine": {"port": 2999}})) is True
    assert (tmp_path / "daemon.json.bosun.bak").read_bytes() == original
    assert not (tmp_path / "daemon.json.bosun.bak.tmp").exists()


def write_locally(tmp_path):
    """write_file without the chown to root, which needs root."""

    def write(path, content, **_):
        assert path.startswith(str(tmp_path))
        pathlib.Path(path).write_text(content, "utf-8")
        return Result(0)

    return write


def test_invalid_bytes_are_an_error_not_a_guess(local_distro, tmp_path, monkeypatch):
    monkeypatch.setattr(local_distro, "write_file", write_locally(tmp_path))
    path = tmp_path / "daemon.json"
    path.write_bytes(b'{"data-root": "/d\xf8"}')
    spec = dataclasses.replace(DOCKER, daemon_json=str(path))
    with pytest.raises(BosunError, match="not valid UTF-8 text: line 1 column 18"):
        provision.configure_daemon(local_distro, resolve(), spec, lambda _: None)
    assert path.read_bytes() == b'{"data-root": "/d\xf8"}'
    assert not (tmp_path / "daemon.json.bosun.bak").exists()
