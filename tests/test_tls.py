"""TLS mode, run for real: the scripts go through bash and openssl in a temp dir.

A scripted runner would accept any script, including one bash cannot parse, so
these tests execute what production sends into the distro. Only two things are
replaced: ``wsl.exe ... --`` is cut off the front of the command, and ``chown``
is a no-op, because the tests do not run as root.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys

import pytest

from bosun import daemonjson, flows, tls
from bosun.config import resolve
from bosun.engines import DOCKER
from bosun.exec import BosunError, DryRunRunner, SubprocessRunner, Wsl
from fakes import FakeRunner, healthy_machine

KEYS = ("ca-key.pem", "server-key.pem", "key.pem")
CERTS = ("ca.pem", "server-cert.pem", "cert.pem")

# Not skipped for a missing tool in CI, where that would hide the whole file.
needs_openssl = pytest.mark.skipif(
    sys.platform != "linux"
    or not (os.environ.get("CI") or (shutil.which("bash") and shutil.which("openssl"))),
    reason="needs a native bash and openssl",
)


class LocalRunner(FakeRunner):
    """Runs commands that mention ``root`` locally, answers the rest from rules."""

    def __init__(self, root, rules=None):
        super().__init__(rules)
        self.root = str(root)
        # Shell source put in front of each script, to make one of its steps fail.
        self.sabotage = ""

    def run(self, cmd, *, display=None, **kwargs):
        scripted = super().run(cmd, display=display, **kwargs)
        if self.root not in (display or " ".join(cmd)):
            return scripted
        local = list(cmd[cmd.index("--") + 1 :])
        if self.sabotage:
            local[-1] = local[-1].replace(
                "| base64 -d |", f"| {{ echo '{self.sabotage}'; base64 -d; }} |"
            )
        return SubprocessRunner().run(local, **kwargs)


def local_distro(base, monkeypatch):
    """Prepare the environment the scripts run in, and name the distro's root."""
    home = base / "linux-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    # An exported function rather than a stub on PATH: a login shell resets PATH.
    monkeypatch.setenv("BASH_FUNC_chown%%", "() { :; }")
    # `openssl x509` loads the system's CA bundle on every call, for nothing: the
    # scripts only trust ca.pem. Without it a call takes 5 ms instead of 27.
    monkeypatch.setenv("SSL_CERT_FILE", os.devnull)
    return base / "distro"


@pytest.fixture
def root(tmp_path, monkeypatch):
    return local_distro(tmp_path, monkeypatch)


def config(root, *, host="127.0.0.1", **settings):
    return resolve(
        overrides={
            "engine": {"expose": "tls", "host": host},
            "tls": {"dir": str(root / "ssl"), "key_bits": 2048, **settings},
        }
    )


class Machine:
    """One distro directory, and the log of what bosun did to it."""

    def __init__(self, root, **settings):
        self.root = root
        self.runner = LocalRunner(root)
        self.wsl = Wsl(self.runner, "Ubuntu-24.04")
        self.log: list[str] = []
        self.configure(**settings)

    def configure(self, **settings):
        self.cfg = config(self.root, **settings)
        self.ssl = self.root.__class__(self.cfg.tls["dir"])

    def generate(self):
        self.log.clear()
        return tls.generate(self.wsl, self.cfg, self.log.append)

    def loaded(self):
        tls.mark_loaded(self.wsl, self.cfg, self.log.append)

    def export(self, home):
        return tls.export_to_windows(self.wsl, self.cfg, DOCKER, self.log.append, home)

    def files(self):
        return {p.name: p.read_bytes() for p in self.ssl.iterdir()}

    def changed(self, before):
        now = self.files()
        return {n for n in (*KEYS, *CERTS) if now.get(n) != before.get(n)}

    def openssl(self, *args):
        res = subprocess.run(["openssl", *args], cwd=self.ssl, capture_output=True, text=True)
        assert res.returncode == 0, res.stderr
        return res.stdout

    def text(self, cert):
        return self.openssl(
            "x509", "-in", cert, "-noout", "-text", "-nameopt", "RFC2253,-esc_msb,utf8"
        )

    def assert_sound(self):
        self.openssl("verify", "-CAfile", "ca.pem", "-purpose", "sslserver", "server-cert.pem")
        self.openssl("verify", "-CAfile", "ca.pem", "-purpose", "sslclient", "cert.pem")
        for cert, key in zip(CERTS, KEYS, strict=True):
            public = self.openssl("x509", "-in", cert, "-noout", "-pubkey")
            assert public == self.openssl("pkey", "-in", key, "-pubout")
        for key in KEYS:
            assert stat.S_IMODE((self.ssl / key).stat().st_mode) == 0o600
        assert self.ssl.stat().st_mode & 0o777 == 0o700
        assert not (self.ssl / ".new").exists()


