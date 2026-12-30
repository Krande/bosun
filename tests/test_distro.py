"""Distro discovery, selection and user handling."""

from __future__ import annotations

import pathlib
import sys
import types

import pytest

from bosun import distro
from bosun.config import resolve
from bosun.exec import ABSENT, BosunError, Result, Wsl
from fakes import FakeRunner, LocalBash, needs_bash

# The real one: conftest replaces the module's for every test.
registered_count = distro.registered_count


def test_lists_quiet_output():
    runner = FakeRunner().out("wsl.exe -l -q", "Ubuntu-24.04\nDebian\n")
    assert distro.list_distros(runner) == ["Ubuntu-24.04", "Debian"]


def test_falls_back_to_verbose_listing():
    """The quiet listing comes back empty on some WSL builds."""
    runner = FakeRunner()
    runner.out("wsl.exe -l -q", "")
    runner.out("wsl.exe -l -v", "  NAME      STATE    VERSION\n* Ubuntu-24.04  Running  2\n")
    assert distro.list_distros(runner) == ["Ubuntu-24.04"]


def test_verbose_fallback_skips_a_localised_header():
    """The header is translated; it is skipped by position, not by matching text."""
    runner = FakeRunner()
    runner.out("wsl.exe -l -q", "")
    runner.out("wsl.exe -l -v", "  NAVN      TILSTAND  VERSJON\n* Ubuntu-24.04  Kjorer  2\n")
    assert distro.list_distros(runner) == ["Ubuntu-24.04"]


def test_verbose_fallback_strips_the_default_marker():
    runner = FakeRunner()
    runner.out("wsl.exe -l -q", "")
    runner.out(
        "wsl.exe -l -v", "NAME STATE VERSION\n* Ubuntu-24.04 Running 2\n  Debian Stopped 2\n"
    )
    assert distro.list_distros(runner) == ["Ubuntu-24.04", "Debian"]


# What wsl.exe does when it cannot list anything. It prints its own messages on
# stdout, translated, and exits with -1.
TIMED_OUT = Result(124, "", "timed out after 20s: wsl.exe -l -q", timed_out=True)
NO_DISTRO = Result(4294967295, "Det finnes ingen\ninstallerte distribusjoner.\n")
LISTING_FAILURES = [
    TIMED_OUT,
    Result(124, "Ubuntu-24.04\n", "timed out", timed_out=True),
    Result(4294967295, "Tjenesten svarer ikke.\nError code: Wsl/Service/E_FAIL\n"),
    Result(127, "", "wsl.exe not found"),
    Result(0, "En melding som ikke er et navn\n"),
]


@pytest.mark.parametrize("failure", LISTING_FAILURES)
def test_a_failed_listing_is_not_an_empty_one(failure, registered_distros):
    registered_distros(1)
    with pytest.raises(BosunError, match="could not list") as exc:
        distro.list_distros(FakeRunner().on("wsl.exe -l", failure))
    assert failure.reason in str(exc.value)


@pytest.mark.parametrize("failure", LISTING_FAILURES)
def test_the_registry_confirms_that_there_is_no_distro(failure):
    """Also how a machine without WSL answers, where `up` has to go on to install."""
    assert distro.list_distros(FakeRunner().on("wsl.exe -l", failure)) == []


@pytest.mark.parametrize("error", [PermissionError("denied"), ImportError("no winreg")])
def test_an_unreadable_registry_confirms_nothing(error, registered_distros):
    registered_distros(error)
    with pytest.raises(BosunError, match=str(error)):
        distro.list_distros(FakeRunner().on("wsl.exe -l", TIMED_OUT))


def test_the_message_for_no_distro_is_never_read_as_a_name():
    runner = FakeRunner().out("wsl.exe -l -q", "").on("wsl.exe -l -v", NO_DISTRO)
    assert distro.list_distros(runner) == []
    # The same text with a zero exit code, which nothing rules out on old builds.
    runner.out("wsl.exe -l -v", NO_DISTRO.stdout)
    assert distro.list_distros(runner) == []


def test_a_distro_only_the_registry_knows_is_not_none(registered_distros):
    registered_distros(1)
    runner = FakeRunner().out("wsl.exe -l -q", "").on("wsl.exe -l -v", NO_DISTRO)
    with pytest.raises(BosunError, match="the registry has 1"):
        distro.list_distros(runner)


