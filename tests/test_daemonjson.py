"""daemon.json state: merge rather than clobber, and only write when needed."""

from __future__ import annotations

import json

import pytest

from bosun import daemonjson
from bosun.config import resolve
from bosun.engines import DOCKER
from bosun.exec import BosunError


def cfg(**engine):
    return resolve(overrides={"engine": engine} if engine else None)


def test_tcp_mode_exposes_unix_and_loopback():
    want = daemonjson.desired(cfg(), DOCKER)
    assert want["hosts"] == ["unix:///var/run/docker.sock", "tcp://127.0.0.1:2375"]
    assert "tlsverify" not in want


def test_unix_mode_exposes_nothing_to_windows():
    want = daemonjson.desired(cfg(expose="unix"), DOCKER)
    assert want == {"hosts": ["unix:///var/run/docker.sock"]}


def test_tls_mode_uses_the_tls_port_and_cert_paths():
    want = daemonjson.desired(cfg(expose="tls"), DOCKER)
    assert "tcp://127.0.0.1:2376" in want["hosts"]
    assert want["tlsverify"] is True
    assert want["tlscacert"].endswith("/ca.pem")
    assert want["tlskey"].endswith("/server-key.pem")


def test_tls_binds_to_the_configured_host_not_everything():
    """A daemon on 0.0.0.0 is reachable from any network the laptop joins."""
    want = daemonjson.desired(cfg(expose="tls"), DOCKER)
    assert not any("0.0.0.0" in h for h in want["hosts"])


def test_a_wildcard_bind_is_written_as_configured():
    """Clients connect to loopback, but the daemon still has to bind the wildcard."""
    want = daemonjson.desired(cfg(expose="tls", host="0.0.0.0"), DOCKER)
    assert "tcp://0.0.0.0:2376" in want["hosts"]


def test_ipv6_hosts_are_bracketed():
    assert "tcp://[::1]:2375" in daemonjson.desired(cfg(host="::1"), DOCKER)["hosts"]


def test_merge_preserves_unmanaged_keys():
    current = {
        "registry-mirrors": ["https://mirror.example"],
        "data-root": "/mnt/big",
        "hosts": ["unix:///var/run/docker.sock"],
    }
    merged = daemonjson.merge(current, daemonjson.desired(cfg(), DOCKER))
    assert merged["registry-mirrors"] == ["https://mirror.example"]
    assert merged["data-root"] == "/mnt/big"
    assert "tcp://127.0.0.1:2375" in merged["hosts"]


def test_switching_away_from_tls_removes_the_tls_keys():
    """Leftover tls* keys make the daemon demand certs the client stopped sending."""
    tls_state = daemonjson.merge({}, daemonjson.desired(cfg(expose="tls"), DOCKER))
    back_to_tcp = daemonjson.merge(tls_state, daemonjson.desired(cfg(), DOCKER))
    assert "tlsverify" not in back_to_tcp
    assert "tlscacert" not in back_to_tcp


def test_no_update_needed_when_already_correct():
    """The guard that stops `bosun up` restarting the engine on every run."""
    rendered = daemonjson.render("", cfg(), DOCKER)
    assert not daemonjson.needs_update(rendered, cfg(), DOCKER)


def test_update_needed_when_port_changes():
    rendered = daemonjson.render("", cfg(), DOCKER)
    assert daemonjson.needs_update(rendered, cfg(port=2999), DOCKER)


MARKED = {
    "utf-8": b"\xef\xbb\xbf",
    "utf-16-le": b"\xff\xfe",
    "utf-16-be": b"\xfe\xff",
}


@pytest.mark.parametrize("encoding", MARKED)
@pytest.mark.parametrize("text", ["{}", '{"data-root": "/d\u00f8/\u65e5"}'])
def test_a_byte_order_mark_is_accepted(encoding, text):
    raw = MARKED[encoding] + text.encode(encoding)
    assert daemonjson.parse(raw) == json.loads(text)


@pytest.mark.parametrize("encoding", MARKED)
def test_a_mark_alone_does_not_need_an_update(encoding):
    raw = MARKED[encoding] + daemonjson.render("", cfg(), DOCKER).encode(encoding)
    assert not daemonjson.needs_update(raw, cfg(), DOCKER)


@pytest.mark.parametrize("raw", [b"", b" \r\n", b"null", *MARKED.values()])
def test_what_docker_reads_as_no_settings_is_empty(raw):
    assert daemonjson.parse(raw) == {}


def test_duplicate_keys_count_as_they_do_for_docker():
    assert daemonjson.parse(b'{"data-root": "/a", "data-root": "/b"}') == {"data-root": "/b"}
    raw = b'{"log-opts": {"a": "1", "b": "1"}, "log-opts": {"b": "2"}}'
    assert daemonjson.parse(raw) == {"log-opts": {"a": "1", "b": "2"}}


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (b"{not json", "line 1 column 2"),
        (b'\n{\n  "debug": true,\n  oops\n}', "line 4 column 3"),
        (b'\xef\xbb\xbf{"debug" true}', "line 1 column 10"),
        (b"[1, 2]", "not a JSON object"),
        (b'{"a": NaN}', "NaN"),
        (b'{\n"data-root": "/d\xf8"}', "UTF-8 text: line 2 column 17"),
        ('{"a": 1}'.encode("utf-16-le"), "line 1 column 2"),
        (b"\xff\xfe" + '{"a": 1}'.encode("utf-16-le") + b"\n", "UTF-16-LE text: line 1 column 9"),
    ],
)
def test_other_content_is_an_error_that_says_where(raw, reason):
    for call in (daemonjson.needs_update, daemonjson.render):
        with pytest.raises(BosunError) as caught:
            call(raw, cfg(), DOCKER)
        assert DOCKER.daemon_json in str(caught.value)
        assert reason in str(caught.value)


def test_render_is_valid_json():
    parsed = json.loads(daemonjson.render('{"data-root": "/mnt/big"}', cfg(), DOCKER))
    assert parsed["data-root"] == "/mnt/big"
    assert parsed["hosts"]


def test_systemd_override_blanks_exec_start_first():
    """Without the empty ExecStart= line systemd appends rather than replaces."""
    override = daemonjson.systemd_override(DOCKER)
    assert "ExecStart=\nExecStart=/usr/bin/dockerd" in override
    assert "-H fd://" not in override
