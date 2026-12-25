"""The three-layer config stack, and the promise that no identity is baked in."""

from __future__ import annotations

import pathlib
import re
import tomllib

import pytest

from bosun.config import (
    DEFAULTS,
    ENV_OVERRIDES,
    Config,
    ConfigError,
    apply_env,
    check_toml,
    deep_merge,
    resolve,
)

ROOT = pathlib.Path(__file__).resolve().parent.parent

TOML = """\
[distro]
name = "Ubuntu-22.04"
user = "someone"

[engine]
expose = "tls"
tls_port = 2999

[tls]
org = "Example Org"
country = "SE"
"""


@pytest.fixture
def config_file(tmp_path):
    path = tmp_path / "bosun.toml"
    path.write_text(TOML, encoding="utf-8")
    return str(path)


def test_defaults_alone_are_a_working_config():
    cfg = resolve()
    assert cfg.distro_name == "Ubuntu-26.04"
    assert cfg.engine_name == "docker"
    assert cfg.endpoint == "tcp://127.0.0.1:2375"


def test_toml_overrides_defaults(config_file):
    cfg = resolve(config_file)
    assert cfg.distro_name == "Ubuntu-22.04"
    assert cfg.user == "someone"
    assert cfg.tls_enabled
    assert cfg.port == 2999


def test_toml_keys_left_unset_keep_their_defaults(config_file):
    cfg = resolve(config_file)
    assert cfg.context == DEFAULTS["client"]["context"]
    assert cfg.apt["retries"] == 3


def test_env_beats_toml(config_file):
    cfg = resolve(config_file, env={"BOSUN_DISTRO": "Debian", "BOSUN_USER": "other"})
    assert cfg.distro_name == "Debian"
    assert cfg.user == "other"


def test_flags_beat_env(config_file):
    cfg = resolve(
        config_file,
        overrides={"distro": {"name": "FromFlag"}},
        env={"BOSUN_DISTRO": "FromEnv"},
    )
    assert cfg.distro_name == "FromFlag"


def test_empty_env_var_is_ignored():
    cfg = resolve(env={"BOSUN_DISTRO": ""})
    assert cfg.distro_name == "Ubuntu-26.04"


def test_env_ints_are_cast():
    cfg = resolve(env={"BOSUN_PORT": "3000"})
    assert cfg.port == 3000


def test_non_numeric_port_env_is_rejected():
    with pytest.raises(ConfigError, match="BOSUN_PORT"):
        resolve(env={"BOSUN_PORT": "not-a-port"})


def test_missing_explicit_config_file_is_an_error(tmp_path):
    with pytest.raises(ConfigError):
        resolve(str(tmp_path / "nope.toml"))


def test_missing_file_named_by_the_environment_is_an_error(tmp_path, monkeypatch):
    monkeypatch.setenv("BOSUN_TOML", str(tmp_path / "nope.toml"))
    with pytest.raises(ConfigError, match=r"nope\.toml.*BOSUN_TOML"):
        resolve()


@pytest.mark.parametrize("word", ["1", "true", "YES", "On"])
def test_true_words_in_a_boolean_env_var(word):
    assert resolve(env={"BOSUN_KUBERNETES": word}).kubernetes["enabled"] is True


@pytest.mark.parametrize("word", ["0", "false", "NO", "Off"])
def test_false_words_in_a_boolean_env_var(word):
    assert resolve(env={"BOSUN_KEEPALIVE": word}).keepalive["enabled"] is False