class FakeKey(list):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class FakeWinreg(types.ModuleType):
    HKEY_CURRENT_USER = "HKCU"

    def __init__(self, subkeys):
        super().__init__("winreg")
        self.subkeys = subkeys

    def OpenKey(self, root, path):
        assert (root, path) == ("HKCU", distro.LXSS_KEY)
        if isinstance(self.subkeys, Exception):
            raise self.subkeys
        return FakeKey(self.subkeys)

    def QueryInfoKey(self, key):
        return len(key), 0, 0

    def EnumKey(self, key, index):
        return key[index]


@pytest.mark.parametrize(
    "subkeys,count",
    [
        (FileNotFoundError(), 0),
        ([], 0),
        (["DiskMounts"], 0),
        (["{11111111-2222-3333-4444-555555555555}", "DiskMounts"], 1),
    ],
)
def test_registered_distros_are_the_guid_subkeys(monkeypatch, subkeys, count):
    monkeypatch.setitem(sys.modules, "winreg", FakeWinreg(subkeys))
    assert registered_count() == count


def test_an_unreadable_registry_key_raises(monkeypatch):
    monkeypatch.setitem(sys.modules, "winreg", FakeWinreg(PermissionError()))
    with pytest.raises(PermissionError):
        registered_count()


def test_find_prefers_the_configured_name():
    runner = FakeRunner().out("wsl.exe -l -q", "Ubuntu-22.04\nUbuntu-26.04\n")
    assert distro.find(runner, resolve()) == "Ubuntu-26.04"


def test_find_adopts_an_existing_distro_by_match():
    """An existing Ubuntu-22.04 is reused rather than installing a second distro."""
    runner = FakeRunner().out("wsl.exe -l -q", "Ubuntu-22.04\n")
    assert distro.find(runner, resolve()) == "Ubuntu-22.04"


def test_find_returns_none_when_nothing_matches():
    runner = FakeRunner().out("wsl.exe -l -q", "Debian\nkali-linux\n")
    assert distro.find(runner, resolve()) is None


def test_find_respects_a_configured_match():
    runner = FakeRunner().out("wsl.exe -l -q", "Debian\n")
    cfg = resolve(overrides={"distro": {"match": "debian"}})
    assert distro.find(runner, cfg) == "Debian"


DEFAULT = resolve(env={}).distro_name


@pytest.mark.parametrize(
    "flag,env,toml,adopts",
    [
        (None, None, None, True),
        (None, None, DEFAULT, True),
        (None, None, DEFAULT.lower(), True),
        (None, None, "Ubuntu-24.04", False),
        (None, DEFAULT, None, False),
        (None, "Ubuntu-24.04", None, False),
        (DEFAULT, None, None, False),
        (DEFAULT, None, DEFAULT, False),
        ("Ubuntu-24.04", None, None, False),
    ],
)
def test_only_the_default_name_adopts_another_distro(tmp_path, flag, env, toml, adopts):
    path = tmp_path / "bosun.toml"
    path.write_text(f'[distro]\nname = "{toml}"\n' if toml else "", encoding="utf-8")
    cfg = resolve(
        str(path),
        {"distro": {"name": flag}} if flag else None,
        {"BOSUN_DISTRO": env} if env else {},
    )
    runner = FakeRunner().out("wsl.exe -l -q", "Ubuntu-22.04\n")
    assert distro.find(runner, cfg) == ("Ubuntu-22.04" if adopts else None)


def test_the_shipped_example_config_still_adopts():
    example = pathlib.Path(__file__).resolve().parent.parent / "bosun.toml.example"
    runner = FakeRunner().out("wsl.exe -l -q", "Ubuntu-22.04\n")
    assert distro.find(runner, resolve(str(example), env={})) == "Ubuntu-22.04"


def test_case_does_not_matter_and_the_registered_spelling_is_used():
    runner = FakeRunner().out("wsl.exe -l -q", "Ubuntu-24.04\nDebian\n")
    assert distro.find(runner, resolve(overrides={"distro": {"name": "debian"}})) == "Debian"


@pytest.mark.parametrize("name", [None, "Ubuntu-24.04"])
def test_an_install_does_not_end_in_a_different_distro(name):
    """The one that turned up is not the one that was asked for."""
    runner = FakeRunner()
    runner.on(
        "wsl.exe -l -q",
        lambda _: Result(0, "Ubuntu-22.04\n" if runner.ran("--install") else ""),
    )
    wanted = name or DEFAULT
    runner.fail(f"-d {wanted} -u root -- true")
    cfg = resolve(overrides={"distro": {"name": name}} if name else None, env={})
    with pytest.raises(BosunError, match=wanted):
        distro.ensure_ready(runner, cfg, lambda _: None)


def test_launchable_probes_a_root_shell():
    runner = FakeRunner()
    assert distro.is_launchable(runner, "Ubuntu-24.04")
    assert runner.ran("-u root -- true")


