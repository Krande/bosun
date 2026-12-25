"""docker CLI plugin wiring.

`docker compose` and `docker buildx` are not subcommands of the docker CLI —
they are separate executables it discovers in a plugins directory. pixi installs
them onto PATH as standalone commands, so `docker-compose` works while
`docker compose` fails with "unknown command". Since bosun is what installs
them, that half-wired state was bosun's to fix.

bosun adds the directory they already occupy to the client's plugin search path
rather than copying them into the client's own plugins directory. A copy goes
stale when the original is updated, and it assumes the copy will be executable
from its new location, which is not a safe assumption on every Windows install.
"""

from __future__ import annotations

import json
import os
import stat

import pytest

from bosun import client
from bosun.config import resolve
from bosun.engines import DOCKER
from bosun.exec import DryRunRunner, Result
from fakes import FakeRunner

METADATA = json.dumps({"SchemaVersion": "0.1.0", "Vendor": "Docker Inc.", "Version": "v0.37.1"})


@pytest.fixture
def fake_binaries(tmp_path, monkeypatch):
    """Put plugin-looking executables on a fake PATH."""
    bin_dir = tmp_path / "installer" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    binaries = {}
    for name in ("docker-buildx", "docker-compose"):
        path = bin_dir / f"{name}.exe"
        path.write_bytes(b"binary contents")
        binaries[name] = str(path)
    monkeypatch.setattr("bosun.client.shutil.which", lambda n: binaries.get(n))
    return bin_dir


def responding(runner=None):
    return (runner or FakeRunner()).out("docker-cli-plugin-metadata", METADATA)


def config_of(home):
    return json.loads((home / ".docker" / "config.json").read_text(encoding="utf-8"))


def test_the_installer_directory_is_added_to_the_search_path(tmp_path, fake_binaries):
    home = tmp_path / "home"
    wired = client.wire_plugins(responding(), resolve(), DOCKER, lambda _: None, home)

    assert sorted(wired) == ["docker-buildx", "docker-compose"]
    assert config_of(home)["cliPluginsExtraDirs"] == [str(fake_binaries)]


def test_nothing_is_copied(tmp_path, fake_binaries):
    """A copy goes stale, and may not be executable from its new location."""
    home = tmp_path / "home"
    client.wire_plugins(responding(), resolve(), DOCKER, lambda _: None, home)
    assert not (home / ".docker" / "cli-plugins").exists()


def test_existing_config_keys_survive(tmp_path, fake_binaries):
    """config.json also holds registry credentials; clobbering it logs you out."""
    home = tmp_path / "home"
    path = home / ".docker" / "config.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({"auths": {"registry.example": {"auth": "c2VjcmV0"}}, "currentContext": "bosun"})
    )

    client.wire_plugins(responding(), resolve(), DOCKER, lambda _: None, home)

    config = config_of(home)
    assert config["auths"] == {"registry.example": {"auth": "c2VjcmV0"}}
    assert config["currentContext"] == "bosun"
    assert config["cliPluginsExtraDirs"] == [str(fake_binaries)]


def test_an_existing_extra_dir_is_preserved(tmp_path, fake_binaries):
    home = tmp_path / "home"
    path = home / ".docker" / "config.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"cliPluginsExtraDirs": ["/somewhere/else"]}))

    client.wire_plugins(responding(), resolve(), DOCKER, lambda _: None, home)

    assert config_of(home)["cliPluginsExtraDirs"] == ["/somewhere/else", str(fake_binaries)]


def test_rewiring_is_a_noop(tmp_path, fake_binaries):
    home = tmp_path / "home"
    client.wire_plugins(responding(), resolve(), DOCKER, lambda _: None, home)
    before = (home / ".docker" / "config.json").read_text(encoding="utf-8")

    logs: list[str] = []
    client.wire_plugins(responding(), resolve(), DOCKER, logs.append, home)

    assert (home / ".docker" / "config.json").read_text(encoding="utf-8") == before
    assert not any("wired" in line for line in logs)


def test_a_binary_that_fails_the_handshake_is_not_wired(tmp_path, fake_binaries):
    runner = FakeRunner().on("docker-cli-plugin-metadata", Result(1, "", "unknown command"))
    logs: list[str] = []
    home = tmp_path / "home"

    assert client.wire_plugins(runner, resolve(), DOCKER, logs.append, home) == []
    assert not (home / ".docker").exists()
    assert any("handshake" in line for line in logs)


def test_non_json_metadata_is_rejected(tmp_path, fake_binaries):
    runner = FakeRunner().out("docker-cli-plugin-metadata", "not json at all")
    assert client.wire_plugins(runner, resolve(), DOCKER, lambda _: None, tmp_path) == []