def test_an_unknown_word_in_a_boolean_env_var_is_an_error():
    with pytest.raises(ConfigError, match=r"BOSUN_KEEPALIVE.*'enabled'"):
        resolve(env={"BOSUN_KEEPALIVE": "enabled"})


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('[engine]\nexpsoe = "tls"', "unknown key 'expsoe' in [engine] - did you mean 'expose'?"),
        ('[engnie]\nexpose = "tls"', "unknown section 'engnie' - did you mean 'engine'?"),
        ('expose = "tls"', "unknown top-level key 'expose' - did you mean [engine].expose?"),
        ('[client]\nexpose = "tls"', "unknown key 'expose' in [client] - did you mean [engine]"),
        ("[engine]\nzzz = 1", "unknown key 'zzz' in [engine]"),
        ('engine = "docker"', "[engine] must be a table - got 'docker'"),
        ("[[engine]]\nport = 1", "[engine] must be a table"),
        ('[keepalive]\nenabled = "no"', "[keepalive].enabled must be true or false - got 'no'"),
        ("[engine]\nport = true", "[engine].port must be an integer - got True"),
        ('[engine]\nport = "2375"', "[engine].port must be an integer - got '2375'"),
        ("[distro]\ninstall = 1", "[distro].install must be true or false - got 1"),
        ("[distro]\nuser = 1", "[distro].user must be a string - got 1"),
        ('[tls]\nsan_dns = "localhost"', "[tls].san_dns must be a list of strings"),
        ("[tls]\nsan_ip = [1]", "[tls].san_ip must be a list of strings"),
    ],
)
def test_a_mistake_in_the_file_is_an_error_naming_it(tmp_path, text, expected):
    path = tmp_path / "bosun.toml"
    path.write_text(text + "\n", encoding="utf-8")
    with pytest.raises(ConfigError) as exc:
        resolve(str(path))
    assert str(exc.value).startswith(f"{path}: ")
    assert expected in str(exc.value)
    assert "\n" not in str(exc.value)


def test_the_example_file_has_exactly_the_known_keys():
    example = tomllib.loads((ROOT / "bosun.toml.example").read_text(encoding="utf-8"))
    assert check_toml(example, None) == DEFAULTS


def test_the_readme_only_shows_known_keys():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    blocks = re.findall(r"^```toml\n(.*?)^```", readme, flags=re.MULTILINE | re.DOTALL)
    assert blocks
    for block in blocks:
        check_toml(tomllib.loads(block), None)


@pytest.mark.parametrize("doc", ["README.md", "src/bosun/cli.py"])
def test_every_env_var_is_documented(doc):
    named = set(re.findall(r"BOSUN_[A-Z_]+", (ROOT / doc).read_text(encoding="utf-8")))
    assert named >= {*ENV_OVERRIDES, "BOSUN_TOML"}