@pytest.fixture(scope="module")
def pristine(tmp_path_factory):
    """A sound set, made once because generating keys is what takes the time.

    Only ever copied from. ``spare-key.pem`` beside it matches no certificate.
    """
    base = tmp_path_factory.mktemp("pristine")
    with pytest.MonkeyPatch.context() as monkeypatch:
        # Set up before conftest's per-test isolation, so it needs its own.
        monkeypatch.setenv("APPDATA", str(base))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(base))
        monkeypatch.delenv("BOSUN_TOML", raising=False)
        monkeypatch.chdir(base)
        m = Machine(local_distro(base, monkeypatch))
        assert m.generate() is True
        m.loaded()
        m.openssl("genrsa", "-out", str(m.root / "spare-key.pem"), "2048")
    return m.root


@pytest.fixture
def machine(root, pristine):
    """A machine with its own copy of the sound set, file modes included."""
    m = Machine(root)
    shutil.copytree(pristine / "ssl", m.ssl)
    return m


# ── the certificates ───────────────────────────────────────────────────────


@needs_openssl
def test_first_run_creates_a_sound_set(root):
    m = Machine(root)
    assert m.generate() is True
    assert m.log == ["creating a CA and TLS certificates"]
    m.assert_sound()


@needs_openssl
def test_second_run_changes_nothing_and_costs_one_call(machine):
    before = machine.files()
    calls = len(machine.runner.calls)
    assert machine.generate() is False
    assert machine.files() == before
    assert len(machine.runner.calls) == calls + 1


@needs_openssl
@pytest.mark.parametrize(
    "settings",
    [
        {"san_dns": ["localhost", "box.example"]},
        {"san_ip": ["127.0.0.1", "192.0.2.7"]},
        {"host": "192.0.2.7"},
        {"server_cn": "box.example"},
        {"org": "other"},
        {"cert_days": 400},
    ],
)
def test_changed_settings_are_signed_with_the_same_ca_and_keys(machine, settings):
    before = machine.files()
    machine.configure(**settings)
    assert machine.generate() is True
    assert machine.changed(before) == {"server-cert.pem", "cert.pem"}
    machine.assert_sound()
    machine.loaded()
    assert machine.generate() is False


@needs_openssl
def test_a_new_san_is_in_the_certificate(machine):
    machine.configure(san_dns=["box.example"], host="[2001:db8::1]")
    machine.generate()
    text = machine.text("server-cert.pem")
    assert "DNS:box.example" in text
    assert "IP Address:2001:DB8:0:0:0:0:0:1" in text


@needs_openssl
def test_a_nearly_expired_certificate_is_renewed(machine):
    machine.openssl("req", "-new", "-key", "server-key.pem", "-subj", "/CN=x", "-out", "r.csr")
    machine.openssl(
        *("x509", "-req", "-in", "r.csr", "-CA", "ca.pem", "-CAkey", "ca-key.pem"),
        *("-set_serial", "7", "-days", "5", "-out", "server-cert.pem"),
    )
    before = machine.files()
    assert machine.generate() is True
    assert "server-cert.pem has expired or expires soon" in machine.log[0]
    assert machine.changed(before) == {"server-cert.pem", "cert.pem"}
    machine.assert_sound()


@needs_openssl
def test_a_short_lifetime_does_not_cause_a_renewal_on_every_run(machine):
    """A 20-day certificate is always inside a fixed 30-day margin."""
    machine.configure(cert_days=20)
    assert machine.generate() is True
    machine.loaded()
    assert machine.generate() is False