def test_json_without_a_schema_version_is_rejected(tmp_path, fake_binaries):
    runner = FakeRunner().out("docker-cli-plugin-metadata", json.dumps({"Vendor": "someone"}))
    assert client.wire_plugins(runner, resolve(), DOCKER, lambda _: None, tmp_path) == []


def test_a_binary_absent_from_path_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr("bosun.client.shutil.which", lambda _n: None)
    assert client.wire_plugins(responding(), resolve(), DOCKER, lambda _: None, tmp_path) == []


def test_wiring_can_be_switched_off(tmp_path, fake_binaries):
    cfg = resolve(overrides={"client": {"wire_plugins": False}})
    assert client.wire_plugins(responding(), cfg, DOCKER, lambda _: None, tmp_path) == []
    assert not (tmp_path / ".docker").exists()


def write_config(home, raw: bytes):
    path = home / ".docker" / "config.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(raw)
    return path


def assert_left_alone(home, path, raw, runner=None):
    """Nothing wired, file untouched, one warning that does not quote the file."""
    logs: list[str] = []
    assert client.wire_plugins(runner or responding(), resolve(), DOCKER, logs.append, home) == []

    assert path.read_bytes() == raw
    assert [p.name for p in path.parent.iterdir()] == ["config.json"]
    assert len(logs) == 1
    assert "warning" in logs[0]
    assert str(path) in logs[0]
    assert "not wired" in logs[0]
    assert "c2VjcmV0" not in logs[0]


@pytest.mark.parametrize(
    "raw",
    [
        b'{"auths": {"registry.example": {"auth": "c2VjcmV0"}},}',
        b'{"auth": "c2VjcmV0", "name": "\xe6"}',
        '{"auth": "c2VjcmV0"}'.encode("utf-16"),
        b'["c2VjcmV0"]',
        b"null",
        b"[" * 200_000,
    ],
    ids=["not-json", "not-utf8", "utf16", "list", "null", "too-deep"],
)
def test_a_config_that_cannot_be_understood_is_left_alone(tmp_path, fake_binaries, raw):
    """It may hold registry logins; replacing it would discard them."""
    home = tmp_path / "home"
    assert_left_alone(home, write_config(home, raw), raw)


def test_an_unreadable_config_is_left_alone(tmp_path, fake_binaries, monkeypatch):
    home = tmp_path / "home"
    raw = b'{"auth": "c2VjcmV0"}'
    path = write_config(home, raw)

    def denied(*_a, **_k):
        raise PermissionError(13, "Permission denied")

    with monkeypatch.context() as patch:
        patch.setattr("pathlib.Path.read_text", denied)
        patch.setattr("pathlib.Path.read_bytes", denied)
        logs: list[str] = []
        assert client.wire_plugins(responding(), resolve(), DOCKER, logs.append, home) == []

    assert path.read_bytes() == raw
    assert len(logs) == 1 and str(path) in logs[0]


@pytest.mark.parametrize("value", ["/c2VjcmV0", {"a": 1}, 7, False, ["/ok", 7]])
def test_extra_dirs_of_the_wrong_type_are_left_alone(tmp_path, fake_binaries, value):
    home = tmp_path / "home"
    raw = json.dumps({"cliPluginsExtraDirs": value}).encode()
    assert_left_alone(home, write_config(home, raw), raw)


def test_a_bad_config_gets_the_same_warning_under_dry_run(tmp_path, fake_binaries):
    home = tmp_path / "home"
    raw = b"{ c2VjcmV0"
    assert_left_alone(home, write_config(home, raw), raw, DryRunRunner(responding()))


def test_null_extra_dirs_count_as_unset(tmp_path, fake_binaries):
    home = tmp_path / "home"
    write_config(home, b'{"cliPluginsExtraDirs": null, "currentContext": "x"}')
    client.wire_plugins(responding(), resolve(), DOCKER, lambda _: None, home)
    assert config_of(home) == {"cliPluginsExtraDirs": [str(fake_binaries)], "currentContext": "x"}


def test_a_byte_order_mark_does_not_lose_the_config(tmp_path, fake_binaries):
    home = tmp_path / "home"
    write_config(home, b'\xef\xbb\xbf{"auths": {"registry.example": {}}}')
    client.wire_plugins(responding(), resolve(), DOCKER, lambda _: None, home)
    assert config_of(home) == {
        "auths": {"registry.example": {}},
        "cliPluginsExtraDirs": [str(fake_binaries)],
    }