def test_ensure_ready_refuses_to_install_when_disabled():
    runner = FakeRunner().out("wsl.exe -l -q", "")
    cfg = resolve(overrides={"distro": {"install": False}})
    with pytest.raises(BosunError, match="install"):
        distro.ensure_ready(runner, cfg, lambda _: None)


def test_ensure_ready_explains_an_unstartable_distro():
    runner = FakeRunner().out("wsl.exe -l -q", "Ubuntu-24.04\n")
    runner.fail("-u root -- true")
    with pytest.raises(BosunError, match="will not start"):
        distro.ensure_ready(runner, resolve(), lambda _: None)


def test_install_suppresses_the_first_run_wizard():
    """Without --no-launch, wsl.exe opens a setup wizard and never returns."""
    runner = FakeRunner()
    distro.install(runner, resolve(), lambda _: None)
    assert runner.ran("wsl.exe --install -d Ubuntu-26.04 --no-launch")
    assert not runner.ran("winget")


def test_install_retries_without_no_launch_on_older_wsl():
    """Pre-2.0 wsl.exe rejects the flag; the plain form is still worth a try."""
    runner = FakeRunner().fail("--no-launch", stderr="Invalid command line option: --no-launch")
    distro.install(runner, resolve(), lambda _: None)
    assert runner.displays == [
        "wsl.exe --install -d Ubuntu-26.04 --no-launch",
        "wsl.exe --install -d Ubuntu-26.04",
    ]
    assert not runner.ran("winget")


def test_install_does_not_retry_a_genuine_failure():
    """Any other failure falls through to winget rather than launching a wizard."""
    runner = FakeRunner().fail("wsl.exe --install", stderr="no internet connection")
    distro.install(runner, resolve(), lambda _: None)
    assert runner.count("wsl.exe --install") == 1
    assert runner.ran("winget install")


def test_another_distro_is_not_replaced_by_an_ubuntu_from_winget():
    runner = FakeRunner().fail("wsl.exe --install", stderr="no internet connection")
    cfg = resolve(overrides={"distro": {"name": "Debian"}})
    with pytest.raises(BosunError, match=r"could not install Debian\. Install it manually"):
        distro.install(runner, cfg, lambda _: None)
    assert not runner.ran("winget")


def test_register_prefers_wsl_over_a_launcher():
    """Recent WSL ships distros as archives and installs no launcher at all."""
    runner = FakeRunner()
    distro.register(runner, "Ubuntu-24.04", lambda _: None)
    assert runner.ran("--no-launch")
    assert not runner.ran("install --root")


def test_register_falls_back_to_the_launcher(monkeypatch):
    monkeypatch.setattr("bosun.distro.programs.find_program", lambda name: rf"C:\Apps\{name}")
    runner = FakeRunner().fail("wsl.exe --install", stderr="no such distribution")
    distro.register(runner, "Ubuntu-24.04", lambda _: None)
    assert runner.ran("ubuntu2404.exe install --root")


def test_register_reports_a_launcher_the_runner_would_not_find(monkeypatch):
    """`where` also finds one in the current directory, which is never started."""
    monkeypatch.setattr("bosun.distro.programs.find_program", lambda _name: None)
    runner = FakeRunner().fail("wsl.exe --install", stderr="no such distribution")
    logs: list[str] = []
    distro.register(runner, "Ubuntu-24.04", logs.append)
    assert not runner.ran("ubuntu")
    assert len(logs) == 1 and "no launcher found" in logs[0]


@pytest.mark.parametrize(
    "name,expected",
    [
        ("Ubuntu-24.04", ["ubuntu2404.exe", "ubuntu.exe"]),
        ("Ubuntu", ["ubuntu.exe"]),
        ("Debian-13", ["debian13.exe", "debian.exe"]),
    ],
)
def test_launcher_names_follow_the_distro(name, expected):
    assert distro._launchers(name) == expected


@pytest.mark.parametrize(
    "name,expected",
    [
        ("Ubuntu-24.04", "Canonical.Ubuntu.2404"),
        ("Ubuntu-22.04", "Canonical.Ubuntu.2204"),
        ("Ubuntu", "Canonical.Ubuntu"),
        ("ubuntu-24.04", "Canonical.Ubuntu.2404"),
        ("Debian", None),
        ("Ubuntu-Preview", None),
        ("my-ubuntu-24.04", None),
    ],
)
def test_winget_id_mapping(name, expected):
    assert distro._winget_id(name) == expected


# ── user resolution ────────────────────────────────────────────────────────