@needs_openssl
def test_a_nearly_expired_ca_is_replaced_and_logged(machine):
    machine.openssl(
        *("req", "-x509", "-new", "-key", "ca-key.pem", "-subj", "/CN=bosun-ca"),
        *("-days", "5", "-out", "ca.pem"),
    )
    before = machine.files()
    assert machine.generate() is True
    assert "making a new CA: ca.pem has expired or expires soon" in machine.log[0]
    assert machine.changed(before) == set(CERTS)
    machine.assert_sound()


@needs_openssl
@pytest.mark.parametrize("key", ["server-key.pem", "key.pem"])
@pytest.mark.parametrize("damage", ["missing", "empty", "mismatched"])
def test_a_bad_key_is_repaired_with_the_same_ca(machine, pristine, key, damage):
    before = machine.files()
    if damage == "missing":
        (machine.ssl / key).unlink()
    elif damage == "empty":
        (machine.ssl / key).write_text("")
    else:
        shutil.copy(pristine / "spare-key.pem", machine.ssl / key)
    assert machine.generate() is True
    assert machine.changed(before) == {key, "server-cert.pem", "cert.pem"}
    machine.assert_sound()


@needs_openssl
@pytest.mark.parametrize("damage", ["missing", "mismatched"])
def test_a_ca_without_its_key_is_replaced(machine, pristine, damage):
    before = machine.files()
    if damage == "missing":
        (machine.ssl / "ca-key.pem").unlink()
    else:
        shutil.copy(pristine / "spare-key.pem", machine.ssl / "ca-key.pem")
    assert machine.generate() is True
    assert "making a new CA" in machine.log[0]
    assert machine.changed(before) == {"ca-key.pem", *CERTS}
    machine.assert_sound()


@needs_openssl
def test_a_certificate_from_another_ca_is_replaced(machine):
    machine.openssl(
        *("req", "-x509", "-new", "-key", "server-key.pem", "-subj", "/CN=localhost"),
        *("-days", "900", "-out", "server-cert.pem"),
    )
    assert machine.generate() is True
    assert "does not verify" in machine.log[0]
    machine.assert_sound()


@needs_openssl
def test_a_set_without_a_signature_file_is_signed_once(machine):
    """What an earlier version left behind: nothing says which SANs it has."""
    (machine.ssl / "signed.sha256").unlink()
    before = machine.files()
    assert machine.generate() is True
    assert machine.changed(before) == {"server-cert.pem", "cert.pem"}
    machine.loaded()
    assert machine.generate() is False


# ── failures ───────────────────────────────────────────────────────────────


@needs_openssl
@pytest.mark.parametrize(
    "sabotage",
    [
        # Writing the extension files fails.
        "printf() { return 1; }",
        # The second certificate cannot be signed.
        'openssl() { case "$*" in *client_ext.cnf*) return 1;; esac; command openssl "$@"; }',
        # openssl reports success but signs without the wanted extensions.
        'openssl() { case "$*" in *client_ext.cnf*) : > cert.pem;; *) command openssl "$@";; esac; }',
    ],
    ids=["write", "sign", "unusable"],
)
def test_a_failure_leaves_the_set_in_use_alone(machine, sabotage):
    before = machine.files()
    machine.configure(san_dns=["box.example"])
    machine.runner.sabotage = sabotage
    with pytest.raises(BosunError, match="TLS setup"):
        machine.generate()
    assert machine.files() == before

    machine.runner.sabotage = ""
    assert machine.generate() is True
    machine.assert_sound()


@needs_openssl
def test_nothing_is_signed_when_the_extension_file_cannot_be_written(machine):
    machine.configure(san_dns=["box.example"])
    trace = machine.root / "trace"
    machine.runner.sabotage = (
        f'printf() {{ return 1; }}; openssl() {{ echo "$1" >> {trace}; command openssl "$@"; }}'
    )
    with pytest.raises(BosunError):
        machine.generate()
    assert "req" not in trace.read_text().split()


@needs_openssl
def test_a_move_cut_short_is_repaired_by_the_next_run(machine):
    machine.configure(san_dns=["box.example"])
    machine.runner.sabotage = (
        'mv() { case "$*" in *" cert.pem") return 1;; esac; command mv "$@"; }'
    )
    with pytest.raises(BosunError):
        machine.generate()
    machine.runner.sabotage = ""
    assert machine.generate() is True
    machine.assert_sound()