@pytest.mark.parametrize("raw", [b"", b" \n", b"\xef\xbb\xbf"])
def test_an_empty_config_is_filled_in(tmp_path, fake_binaries, raw):
    home = tmp_path / "home"
    write_config(home, raw)
    client.wire_plugins(responding(), resolve(), DOCKER, lambda _: None, home)
    assert config_of(home) == {"cliPluginsExtraDirs": [str(fake_binaries)]}


def test_a_failed_write_keeps_the_old_config(tmp_path, fake_binaries, monkeypatch):
    home = tmp_path / "home"
    raw = b'{"auth": "c2VjcmV0"}'
    path = write_config(home, raw)

    def locked(*_a, **_k):
        raise PermissionError(13, "in use")

    monkeypatch.setattr("os.replace", locked)
    assert_left_alone(home, path, raw)


def test_an_interrupted_write_keeps_the_old_config(tmp_path, fake_binaries, monkeypatch):
    home = tmp_path / "home"
    raw = b'{"auth": "c2VjcmV0"}'
    path = write_config(home, raw)

    def interrupted(*_a, **_k):
        raise KeyboardInterrupt

    monkeypatch.setattr("os.replace", interrupted)
    with pytest.raises(KeyboardInterrupt):
        client.wire_plugins(responding(), resolve(), DOCKER, lambda _: None, home)

    assert path.read_bytes() == raw
    assert [p.name for p in path.parent.iterdir()] == ["config.json"]


def test_a_read_only_config_is_not_replaced(tmp_path, fake_binaries, monkeypatch):
    """os.replace needs no permission on the file itself, so it has to be checked."""
    home = tmp_path / "home"
    raw = b'{"auth": "c2VjcmV0"}'
    path = write_config(home, raw)
    monkeypatch.setattr("os.access", lambda *_a, **_k: False)
    assert_left_alone(home, path, raw)


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
@pytest.mark.parametrize("mode", [0o600, 0o640])
def test_the_file_mode_is_kept(tmp_path, fake_binaries, mode):
    home = tmp_path / "home"
    path = write_config(home, b"{}")
    path.chmod(mode)
    client.wire_plugins(responding(), resolve(), DOCKER, lambda _: None, home)
    assert "cliPluginsExtraDirs" in config_of(home)
    assert stat.S_IMODE(path.stat().st_mode) == mode


def symlink(link, target):
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks are not available here")


def test_a_symlinked_config_is_updated_at_its_target(tmp_path, fake_binaries):
    home = tmp_path / "home"
    target = tmp_path / "elsewhere" / "real.json"
    target.parent.mkdir()
    target.write_text('{"currentContext": "x"}')
    link = home / ".docker" / "config.json"
    link.parent.mkdir(parents=True)
    symlink(link, target)

    client.wire_plugins(responding(), resolve(), DOCKER, lambda _: None, home)

    assert link.is_symlink()
    assert json.loads(target.read_text()) == {
        "currentContext": "x",
        "cliPluginsExtraDirs": [str(fake_binaries)],
    }


def test_a_dangling_symlink_is_left_alone(tmp_path, fake_binaries):
    """The config exists somewhere that is not available now; do not start a new one."""
    home = tmp_path / "home"
    target = tmp_path / "gone.json"
    link = home / ".docker" / "config.json"
    link.parent.mkdir(parents=True)
    symlink(link, target)
    logs: list[str] = []

    assert client.wire_plugins(responding(), resolve(), DOCKER, logs.append, home) == []

    assert link.is_symlink() and not target.exists()
    assert len(logs) == 1 and str(link) in logs[0]


def test_the_handshake_probe_is_read_only():
    """It runs under --dry-run, so its result must be real rather than synthetic."""
    runner = responding()
    client.is_plugin(runner, "docker-buildx")
    assert runner.marked_read_only("docker-cli-plugin-metadata")


def test_dry_run_writes_nothing(tmp_path, fake_binaries):
    home = tmp_path / "home"
    runner = DryRunRunner(responding())
    logs: list[str] = []

    wired = client.wire_plugins(runner, resolve(), DOCKER, logs.append, home)

    assert sorted(wired) == ["docker-buildx", "docker-compose"]
    assert not (home / ".docker").exists(), "dry run must not touch the filesystem"
    assert any("[dry-run]" in line for line in logs)


def test_the_engine_declares_its_plugins():
    assert "docker-buildx" in DOCKER.cli_plugins
    assert "docker-compose" in DOCKER.cli_plugins


def test_buildx_is_installed_alongside_the_cli():
    """It was missing from the install list, so `docker buildx` had nothing to find."""
    assert "docker-buildx" in DOCKER.host_cli_packages