def test_configured_user_wins():
    wsl = Wsl(FakeRunner(), "Ubuntu-24.04")
    cfg = resolve(overrides={"distro": {"user": "configured"}})
    assert distro.resolve_user(wsl, cfg) == "configured"


def test_falls_back_to_the_existing_default_user():
    wsl = Wsl(FakeRunner().out("whoami", "existing\n"), "Ubuntu-24.04")
    assert distro.resolve_user(wsl, resolve()) == "existing"


def test_root_is_not_treated_as_the_default_user():
    """whoami returns root on a distro with no default user configured yet."""
    wsl = Wsl(FakeRunner().out("whoami", "root\n"), "Ubuntu-24.04")
    assert distro.current_user(wsl) is None


def test_no_prompt_mode_fails_instead_of_asking():
    wsl = Wsl(FakeRunner().out("whoami", "root\n"), "Ubuntu-24.04")
    with pytest.raises(BosunError, match="username"):
        distro.resolve_user(wsl, resolve(), prompt=False)


def test_group_membership_is_a_noop_when_already_present():
    runner = FakeRunner().on("id -nG", Result(0))
    wsl = Wsl(runner, "Ubuntu-24.04")
    assert distro.ensure_in_group(wsl, "dev", "docker", lambda _: None) is False
    assert not runner.ran("usermod -aG docker")


def test_group_membership_is_added_when_missing():
    runner = FakeRunner().on("id -nG", Result(ABSENT))
    wsl = Wsl(runner, "Ubuntu-24.04")
    assert distro.ensure_in_group(wsl, "dev", "docker", lambda _: None) is True
    assert runner.ran("usermod -aG docker dev")


def test_provisioning_never_writes_a_sudoers_file():
    """bosun uses `wsl -u root` instead; a stale NOPASSWD file is a real risk."""
    runner = FakeRunner().on("id -nG", Result(ABSENT))
    wsl = Wsl(runner, "Ubuntu-24.04")
    distro.ensure_in_group(wsl, "dev", "docker", lambda _: None)
    assert not any("sudoers" in " ".join(c) for c in runner.calls)


def test_wsl_conf_is_left_alone_when_already_correct():
    """Rewriting it would force a restart on every run."""
    current = "[boot]\nsystemd=true\n\n[user]\ndefault=dev\n"
    runner = FakeRunner().out("cat /etc/wsl.conf", current)
    wsl = Wsl(runner, "Ubuntu-24.04")
    assert distro.configure_wsl_conf(wsl, resolve(), "dev", lambda _: None) is False


def test_wsl_conf_is_written_when_the_user_differs():
    runner = FakeRunner().out("cat /etc/wsl.conf", "[user]\ndefault=other\n")
    wsl = Wsl(runner, "Ubuntu-24.04")
    assert distro.configure_wsl_conf(wsl, resolve(), "dev", lambda _: None) is True
    assert "default=dev" in runner.written_content(-1)


def test_a_missing_wsl_conf_is_created():
    runner = FakeRunner().missing("/etc/wsl.conf")
    wsl = Wsl(runner, "Ubuntu-24.04")
    assert distro.configure_wsl_conf(wsl, resolve(), "dev", lambda _: None) is True
    assert "default=dev" in runner.written_content(-1)


def test_an_unreadable_wsl_conf_is_not_overwritten():
    """Taken for empty, it would lose its [network] and [automount] sections."""
    timeout = Result(124, "", "timed out", timed_out=True)
    runner = FakeRunner().on("cat /etc/wsl.conf", timeout)
    with pytest.raises(BosunError, match=r"/etc/wsl\.conf"):
        distro.configure_wsl_conf(Wsl(runner, "Ubuntu-24.04"), resolve(), "dev", lambda _: None)
    assert all(runner.read_flags), "something was written"


# ── usernames and passwords ────────────────────────────────────────────────
#
# useradd's own refusal is a bare exit code and a message about an "invalid
# user name" that does not say which rule was broken, so the check happens
# before the account is created.


@pytest.mark.parametrize("name", ["dev", "_svc", "a", "user-1", "x" * 32])
def test_valid_usernames_are_accepted(name):
    assert distro.validate_username(name) == name


@pytest.mark.parametrize(
    "name", ["1dev", "Dev", "dev user", "dev!", "", "   ", "-dev", "x" * 33, "dev.name"]
)
def test_invalid_usernames_are_rejected(name):
    with pytest.raises(BosunError, match="not a valid Linux username"):
        distro.validate_username(name)