def test_missing_default_config_file_is_fine(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert resolve().distro_name == "Ubuntu-26.04"


@pytest.mark.parametrize("expose", ["ftp", "TCP ", ""])
def test_invalid_expose_mode_rejected(expose):
    with pytest.raises(ConfigError, match="expose"):
        resolve(overrides={"engine": {"expose": expose}})


@pytest.mark.parametrize("port", [0, 70000, "2375", True])
def test_invalid_port_rejected(port):
    with pytest.raises(ConfigError, match="port"):
        resolve(overrides={"engine": {"port": port}})


def test_blank_distro_name_rejected():
    with pytest.raises(ConfigError, match="distro"):
        resolve(overrides={"distro": {"name": "   "}})


# ── where plain tcp may listen ─────────────────────────────────────────────

LOOPBACK = ["127.0.0.1", "127.9.8.7", "::1", "[::1]", "0:0:0:0:0:0:0:1", "localhost", "LocalHost"]
NOT_LOOPBACK = ["0.0.0.0", "::", "192.0.2.1", "2001:db8::1", "::ffff:192.0.2.1", "host.example"]


def engine(**values):
    return resolve(overrides={"engine": values})


@pytest.mark.parametrize("host", LOOPBACK)
def test_plain_tcp_on_loopback_is_accepted(host):
    assert not engine(host=host).insecure_host


@pytest.mark.parametrize("host", [*NOT_LOOPBACK, "127.0.0.1.example", "localhost.example"])
def test_plain_tcp_elsewhere_is_refused(host):
    with pytest.raises(ConfigError) as exc:
        engine(host=host)
    for part in (host, "without authentication", '"tls"', "allow_insecure_host = true"):
        assert part in str(exc.value)


@pytest.mark.parametrize("host", NOT_LOOPBACK)
def test_the_opt_in_accepts_any_host(host):
    assert engine(host=host, allow_insecure_host=True).insecure_host


def test_the_opt_in_from_the_environment():
    env = {"BOSUN_HOST": "192.0.2.1", "BOSUN_ALLOW_INSECURE_HOST": "yes"}
    assert resolve(env=env).insecure_host
    with pytest.raises(ConfigError, match="allow_insecure_host"):
        resolve(env={**env, "BOSUN_ALLOW_INSECURE_HOST": "no"})


@pytest.mark.parametrize("mode", ["tls", "unix"])
def test_the_other_modes_accept_any_host(mode):
    assert not engine(expose=mode, host="0.0.0.0").insecure_host


@pytest.mark.parametrize("mode", ["tcp", "tls"])
@pytest.mark.parametrize("host", ["", "  ", "[]"])
def test_an_empty_host_is_refused_where_there_is_an_endpoint(tmp_path, mode, host):
    path = tmp_path / "bosun.toml"
    path.write_text(f'[engine]\nexpose = "{mode}"\nhost = "{host}"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match=r"\[engine\]\.host must not be empty"):
        resolve(str(path))


@pytest.mark.parametrize(
    ("host", "listen", "connect"),
    [
        ("127.0.0.1", "tcp://127.0.0.1:2376", "tcp://127.0.0.1:2376"),
        ("0.0.0.0", "tcp://0.0.0.0:2376", "tcp://127.0.0.1:2376"),
        ("::", "tcp://[::]:2376", "tcp://127.0.0.1:2376"),
        ("::1", "tcp://[::1]:2376", "tcp://[::1]:2376"),
        ("[2001:db8::1]", "tcp://[2001:db8::1]:2376", "tcp://[2001:db8::1]:2376"),
        ("host.example", "tcp://host.example:2376", "tcp://host.example:2376"),
    ],
)
def test_listen_and_connect_urls(host, listen, connect):
    cfg = engine(expose="tls", host=host)
    assert (cfg.listen_url, cfg.endpoint) == (listen, connect)


# ── the "nothing personal ships in the defaults" guarantees ────────────────


def test_default_tls_subject_carries_no_identity():
    """The shipped default must not name a person, employer or country."""
    cfg = resolve()
    assert cfg.subject("localhost") == "/O=bosun/CN=localhost"
    assert "/C=" not in cfg.subject("localhost")


def test_blank_org_and_country_are_omitted_entirely():
    cfg = resolve(overrides={"tls": {"org": "", "country": ""}})
    assert cfg.subject("x") == "/CN=x"


def test_subject_uses_configured_identity(config_file):
    assert resolve(config_file).subject("host") == "/C=SE/O=Example Org/CN=host"


def test_no_default_username():
    """A username baked into the defaults is exactly the leak to avoid."""
    assert resolve().user == ""
    assert DEFAULTS["distro"]["user"] == ""


def test_no_default_vhdx_path():
    assert resolve().vhdx["path"] == ""


# ── derived values ─────────────────────────────────────────────────────────


def test_endpoint_is_empty_in_unix_mode():
    assert resolve(overrides={"engine": {"expose": "unix"}}).endpoint == ""


def test_tls_mode_uses_the_tls_port():
    cfg = resolve(overrides={"engine": {"expose": "tls"}})
    assert cfg.port == cfg.engine["tls_port"]


def test_apt_flags_reflect_settings():
    flags = " ".join(resolve().apt_flags())
    assert "Acquire::ForceIPv4=true" in flags
    assert "Acquire::Retries=3" in flags

    off = " ".join(resolve(overrides={"apt": {"force_ipv4": False}}).apt_flags())
    assert "ForceIPv4" not in off


def test_deep_merge_does_not_mutate_its_inputs():
    base = {"a": {"b": 1}}
    deep_merge(base, {"a": {"c": 2}})
    assert base == {"a": {"b": 1}}


def test_apply_env_leaves_unrelated_vars_alone():
    data = apply_env(DEFAULTS, {"PATH": "/usr/bin", "BOSUN_CONTEXT": "mine"})
    assert data["client"]["context"] == "mine"


def test_config_is_frozen():
    with pytest.raises((AttributeError, TypeError)):
        Config().distro = {}
