"""Argument parsing, flag precedence and the config command."""

from __future__ import annotations

import errno
import json
import pathlib

import pytest

from bosun import cli
from bosun.config import user_config_file
from bosun.keepalive import log_path
from fakes import healthy_machine


def parse(argv):
    return cli.build_parser().parse_args(argv)


def test_subcommand_is_required():
    with pytest.raises(SystemExit):
        parse([])


@pytest.mark.parametrize("command", ["up", "status", "down", "shrink", "config"])
def test_every_command_parses(command):
    assert parse([command]).command == command


def test_common_flags_are_available_on_each_subcommand():
    args = parse(["status", "--distro", "Debian", "--verbose", "--dry-run"])
    assert args.distro == "Debian"
    assert args.verbose
    assert args.dry_run


def test_unknown_engine_is_rejected_by_the_parser():
    with pytest.raises(SystemExit):
        parse(["up", "--engine", "lxc"])


def test_expose_choices_are_constrained():
    with pytest.raises(SystemExit):
        parse(["up", "--expose", "carrier-pigeon"])


def test_overrides_map_flags_onto_config_sections():
    args = parse(["up", "--distro", "Debian", "--user", "dev", "--context", "mine"])
    overrides = cli._overrides(args)
    assert overrides["distro"] == {"name": "Debian", "user": "dev"}
    assert overrides["client"] == {"context": "mine"}


def up_config(monkeypatch, *flags):
    """The Config that `bosun up` hands to the flow."""
    seen = []
    monkeypatch.setattr("bosun.flows.up", lambda _r, cfg, _l, **_k: seen.append(cfg) or 0)
    assert cli.main(["up", *flags]) == 0
    return seen[0]


def test_port_flag_targets_the_tls_port_in_tls_mode(monkeypatch):
    """--port 9999 --expose tls must set tls_port, not the plain-TCP port."""
    cfg = up_config(monkeypatch, "--expose", "tls", "--port", "9999")
    assert cfg.engine["tls_port"] == 9999
    assert cfg.port == 9999


def test_port_flag_targets_the_plain_port_otherwise(monkeypatch):
    assert up_config(monkeypatch, "--port", "9999").engine["port"] == 9999


@pytest.mark.parametrize("layer", ["file", "env"])
def test_port_flag_follows_a_mode_set_below_the_flags(monkeypatch, layer):
    """The endpoint used to stay on 2376 while the unused tcp port changed."""
    if layer == "file":
        pathlib.Path("bosun.toml").write_text('[engine]\nexpose = "tls"\n', encoding="utf-8")
    else:
        monkeypatch.setenv("BOSUN_EXPOSE", "tls")
    cfg = up_config(monkeypatch, "--port", "2399")
    assert cfg.endpoint == "tcp://127.0.0.1:2399"
    assert cfg.engine["port"] == 2375


def test_port_flag_is_refused_in_unix_mode(capsys):
    assert cli.main(["up", "--expose", "unix", "--port", "2399"]) == 2
    err = capsys.readouterr().err
    assert "--port" in err and "unix" in err


def test_port_zero_is_refused_rather_than_ignored(capsys):
    assert cli.main(["up", "--port", "0"]) == 2
    assert "[engine].port" in capsys.readouterr().err


def test_empty_overrides_are_dropped():
    assert cli._overrides(parse(["status"])) == {}


def test_config_command_prints_resolved_settings(capsys):
    assert cli.main(["config"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["engine"]["name"] == "docker"
    assert printed["resolved"]["endpoint"] == "tcp://127.0.0.1:2375"


def test_config_command_reflects_flags(capsys):
    assert cli.main(["config", "--distro", "Debian"]) == 0
    assert json.loads(capsys.readouterr().out)["distro"]["name"] == "Debian"


def test_bad_config_exits_two(capsys, tmp_path):
    bad = tmp_path / "bosun.toml"
    bad.write_text('[engine]\nexpose = "smoke-signal"\n', encoding="utf-8")
    assert cli.main(["config", "-c", str(bad)]) == 2
    assert "expose" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (b"[engine\n", "not valid TOML"),
        ('[engine]\nname = "d\u00f8cker"\n'.encode("latin-1"), "not UTF-8"),
        (b'[engine]\nexpsoe = "tls"\n', "'expsoe'"),
    ],
)
def test_a_broken_file_is_one_line_and_exit_two(capsys, tmp_path, content, expected):
    bad = tmp_path / "bad.toml"
    bad.write_bytes(content)
    assert cli.main(["status", "-c", str(bad)]) == 2
    err = capsys.readouterr().err
    assert err.count("\n") == 1
    assert str(bad) in err and expected in err