def test_a_configured_username_is_validated():
    """A typo in bosun.toml should fail here, not inside useradd."""
    wsl = Wsl(FakeRunner(), "Ubuntu-24.04")
    cfg = resolve(overrides={"distro": {"user": "Not Valid"}})
    with pytest.raises(BosunError, match="not a valid Linux username"):
        distro.resolve_user(wsl, cfg)


def test_an_existing_user_is_not_re_validated():
    """Linux already accepted it, and bosun's rules may be stricter."""
    wsl = Wsl(FakeRunner().out("whoami", "Odd.Name\n"), "Ubuntu-24.04")
    assert distro.resolve_user(wsl, resolve()) == "Odd.Name"


def test_generated_passwords_are_random_and_long_enough():
    a, b = distro.generate_password(), distro.generate_password()
    assert a != b
    assert len(a) == 20


def test_no_console_for_the_username_explains_the_alternatives(monkeypatch):
    def no_console(_prompt):
        raise EOFError

    monkeypatch.setattr("builtins.input", no_console)
    wsl = Wsl(FakeRunner().out("whoami", "root\n"), "Ubuntu-24.04")
    with pytest.raises(BosunError, match="BOSUN_USER"):
        distro.resolve_user(wsl, resolve())


def test_a_new_account_gets_a_generated_password_without_a_console(monkeypatch):
    """A sudo-capable account with no password cannot be used interactively
    later, and that surfaces long after this run."""

    def no_console(_prompt):
        raise EOFError

    monkeypatch.setattr("bosun.distro.getpass.getpass", no_console)
    runner = FakeRunner().on("id -u dev", Result(ABSENT))
    logs: list[str] = []

    distro.ensure_user(Wsl(runner, "Ubuntu-24.04"), "dev", logs.append)

    assert runner.ran("chpasswd")
    assert any("generated one" in line for line in logs)
    assert any("passwd dev" in line for line in logs), "must say how to change it"


def test_the_password_never_reaches_the_command_line(monkeypatch):
    """It goes on stdin so it cannot appear in a process listing."""
    monkeypatch.setattr("bosun.distro.getpass.getpass", lambda _p: "hunter2")
    runner = FakeRunner().on("id -u dev", Result(ABSENT))

    distro.ensure_user(Wsl(runner, "Ubuntu-24.04"), "dev", lambda _: None)

    assert any("hunter2" in (s or "") for s in runner.stdins)
    assert not any("hunter2" in " ".join(c) for c in runner.calls)


# ── is the user there, and in the group ────────────────────────────────────


@needs_bash
@pytest.mark.parametrize(
    "script,created",
    [("echo 1000", False), ("echo 'no such user' >&2; exit 1", True), ("exit 3", None)],
)
def test_user_probe_in_a_real_shell(tmp_path, script, created):
    shell = LocalBash(tmp_path)
    for name, body in {"id": script, "useradd": "echo made >&2; exit 9", "usermod": ""}.items():
        shell.stub(name, body)
    wsl, logs = Wsl(shell, "Ubuntu-24.04"), []
    if created is False:
        distro.ensure_user(wsl, "dev", logs.append)
        assert logs == ["user dev exists"]
    else:
        with pytest.raises(BosunError, match="could not create" if created else "could not find"):
            distro.ensure_user(wsl, "dev", logs.append)
        assert logs == (["creating user dev"] if created else [])


@needs_bash
@pytest.mark.parametrize(
    "script,member",
    [
        ("echo dev sudo docker", True),
        ("echo docker", True),
        ("echo dev docker-users", False),
        # A group id without a name makes id fail after printing the others.
        ("echo dev docker 1234; exit 1", True),
    ],
)
def test_group_probe_in_a_real_shell(tmp_path, script, member):
    shell = LocalBash(tmp_path)
    shell.stub("id", script)
    shell.stub("usermod", "")
    changed = distro.ensure_in_group(Wsl(shell, "Ubuntu-24.04"), "dev", "docker", lambda _: None)
    assert changed is not member


@pytest.mark.parametrize("answer", [TIMED_OUT, Result(4294967295, "wsl.exe failed"), Result(1)])
def test_a_user_or_group_probe_without_an_answer_changes_nothing(answer):
    runner = FakeRunner().on("id -u dev", answer).on("id -nG dev", answer)
    wsl = Wsl(runner, "Ubuntu-24.04")
    with pytest.raises(BosunError, match="user dev exists"):
        distro.ensure_user(wsl, "dev", lambda _: None)
    with pytest.raises(BosunError, match="dev is in the docker group"):
        distro.ensure_in_group(wsl, "dev", "docker", lambda _: None)
    assert all(runner.read_flags)