@needs_openssl
def test_a_directory_that_cannot_be_created_is_an_error(root):
    root.mkdir()
    (root / "ssl").write_text("a file")
    with pytest.raises(BosunError, match="TLS setup"):
        Machine(root).generate()


def test_a_failed_check_does_not_replace_the_ca(root):
    """An unanswered probe says nothing about the CA, so nothing may be signed."""
    runner = FakeRunner()  # answers everything with success and no output
    with pytest.raises(BosunError, match="could not check"):
        tls.generate(Wsl(runner, "Ubuntu-24.04"), config(root), lambda _: None)
    assert len(runner.calls) == 1


@needs_openssl
def test_keys_are_never_readable_by_others(root):
    """Checked right after each openssl call, under a permissive umask."""
    m = Machine(root)
    trace = root.parent / "modes"
    m.runner.sabotage = (
        'umask 000; openssl() { command openssl "$@"; rc=$?; '
        f'find {root} -name "*key.pem" -printf "%m\\n" >> {trace}; return $rc; }}'
    )
    m.generate()
    assert set(trace.read_text().split()) == {"600"}


@needs_openssl
def test_no_key_content_is_shown(root, tmp_path, capsys):
    m = Machine(root)
    m.generate()
    m.export(tmp_path / "home")
    shown = "\n".join([*m.log, *m.runner.displays, *capsys.readouterr()])
    assert "PRIVATE KEY" not in shown
    for key in KEYS:
        assert (m.ssl / key).read_text().splitlines()[1] not in shown


# ── names ──────────────────────────────────────────────────────────────────


@needs_openssl
@pytest.mark.parametrize("org", ["A/B", "it's $HOME `id`", "a+b=c", "back\\slash", "Blåbær"])
def test_odd_characters_in_the_organisation(machine, org):
    # Without a CA certificate all three are made again, from the existing keys.
    (machine.ssl / "ca.pem").unlink()
    machine.configure(org=org)
    machine.generate()
    escaped = org.replace("\\", "\\\\").replace("+", "\\+")
    for cert in CERTS:
        assert f",O={escaped}\n" in machine.text(cert)
    machine.assert_sound()


@needs_openssl
def test_odd_characters_in_the_directory(root, tmp_path):
    m = Machine(root, dir=str(root / "it's a $dir; x"))
    m.generate()
    m.loaded()
    m.assert_sound()
    assert m.generate() is False
    assert (m.export(tmp_path / "home") / "ca.pem").read_bytes() == m.files()["ca.pem"]


@pytest.mark.parametrize(
    ("host", "line"),
    [
        ("192.0.2.7", "IP.2 = 192.0.2.7"),
        ("2001:db8::1", "IP.2 = 2001:db8::1"),
        ("[2001:db8::1]", "IP.2 = 2001:db8::1"),
        ("box.example", "DNS.2 = box.example"),
    ],
)
def test_a_specific_host_is_a_san(root, host, line):
    assert line in tls.openssl_config(config(root, host=host)).splitlines()


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "[::]", "127.0.0.1", "LOCALHOST"])
def test_a_wildcard_or_listed_host_is_not_added(root, host):
    conf = tls.openssl_config(config(root, host=host))
    assert "DNS.2" not in conf
    assert "IP.2" not in conf


def test_a_listed_ipv6_host_is_recognised_in_another_spelling(root):
    conf = tls.openssl_config(config(root, host="[2001:db8::1]", san_ip=["2001:DB8:0::1"]))
    assert "IP.2" not in conf


# ── the export ─────────────────────────────────────────────────────────────


@needs_openssl
def test_the_exported_set_verifies_and_is_left_alone_the_second_time(machine, tmp_path):
    dest = machine.export(tmp_path / "home")
    assert {p.name for p in dest.iterdir()} == set(tls.CLIENT_FILES)
    machine.openssl("verify", "-CAfile", str(dest / "ca.pem"), str(dest / "cert.pem"))
    assert stat.S_IMODE((dest / "key.pem").stat().st_mode) == 0o600

    stamps = {p.name: p.stat().st_ino for p in dest.iterdir()}
    machine.export(tmp_path / "home")
    assert {p.name: p.stat().st_ino for p in dest.iterdir()} == stamps