def test_an_unreadable_file_is_one_line_and_exit_two(capsys, monkeypatch):
    local = pathlib.Path("bosun.toml")
    local.touch()

    def denied(self, *_args, **_kwargs):
        raise PermissionError(errno.EACCES, "Permission denied", str(self))

    monkeypatch.setattr("bosun.config.Path.open", denied)
    assert cli.main(["status"]) == 2
    assert capsys.readouterr().err == "bosun: cannot read bosun.toml: Permission denied\n"


def test_config_command_lists_every_problem_and_still_prints(capsys, monkeypatch):
    pathlib.Path("bosun.toml").write_text(
        '[distro]\nuser = "dev"\n\n[engine]\nexpsoe = "tls"\nport = true\n'
        'tls_port = 0\n\n[client]\ncontext = ""\n\n[kubernetes]\nprovider = "nonesuch"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("BOSUN_KEEPALIVE", "enabled")
    assert cli.main(["config"]) == 2
    captured = capsys.readouterr()
    printed = json.loads(captured.out)
    assert printed["distro"]["user"] == "dev"
    assert printed["resolved"]["config_file"] == "bosun.toml"
    for name in (
        "'expsoe'",
        "[engine].port",
        "BOSUN_KEEPALIVE",
        "[engine].tls_port",
        "[client].context",
        "'nonesuch'",
    ):
        assert name in captured.err


def test_kube_setup_does_not_create_the_file_bosun_toml_names(capsys, monkeypatch, tmp_path):
    missing = tmp_path / "missing.toml"
    monkeypatch.setenv("BOSUN_TOML", str(missing))
    assert cli.main(["kube", "setup", "--provider", "azure"]) == 2
    assert "BOSUN_TOML" in capsys.readouterr().err
    assert not missing.exists()
    assert not user_config_file().exists()


def test_the_supervisor_outlives_a_configuration_error(monkeypatch, tmp_path):
    """It has no console: exiting would drop the keep-alive without a trace."""
    pathlib.Path("bosun.toml").write_text('[engine]\nexpsoe = "tls"\n', encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    supervised = []
    monkeypatch.setattr(
        "bosun.keepalive.KeepAlive.supervise", lambda _self, name: supervised.append(name) or 0
    )
    assert cli.main(["keepalive", "--supervise", "--distro", "Debian"]) == 0
    assert supervised == ["Debian"]
    assert "'expsoe'" in log_path().read_text(encoding="utf-8")


def test_keepalive_by_hand_still_reports_a_configuration_error(capsys):
    pathlib.Path("bosun.toml").write_text('[engine]\nexpsoe = "tls"\n', encoding="utf-8")
    assert cli.main(["keepalive", "--distro", "Debian"]) == 2
    assert "'expsoe'" in capsys.readouterr().err


@pytest.fixture
def refused_host(monkeypatch):
    monkeypatch.setenv("BOSUN_HOST", "0.0.0.0")


EVERY_COMMAND = [
    ["up"],
    ["up", "--dry-run"],
    ["status"],
    ["repair"],
    ["shrink", "--clean-only"],
    ["shrink"],
    ["down", "--yes"],
    ["keepalive"],
    ["keepalive", "on"],
    ["keepalive", "off"],
    ["keepalive", "--supervise", "--distro", "Ubuntu-26.04"],
    ["keepalive", "--supervise"],
    ["kube"],
    ["kube", "setup"],
    ["kube", "setup", "--provider", "azure"],
    ["config"],
]


def test_every_command_is_listed():
    [sub] = [a for a in cli.build_parser()._actions if a.dest == "command"]
    assert {argv[0] for argv in EVERY_COMMAND} == set(sub.choices)


def machine_with_host(monkeypatch, host):
    """A provisioned machine, then BOSUN_HOST: its daemon.json has the default host."""
    runner = healthy_machine("Ubuntu-26.04")
    runner.out("diskpart", "DiskPart successfully compacted the virtual disk file.")
    monkeypatch.setattr("bosun.cli.SubprocessRunner", lambda **_k: runner)
    monkeypatch.setenv("BOSUN_HOST", host)
    return runner


def exposes_the_engine(runner):
    """Which of the two steps that expose it were run."""
    steps = ("write /etc/docker/daemon.json", "systemctl restart docker")
    return [step for step in steps if runner.ran(step)]


@pytest.mark.parametrize("argv", EVERY_COMMAND, ids=" ".join)
def test_only_up_refuses_an_unauthenticated_host(monkeypatch, capsys, tmp_path, argv):
    """The real flows run, so this also pins that no other command exposes the engine."""
    for var in ("HOME", "USERPROFILE", "LOCALAPPDATA"):
        monkeypatch.setenv(var, str(tmp_path))
    monkeypatch.setenv("BOSUN_VHDX", __file__)
    runner = machine_with_host(monkeypatch, "0.0.0.0")
    supervised = []
    monkeypatch.setattr(
        "bosun.keepalive.KeepAlive.supervise", lambda _self, name: supervised.append(name) or 0
    )

    rc = cli.main(argv)
    err = capsys.readouterr().err

    if argv[0] in ("up", "config"):
        assert rc == 2
        assert "allow_insecure_host" in err
        assert runner.calls == []
        return
    assert rc in (0, 1)
    assert err == ""
    assert runner.calls or supervised
    assert not log_path().exists()  # where --supervise reports a refused configuration
    assert exposes_the_engine(runner) == []


def test_up_with_the_opt_in_is_what_exposes_the_engine(monkeypatch, tmp_path):
    """The counterpart: the assertion above does see it when it happens."""
    for var in ("HOME", "USERPROFILE", "LOCALAPPDATA"):
        monkeypatch.setenv(var, str(tmp_path))
    runner = machine_with_host(monkeypatch, "0.0.0.0")
    monkeypatch.setenv("BOSUN_ALLOW_INSECURE_HOST", "1")
    assert cli.main(["up", "--no-prompt"]) == 0
    assert len(exposes_the_engine(runner)) == 2


@pytest.mark.parametrize(("opt_in", "warnings"), [("0", 1), ("1", 0)])
def test_status_warns_about_a_refused_host_without_failing(monkeypatch, capsys, opt_in, warnings):
    machine_with_host(monkeypatch, "0.0.0.0")
    monkeypatch.setenv("BOSUN_ALLOW_INSECURE_HOST", opt_in)
    assert cli.main(["status"]) == 0
    assert capsys.readouterr().out.count("warning: tcp://0.0.0.0:2375") == warnings


def test_up_warns_once_about_an_accepted_insecure_host(refused_host, monkeypatch, capsys):
    monkeypatch.setenv("BOSUN_ALLOW_INSECURE_HOST", "1")
    up_config(monkeypatch)
    out = capsys.readouterr().out
    assert out.count("warning:") == 1
    assert "tcp://0.0.0.0:2375" in out


def test_up_does_not_warn_by_default(monkeypatch, capsys):
    up_config(monkeypatch)
    assert "warning:" not in capsys.readouterr().out


def test_config_command_still_prints_with_a_refused_host(refused_host, capsys):
    assert cli.main(["config"]) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out)["engine"]["host"] == "0.0.0.0"
    assert "allow_insecure_host" in captured.err


def test_down_works_with_a_refused_host_but_not_with_a_typo(refused_host, monkeypatch):
    """A misspelt [distro] key could otherwise unregister the wrong distro."""
    calls = []
    monkeypatch.setattr("bosun.flows.down", lambda *_a, **_k: calls.append("down") or 0)
    assert cli.main(["down", "--yes"]) == 0
    pathlib.Path("bosun.toml").write_text('[distro]\nnmae = "Debian"\n', encoding="utf-8")
    assert cli.main(["down", "--yes"]) == 2
    assert calls == ["down"]


def test_unimplemented_engine_exits_nonzero(capsys):
    assert cli.main(["status", "--engine", "podman"]) == 1
    assert "not implemented" in capsys.readouterr().err


def test_version_flag(capsys):
    with pytest.raises(SystemExit) as exc:
        parse(["--version"])
    assert exc.value.code == 0
    assert "bosun" in capsys.readouterr().out


@pytest.mark.parametrize("clean_only", [[], ["--clean-only"]])
@pytest.mark.parametrize(("flag", "expected"), [([], False), (["--prune-all"], True)])
def test_prune_all_reaches_the_shrink_flow(monkeypatch, clean_only, flag, expected):
    seen = {}
    monkeypatch.setattr(cli.flows, "shrink", lambda *_a, **kwargs: seen.update(kwargs) or 0)
    assert cli.main(["shrink", *clean_only, *flag]) == 0
    assert seen["prune_all"] is expected
    assert seen["clean_only"] is bool(clean_only)


def test_shrink_help_says_what_prune_all_removes(capsys):
    with pytest.raises(SystemExit):
        parse(["shrink", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "stopped containers" in text
    assert "all images no container uses" in text


@pytest.mark.parametrize("broken", ["engine", "endpoint"])
def test_a_failed_up_reaches_the_shell_as_exit_one(monkeypatch, capsys, broken):
    runner = healthy_machine()
    monkeypatch.setattr("bosun.client.have", lambda _name: True)
    monkeypatch.setattr("bosun.cli.SubprocessRunner", lambda **_k: runner)
    if broken == "engine":
        runner.fail("docker info")
    else:

        def refuse(*_a, **_k):
            raise OSError("connection refused")

        monkeypatch.setattr("bosun.client.socket.create_connection", refuse)

    assert cli.main(["up", "--no-prompt"]) == 1

    shown = capsys.readouterr()
    assert "Done." not in shown.out
    assert {"engine": "not responding", "endpoint": "cannot reach"}[broken] in shown.out + shown.err