@needs_openssl
def test_files_of_another_ca_are_kept_under_a_free_number(machine, tmp_path):
    dest = tmp_path / "home" / ".docker"
    dest.mkdir(parents=True)
    for name in tls.CLIENT_FILES:
        (dest / name).write_text(f"foreign {name}")
    (dest / "key.pem.bosun.bak.1").write_text("earlier backup")

    machine.log.clear()
    machine.export(tmp_path / "home")

    assert (dest / "key.pem.bosun.bak.1").read_text() == "earlier backup"
    for name in tls.CLIENT_FILES:
        assert (dest / f"{name}.bosun.bak.2").read_text() == f"foreign {name}"
        assert (dest / name).read_bytes() == machine.files()[name]
    assert sum("bosun.bak" in line for line in machine.log) == 1


@needs_openssl
def test_own_files_are_replaced_without_a_backup(machine, tmp_path):
    dest = machine.export(tmp_path / "home")
    # As an earlier version wrote them on Windows.
    ca = (dest / "ca.pem").read_bytes().replace(b"\n", b"\r\n")
    (dest / "ca.pem").write_bytes(ca)

    machine.configure(org="other")
    machine.generate()
    machine.export(tmp_path / "home")

    assert {p.name for p in dest.iterdir()} == set(tls.CLIENT_FILES)
    assert (dest / "cert.pem").read_bytes() == machine.files()["cert.pem"]


@needs_openssl
def test_an_incomplete_set_in_the_distro_exports_nothing(machine, tmp_path):
    (machine.ssl / "key.pem").unlink()
    with pytest.raises(BosunError, match="could not read"):
        machine.export(tmp_path / "home")
    assert not (tmp_path / "home").exists()


@needs_openssl
def test_a_failed_export_keeps_the_existing_files(machine, tmp_path, monkeypatch):
    dest = tmp_path / "home" / ".docker"
    dest.mkdir(parents=True)
    (dest / "ca.pem").write_text("foreign")

    def full(*_args, **_kwargs):
        raise OSError("no space left")

    monkeypatch.setattr("bosun.tls.tempfile.mkstemp", full)
    with pytest.raises(BosunError, match="no space left"):
        machine.export(tmp_path / "home")
    assert {p.name: p.read_text() for p in dest.iterdir()} == {"ca.pem": "foreign"}


# ── up ─────────────────────────────────────────────────────────────────────


@pytest.fixture
def up(root, tmp_path, monkeypatch):
    """Run ``up`` in tls mode on a machine whose daemon.json is already right."""
    monkeypatch.setattr("bosun.client.have", lambda _name: True)
    runner = LocalRunner(root, healthy_machine().rules)
    runner.out("cat /etc/docker/daemon.json", daemonjson.render("", config(root), DOCKER))

    def run(wrap=lambda r: r, **settings):
        """The number of engine restarts this run caused."""
        before = runner.count("systemctl restart docker")
        home = tmp_path / "home"
        flows.up(wrap(runner), config(root, **settings), lambda _: None, prompt=False, home=home)
        return runner.count("systemctl restart docker") - before

    run.runner = runner
    return run


@needs_openssl
def test_up_restarts_once_for_new_certificates_and_then_not_at_all(up):
    assert up() == 1
    assert up() == 0
    assert up(san_dns=["box.example"]) == 1
    assert up(san_dns=["box.example"]) == 0


@needs_openssl
def test_up_makes_up_for_a_restart_that_did_not_happen(up):
    up.runner.fail("systemctl restart docker")
    with pytest.raises(BosunError, match="failed to start"):
        up()
    up.runner.out("systemctl restart docker", "")
    assert up() == 1
    assert up() == 0


@needs_openssl
def test_certificates_are_not_loaded_while_the_engine_stays_silent(up):
    up.runner.fail("docker info")
    with pytest.raises(BosunError, match="docker is not responding"):
        up()
    up.runner.out("docker info", "")
    assert up() == 1, "still pending, although the engine answers by now"
    assert up() == 0


@needs_openssl
def test_dry_run_writes_nothing(up, root, tmp_path):
    assert up(DryRunRunner) == 0
    assert not root.exists()
    assert not (tmp_path / "home" / ".docker").exists()
