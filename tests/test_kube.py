"""kubectl and the managed-Kubernetes providers.

Opt-in, and provider-neutral: kubectl comes from the Kubernetes project's own
repository and talks to any cluster, while everything cloud-specific lives in a
provider table. The tests pin both halves — that nothing installs unless asked,
and that no cloud is named outside providers.py.
"""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import shutil
import subprocess
import time
import tomllib

import pytest

from bosun import cli, flows, kube, providers
from bosun.config import ConfigError, resolve, set_values, user_config_file
from bosun.exec import BosunError, DryRunRunner, Result, Wsl
from bosun.kube import Kubectl, ProviderTools, channel_of, minor_of, skew, within_skew
from fakes import FakeRunner, healthy_machine


def cfg(**kubernetes):
    return resolve(overrides={"kubernetes": kubernetes} if kubernetes else None)


def kubectl(runner, **kw):
    return Kubectl(Wsl(runner, "Ubuntu-24.04"), cfg(**kw), lambda _: None)


# ── version arithmetic ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "version,expected",
    [("v1.31.2", (1, 31)), ("1.31", (1, 31)), ("v1.9.0", (1, 9)), (None, None), ("junk", None)],
)
def test_minor_parsing(version, expected):
    assert minor_of(version) == expected


def test_channel_names_the_minor():
    assert channel_of("v1.31.4") == "v1.31"
    assert channel_of(None) is None


def test_skew_is_measured_in_minors():
    assert skew("v1.31.0", "v1.31.9") == 0
    assert skew("v1.32.0", "v1.31.0") == 1
    assert skew("v1.29.0", "v1.31.0") == -2


def test_one_minor_either_side_is_supported():
    assert within_skew("v1.31.0", "v1.30.0")
    assert within_skew("v1.30.0", "v1.31.0")
    assert not within_skew("v1.33.0", "v1.31.0")


def test_unknown_versions_are_not_treated_as_a_skew_failure():
    """Refusing to work because a probe failed is worse than proceeding."""
    assert within_skew(None, "v1.31.0")
    assert within_skew("v1.31.0", None)


# ── the channel problem ────────────────────────────────────────────────────


def test_the_channel_comes_from_upstream_when_reachable():
    """pkgs.k8s.io has no 'latest': a channel must be chosen before the source
    file can even be written."""
    runner = FakeRunner().out("dl.k8s.io", "v1.31.4\n")
    assert kubectl(runner).latest_channel() == "v1.31"


def test_an_unreachable_upstream_falls_back_rather_than_failing():
    runner = FakeRunner().on("dl.k8s.io", Result(1, "", "could not resolve host"))
    logs: list[str] = []
    keeper = Kubectl(Wsl(runner, "Ubuntu-24.04"), cfg(), logs.append)

    assert keeper.latest_channel() == kube.KUBECTL_FALLBACK_CHANNEL
    assert any("realigned" in line for line in logs)


def test_a_configured_channel_wins_over_the_probe():
    runner = FakeRunner().out("dl.k8s.io", "v1.31.4\n").on("command -v kubectl", Result(1))
    kubectl(runner, channel="v1.28").ensure_installed(lambda *a: True, lambda *a: None)
    assert runner.ran("stable:/v1.28/")
    assert not runner.ran("stable:/v1.31/")


def test_the_current_channel_is_read_from_the_source_file():
    runner = FakeRunner().out(
        "cat /etc/apt/sources.list.d/kubernetes.list",
        "deb [signed-by=/etc/apt/keyrings/kubernetes-apt-keyring.gpg] "
        "https://pkgs.k8s.io/core:/stable:/v1.30/deb/ /\n",
    )
    assert kubectl(runner).current_channel() == "v1.30"


# ── skew alignment ─────────────────────────────────────────────────────────


def version_json(v):
    return json.dumps({"clientVersion": {"gitVersion": v}})


def cluster_machine(client, server, *, source=None, apt_works=True):
    """A machine with kubectl ``client``, whose kubeconfig points at ``server``.

    Installing kubectl from a channel changes the version it reports to that
    minor's .9 patch, unless ``apt_works`` is False.
    """
    state = {"client": client}

    def install(script):
        if apt_works:
            state["client"] = "v" + script.split("kubectl=")[1].split("*")[0] + "9"
        return Result(0)

    runner = healthy_machine()
    runner.on("kubectl version --client", lambda _: Result(0, version_json(state["client"])))
    runner.on("'kubectl=", install)
    if source:
        runner.out("cat /etc/apt/sources.list.d/kubernetes.list", f"stable:/{source}/deb/ /\n")
    if server:
        answer = json.dumps({"serverVersion": {"gitVersion": server}})
        runner.out("--request-timeout", f"{kube._CONTEXT_MARKER}\n{answer}\n")
    return runner


def setup(runner, **kw):
    logs: list[str] = []
    flows.kube(runner, cfg(enabled=True, **kw), logs.append, "setup")
    return logs


def test_a_client_within_skew_is_left_alone():
    runner = FakeRunner().out("kubectl version", version_json("v1.31.0"))
    assert kubectl(runner).align_to_server("v1.30.5", lambda *a: True, lambda *a: None) is False
    assert not runner.ran("stable:/v1.30/")


@pytest.mark.parametrize("client", ["v1.34.0", "v1.27.3"])
def test_a_client_out_of_skew_is_realigned_to_the_cluster(client):
    """Managed offerings trail upstream stable, so the newest kubectl is
    routinely too new for the cluster you actually have."""
    runner = cluster_machine(client, "v1.30.5")
    logs = setup(runner)
    assert runner.ran("stable:/v1.30/")
    # A plain install would keep a newer kubectl and exit 0.
    assert runner.ran("--allow-downgrades 'kubectl=1.30.*'")
    assert any(f"kubectl {client} is out of skew" in line for line in logs)
    assert not any("warning" in line for line in logs)
    assert any("installed (v1.30.9)" in line for line in logs)


@pytest.mark.parametrize("client", ["v1.29.0", "v1.30.0", "v1.31.0"])
def test_setup_leaves_a_client_within_skew_alone(client):
    runner = cluster_machine(client, "v1.30.5")
    setup(runner)
    assert not runner.ran("pkgs.k8s.io")
    assert not runner.ran("apt-get")


def test_up_aligns_kubectl_too(monkeypatch):
    monkeypatch.setattr("bosun.client.have", lambda _n: True)
    runner = cluster_machine("v1.34.0", "v1.30.5")
    flows.up(runner, cfg(enabled=True), lambda _: None, prompt=False)
    assert runner.ran("stable:/v1.30/")


def test_the_server_is_asked_as_the_linux_user_after_the_provider_is_ready():
    """The kubeconfig is per-user, and reaching the cluster can take the
    provider's credential plugin."""
    runner = cluster_machine("v1.30.0", "v1.30.5")
    runner.on("command -v kubelogin", Result(1))
    setup(runner, provider="azure")

    asked = next(i for i, d in enumerate(runner.displays) if "--request-timeout" in d)
    owned = next(i for i, d in enumerate(runner.displays) if "chown -R dev:dev ~dev/.kube" in d)
    plugin = next(i for i, d in enumerate(runner.displays) if "sha256sum -c" in d)
    assert plugin < owned < asked
    assert runner.calls[asked][runner.calls[asked].index("-u") + 1] == "dev"
    assert runner.read_flags[asked]


def test_status_does_not_ask_the_server():
    runner = cluster_machine("v1.34.0", "v1.30.5")
    flows.kube(runner, cfg(), lambda _: None, "status")
    assert not runner.ran("--request-timeout")


def test_no_kubeconfig_is_not_mentioned():
    runner = cluster_machine("v1.34.0", None)
    runner.out("--request-timeout", "")
    logs = setup(runner)
    assert not any("cluster" in line or "skew" in line for line in logs)
    assert not runner.ran("pkgs.k8s.io")


@pytest.mark.parametrize("code,timed_out", [(1, False), (124, True)])
def test_a_server_that_does_not_answer_is_one_line_and_no_failure(code, timed_out):
    runner = cluster_machine("v1.34.0", None)
    answer = f"{kube._CONTEXT_MARKER}\n{version_json('v1.34.0')}"
    runner.on("--request-timeout", Result(code, answer, "", timed_out))
    logs = setup(runner)
    assert sum("did not report a version" in line for line in logs) == 1
    assert not runner.ran("pkgs.k8s.io")


@pytest.mark.parametrize(
    "server,expected",
    [
        ({"gitVersion": "v1.30.5"}, "v1.30.5"),
        ({"gitVersion": "v1.30.5-gke.100"}, "v1.30.5-gke.100"),
        ({"gitVersion": "v1.30.5+build.7", "major": "1", "minor": "30+"}, "v1.30.5+build.7"),
        ({"major": "1", "minor": "30+"}, "1.30+"),
        ({"gitVersion": 5, "major": 1, "minor": 30}, "1.30"),
        ({"gitVersion": "custom", "major": "1", "minor": "30"}, "1.30"),
        ({"gitVersion": "v1.30\u001b[2J", "major": "", "minor": ""}, None),
        ({}, None),
        (None, None),
    ],
)
def test_server_version_strings(server, expected):
    version = kube.parse_server_version(json.dumps({"serverVersion": server}))
    assert version == expected
    assert channel_of(version) == ("v1.30" if expected else None)


@pytest.mark.parametrize("output", ["", "not json", "[]", "{}"])
def test_output_without_a_server_version(output):
    assert kube.parse_server_version(output) is None


def test_a_kubectl_still_out_of_skew_is_warned_about():
    """Another copy earlier on PATH hides the one apt just installed."""
    runner = cluster_machine("v1.34.0", "v1.30.5", apt_works=False)
    logs = setup(runner)
    assert any("warning" in line and "v1.34.0" in line for line in logs)


def test_a_held_kubectl_is_noticed_before_anything_changes():
    runner = cluster_machine("v1.34.0", "v1.30.5").out("showhold", "kubectl\n")
    logs = setup(runner)
    assert any("warning" in line and "on hold" in line for line in logs)
    assert not runner.ran("pkgs.k8s.io")
    assert not runner.ran("apt-get")


# What breaks the switch, as (rule, result, text the warning has to contain).
SWITCH_FAILURES = {
    "held": ("showhold", Result(0, "kubectl\n"), "sudo apt-mark unhold kubectl"),
    "update": ("update -y", Result(100, "", "no route to mirror"), "no route to mirror"),
    "install": ("'kubectl=", Result(100, "", "no such version"), "no such version"),
}


def run_up(runner, home, **kw):
    logs: list[str] = []
    code = flows.up(runner, cfg(enabled=True, **kw), logs.append, prompt=False, home=home)
    return code, logs


@pytest.mark.parametrize("failure", SWITCH_FAILURES)
@pytest.mark.parametrize("channel", ["", "v1.30"], ids=["aligned", "explicit"])
def test_up_finishes_when_an_installed_kubectl_cannot_be_switched(
    failure, channel, tmp_path, monkeypatch
):
    monkeypatch.setattr("bosun.client.have", lambda _n: True)
    enabled: list[str] = []
    monkeypatch.setattr(
        "bosun.keepalive.KeepAlive.enable", lambda _self, _wsl, name, **_: enabled.append(name)
    )
    rule, result, reason = SWITCH_FAILURES[failure]
    runner = cluster_machine("v1.34.0", "v1.30.5", source="v1.34").on(rule, result)

    code, logs = run_up(runner, tmp_path, channel=channel)

    assert code == 0
    assert "Done." in logs
    assert enabled == ["Ubuntu-24.04"]
    (warning,) = [line for line in logs if line.startswith("warning")]
    assert "kubectl stays at v1.34.0" in warning
    assert "v1.30 channel" in warning
    assert reason in warning


@pytest.mark.parametrize("failure", SWITCH_FAILURES)
@pytest.mark.parametrize("channel", ["", "v1.30"], ids=["aligned", "explicit"])
def test_a_failed_switch_is_tried_again_by_the_next_run(failure, channel):
    rule, result, _ = SWITCH_FAILURES[failure]
    runner = cluster_machine("v1.34.0", "v1.30.5", source="v1.34").on(rule, result)
    setup(runner, channel=channel)
    if runner.ran("stable:/v1.30/"):  # the source file was replaced before it failed
        runner.out("cat /etc/apt/sources.list.d/kubernetes.list", "stable:/v1.30/deb/ /\n")

    runner.rules.remove((rule, result))
    logs = setup(runner, channel=channel)
    assert any("installed (v1.30.9)" in line for line in logs)
    assert not any("warning" in line for line in logs)


@pytest.mark.parametrize("failure", ["update", "install"])
@pytest.mark.parametrize("channel", ["", "v1.30"], ids=["stable", "explicit"])
def test_up_fails_when_kubectl_is_missing_and_cannot_be_installed(
    failure, channel, tmp_path, monkeypatch
):
    monkeypatch.setattr("bosun.client.have", lambda _n: True)
    rule, result, reason = SWITCH_FAILURES[failure]
    runner = cluster_machine("v1.34.0", None).on(rule, result)
    runner.on("command -v kubectl", Result(1))
    with pytest.raises(BosunError, match=reason):
        run_up(runner, tmp_path, channel=channel)


def test_a_held_kubectl_that_need_not_change_is_fine():
    runner = cluster_machine("v1.30.0", "v1.30.5").out("showhold", "kubectl\n")
    setup(runner)


def test_a_missing_channel_for_the_cluster_does_not_fail_setup():
    """Not every server version has a channel, and kubectl works as before."""
    runner = cluster_machine("v1.34.0", "v1.12.0").fail("Release.key", "curl: (22) 404")
    logs = setup(runner)
    assert any("warning: kubectl stays at v1.34.0" in line for line in logs)
    assert not runner.ran("apt-get")


def test_alignment_dry_run_writes_nothing(capsys):
    runner = cluster_machine("v1.34.0", "v1.30.5")
    logs: list[str] = []
    flows.kube(DryRunRunner(runner), cfg(enabled=True), logs.append, "setup")

    assert "kubectl=1.30.*" in capsys.readouterr().out
    assert all(runner.read_flags)
    assert not any("warning" in line for line in logs)


# ── an explicit channel ────────────────────────────────────────────────────


def test_a_changed_channel_is_applied_to_an_installed_kubectl():
    runner = cluster_machine("v1.34.0", None, source="v1.34")
    logs = setup(runner, channel="v1.31")
    assert runner.ran("stable:/v1.31/")
    assert runner.ran("'kubectl=1.31.*'")
    assert any("installed (v1.31.9)" in line for line in logs)


def test_an_unchanged_channel_changes_nothing():
    runner = cluster_machine("v1.31.0", None, source="v1.31")
    setup(runner, channel="v1.31")
    assert not runner.ran("apt-get")


def test_an_interrupted_channel_switch_is_finished():
    """The source file was replaced, but the install from it failed."""
    runner = cluster_machine("v1.34.0", None, source="v1.31")
    setup(runner, channel="v1.31")
    assert runner.ran("'kubectl=1.31.*'")


def test_an_explicit_channel_wins_over_alignment():
    runner = cluster_machine("v1.34.0", "v1.30.5", source="v1.34")
    logs = setup(runner, channel="v1.34")
    assert not runner.ran("apt-get")
    assert any("warning" in line and "v1.30.5" in line for line in logs)


@pytest.mark.parametrize(
    "channel",
    ["1.31", "latest", "v1", "v1.31.2", "v1.31/", "v1.31\nv1.32", "v1.31;id", "v1.\u0663"],
)
@pytest.mark.parametrize("installed", [True, False])
def test_a_malformed_channel_is_refused_before_anything_is_written(channel, installed):
    runner = cluster_machine("v1.34.0", "v1.30.5")
    if not installed:
        runner.on("command -v kubectl", Result(1))
    with pytest.raises(BosunError, match=r'in the form "v1\.31"'):
        setup(runner, channel=channel)
    assert all(runner.read_flags)


# ── the scripts, in a real bash ────────────────────────────────────────────

real_bash = pytest.mark.skipif(
    os.name == "nt" or not shutil.which("bash"),
    reason="needs bash",
)


class LocalBash:
    """Runs what Wsl hands to wsl.exe in a local login shell instead.

    The stubs reach PATH through the profile in a temporary home, because a
    login shell resets the PATH it inherits.
    """

    def __init__(self, home, **stubs):
        self.env = {"HOME": str(home), "PATH": os.environ["PATH"]}
        bin_dir = home / "bin"
        bin_dir.mkdir(parents=True)
        for name, body in stubs.items():
            (bin_dir / name).write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
            (bin_dir / name).chmod(0o755)
        (home / ".bash_profile").write_text(
            f'echo "profile noise"\nexport PATH="{bin_dir}:$PATH"\n', encoding="utf-8"
        )

    def run(self, cmd, *, timeout=None, **_):
        proc = subprocess.run(
            cmd[cmd.index("--") + 1 :],
            env=self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return Result(proc.returncode, proc.stdout, proc.stderr)


def processes_of(home):
    """Running processes started with this HOME. Empty where there is no /proc."""
    found = []
    for environ in pathlib.Path("/proc").glob("[0-9]*/environ"):
        with contextlib.suppress(OSError):
            if f"HOME={home}".encode() in environ.read_bytes().split(b"\0"):
                found.append(environ.parent.name)
    return found


def ask_server(tmp_path, stub):
    """Ask through a stub kubectl, and check that no process outlives the call."""
    logs: list[str] = []
    home = tmp_path / "home"
    runner = LocalBash(home, kubectl=stub)
    version = Kubectl(Wsl(runner, "Ubuntu-24.04"), cfg(), logs.append).server_version("dev")
    # A killed process may take a moment to go.
    deadline = time.monotonic() + 2
    while (left := processes_of(home)) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert left == []
    return version, logs


def shorten_limit(monkeypatch):
    script = kube.SERVER_VERSION_SCRIPT.replace("bounded 20 ", "bounded 0.3 ")
    assert script != kube.SERVER_VERSION_SCRIPT
    monkeypatch.setattr(kube, "SERVER_VERSION_SCRIPT", script)


CONTEXT = 'if [ "$1" = config ]; then echo ctx; exit 0; fi\n'


@real_bash
def test_script_reads_the_server_version(tmp_path):
    # `cat` would swallow the rest of the script if stdin were left open.
    answer = json.dumps({"serverVersion": {"gitVersion": "v1.30.5"}})
    assert ask_server(tmp_path, f"cat\n{CONTEXT}echo '{answer}'") == ("v1.30.5", [])


@real_bash
def test_script_is_silent_without_a_current_context(tmp_path):
    stub = 'if [ "$1" = config ]; then echo "error: not set" >&2; exit 1; fi\necho unexpected'
    assert ask_server(tmp_path, stub) == (None, [])


@real_bash
def test_script_reports_an_unreachable_server_once(tmp_path):
    version, logs = ask_server(tmp_path, f"{CONTEXT}echo '{version_json('v1.34.0')}'; exit 1")
    assert version is None
    assert len(logs) == 1


@real_bash
def test_script_ends_a_credential_plugin_that_waits_for_a_login(tmp_path, monkeypatch):
    shorten_limit(monkeypatch)
    # The child ignores TERM, as a plugin blocked in a login might.
    version, logs = ask_server(tmp_path, f"{CONTEXT}(trap '' TERM; sleep 60; sleep 60)")
    assert version is None
    assert len(logs) == 1


@real_bash
def test_script_does_not_wait_for_what_a_finished_kubectl_left_running(tmp_path):
    # With the real limits: waiting for either of them would exceed LocalBash's.
    answer = json.dumps({"serverVersion": {"gitVersion": "v1.30.5"}})
    assert ask_server(tmp_path, f"{CONTEXT}sleep 60 &\necho '{answer}'") == ("v1.30.5", [])


@real_bash
def test_script_ends_a_kubectl_that_was_stopped(tmp_path, monkeypatch):
    shorten_limit(monkeypatch)
    # What the terminal does to a background process group that reads from it.
    version, logs = ask_server(tmp_path, f"{CONTEXT}kill -STOP 0; sleep 60")
    assert version is None
    assert len(logs) == 1


def test_a_timed_out_call_without_output_is_reported():
    runner = FakeRunner().on("--request-timeout", Result(124, "", "timed out", True))
    logs: list[str] = []
    assert Kubectl(Wsl(runner, "Ubuntu-24.04"), cfg(), logs.append).server_version("dev") is None
    assert len(logs) == 1
    assert "did not report a version" in logs[0]


def add_source(tmp_path, monkeypatch, which, **stubs):
    """Run one of the two add_repository methods against files in tmp_path."""
    keyring, listing = tmp_path / "keyrings" / "k.gpg", tmp_path / "k.list"
    keyring.parent.mkdir()
    keyring.write_text("old key")
    listing.write_text("old source")
    monkeypatch.setattr(kube, "KEYRING_DIR", str(keyring.parent))
    monkeypatch.setattr(kube, "KUBECTL_KEYRING", str(keyring))
    monkeypatch.setattr(kube, "KUBECTL_LIST", str(listing))
    wsl = Wsl(LocalBash(tmp_path / "home", **stubs), "Ubuntu-24.04")

    def run():
        if which == "kubectl":
            Kubectl(wsl, cfg(), lambda _: None).add_repository("v1.31")
            return
        source = providers.AptSource(
            key_url="https://example.invalid/key",
            keyring=str(keyring),
            list_file=str(listing),
            list_line="deb [arch=$ARCH signed-by={keyring}] https://example.invalid/ x main",
            packages=("x",),
        )
        provider = providers.Provider(name="x", title="X", cli="x", apt_source=source)
        ProviderTools(wsl, cfg(), provider, lambda _: None).add_repository(lambda *_a, **_k: None)

    return run, keyring, listing


# curl -o FILE URL, and gpg --dearmor -o OUT IN.
CURL = 'while [ "$1" != -o ]; do shift; done; echo "new key" > "$2"'
GPG = 'while [ "$1" != -o ]; do shift; done; cp "$3" "$2"'


@real_bash
@pytest.mark.parametrize("which", ["kubectl", "provider"])
def test_script_replaces_the_key_and_the_source(tmp_path, monkeypatch, which):
    run, keyring, listing = add_source(
        tmp_path, monkeypatch, which, curl=CURL, gpg=GPG, dpkg="echo amd64"
    )
    run()
    assert keyring.read_text() == "new key\n"
    assert keyring.stat().st_mode & 0o777 == 0o644
    assert f"signed-by={keyring}]" in listing.read_text()
    assert ("stable:/v1.31/deb/ /" if which == "kubectl" else "arch=amd64") in listing.read_text()
    assert [p.name for p in keyring.parent.iterdir()] == ["k.gpg"]


@real_bash
@pytest.mark.parametrize("which", ["kubectl", "provider"])
@pytest.mark.parametrize(
    "curl,gpg",
    [
        # Partial output, then an error: gpg alone would accept it.
        (f"{CURL}; echo 'curl: (18) transfer closed' >&2; exit 18", GPG),
        (CURL, "echo 'gpg: no valid OpenPGP data found.' >&2; exit 2"),
    ],
)
def test_script_keeps_the_old_repository_when_the_key_fails(
    tmp_path, monkeypatch, which, curl, gpg
):
    run, keyring, listing = add_source(
        tmp_path, monkeypatch, which, curl=curl, gpg=gpg, dpkg="echo amd64"
    )
    with pytest.raises(kube.RepositoryError, match=r"transfer closed|no valid OpenPGP"):
        run()
    assert keyring.read_text() == "old key"
    assert listing.read_text() == "old source"


def test_alignment_needs_a_known_server_version():
    runner = FakeRunner().out("kubectl version", version_json("v1.34.0"))
    assert kubectl(runner).align_to_server(None, lambda *a: True, lambda *a: None) is False


def test_an_interrupted_alignment_is_finished():
    """The source file already names the cluster's channel, but the install
    from it failed, so kubectl is still the old one."""
    runner = cluster_machine("v1.34.0", "v1.30.5", source="v1.30")
    setup(runner)
    assert runner.ran("'kubectl=1.30.*'")


# ── the provider seam ──────────────────────────────────────────────────────


def test_azure_is_implemented():
    assert providers.get("azure").cli == "az"


def test_an_unknown_provider_lists_what_is_known():
    with pytest.raises(providers.UnsupportedProvider, match="bosun knows"):
        providers.get("digitalocean")


@pytest.mark.parametrize("name", ["aws", "google"])
def test_a_registered_but_unimplemented_provider_fails_loudly(name):
    """Better to refuse than to install a CLI bosun cannot then use."""
    with pytest.raises(providers.UnsupportedProvider, match="not implemented"):
        providers.get(name)


def test_no_cloud_is_named_outside_the_provider_table():
    """The whole point of the seam: kube.py must stay provider-neutral."""
    import pathlib

    source = pathlib.Path(kube.__file__).read_text(encoding="utf-8").lower()
    for cloud in ("azure", "aks", "kubelogin", "aws", "eks", "gcloud", "gke"):
        assert cloud not in source, f"kube.py names {cloud}; it belongs in providers.py"


def test_azure_declares_its_credential_plugin():
    """kubectl dropped its built-in azure auth provider in 1.26, so an
    Entra-integrated cluster needs kubelogin or every command fails."""
    assert "kubelogin" in providers.AZURE.extra_tools


def test_every_provider_declares_a_kube_credential_dir():
    """~/.kube must be user-owned, or the kubeconfig is invisible to them."""
    for provider in providers.PROVIDERS.values():
        assert ".kube" in provider.credential_dirs


# ── opt-in ─────────────────────────────────────────────────────────────────


def test_kubernetes_is_off_by_default():
    assert resolve().kubernetes["enabled"] is False
    assert resolve().kubernetes["provider"] == ""


def test_up_installs_nothing_when_disabled(monkeypatch):
    monkeypatch.setattr("bosun.client.have", lambda _n: True)
    runner = healthy_machine()
    flows.up(runner, resolve(), lambda _: None, prompt=False)
    assert not runner.ran("kubectl")
    assert not runner.ran("pkgs.k8s.io")


def test_up_installs_kubectl_when_enabled(monkeypatch):
    monkeypatch.setattr("bosun.client.have", lambda _n: True)
    runner = healthy_machine().on("command -v kubectl", Result(1))
    runner.out("dl.k8s.io", "v1.31.4\n")
    flows.up(runner, cfg(enabled=True), lambda _: None, prompt=False)
    assert runner.ran("pkgs.k8s.io")


def test_enabling_without_a_provider_installs_kubectl_only(monkeypatch):
    monkeypatch.setattr("bosun.client.have", lambda _n: True)
    runner = healthy_machine().on("command -v kubectl", Result(1))
    runner.out("dl.k8s.io", "v1.31.4\n")
    flows.up(runner, cfg(enabled=True), lambda _: None, prompt=False)
    assert not runner.ran("packages.microsoft.com")


def test_a_provider_adds_its_own_repository(monkeypatch):
    monkeypatch.setattr("bosun.client.have", lambda _n: True)
    runner = healthy_machine()
    runner.on("command -v kubectl", Result(1)).on("command -v az", Result(1))
    runner.out("dl.k8s.io", "v1.31.4\n")
    flows.up(runner, cfg(enabled=True, provider="azure"), lambda _: None, prompt=False)
    assert runner.ran("packages.microsoft.com")


def test_an_unimplemented_provider_is_rejected_by_config():
    """Fails before anything is installed, rather than after three repos."""
    with pytest.raises(providers.UnsupportedProvider, match="not implemented"):
        resolve(overrides={"kubernetes": {"provider": "aws"}})


def test_an_unknown_provider_is_rejected_by_config():
    with pytest.raises(providers.UnsupportedProvider, match="unknown"):
        resolve(overrides={"kubernetes": {"provider": "nonesuch"}})


def test_the_provider_can_be_set_by_env():
    resolved = resolve(env={"BOSUN_KUBERNETES": "1", "BOSUN_KUBE_PROVIDER": "azure"})
    assert resolved.kubernetes["enabled"] is True
    assert resolved.kubernetes["provider"] == "azure"


def test_the_channel_can_be_set_by_env():
    assert resolve(env={"BOSUN_KUBE_CHANNEL": "v1.29"}).kubernetes["channel"] == "v1.29"


# ── credential ownership ───────────────────────────────────────────────────


def test_credentials_are_handed_back_to_the_linux_user():
    """Installs run as root; a root-owned kubeconfig produces 'connection to
    the server localhost:8080 refused' from the user's own shell."""
    runner = FakeRunner()
    tools = ProviderTools(Wsl(runner, "Ubuntu-24.04"), cfg(), providers.AZURE, lambda _: None)
    tools.fix_credential_ownership("dev")

    assert runner.ran("chown -R dev:dev ~dev/.kube")
    assert runner.ran("chown -R dev:dev ~dev/.azure")


def test_missing_extra_tools_are_reported():
    runner = FakeRunner().on("command -v kubelogin", Result(1))
    tools = ProviderTools(Wsl(runner, "Ubuntu-24.04"), cfg(), providers.AZURE, lambda _: None)
    assert tools.missing_tools() == ["kubelogin"]


# ── extra tools no apt repository ships ────────────────────────────────────


def azure_tools(runner, logs=None):
    log = logs.append if logs is not None else (lambda _: None)
    return ProviderTools(Wsl(runner, "Ubuntu-24.04"), cfg(), providers.AZURE, log)


def test_every_declared_extra_tool_has_an_installer():
    """A tool with no recipe is only ever a warning, and a warning is how an
    Entra-ID cluster ended up unusable after a 'successful' setup."""
    for provider in providers.PROVIDERS.values():
        for tool in provider.extra_tools:
            assert provider.installer_for(tool) is not None, f"{provider.name}: {tool}"


def test_a_missing_credential_plugin_is_installed():
    runner = FakeRunner().on("command -v kubelogin", Result(1))
    installed: list[list[str]] = []

    missing = azure_tools(runner).ensure_extra_tools(
        lambda _w, _c, pkgs, _l: installed.append(pkgs)
    )

    assert missing == []
    assert ["curl", "unzip"] in installed
    assert runner.ran("install -m 0755")
    assert runner.ran("/usr/local/bin/kubelogin")


def test_the_credential_plugin_is_checksum_verified_before_install():
    script = providers.AZURE.installer_for("kubelogin").script
    assert script.index("sha256sum -c") < script.index("install -m 0755")
    assert "set -eu" in script


def test_the_credential_plugin_handles_both_linux_architectures():
    script = providers.AZURE.installer_for("kubelogin").script
    assert "dpkg --print-architecture" in script
    assert "amd64|arm64" in script
    assert "bin/linux_$arch/kubelogin" in script


def test_the_credential_plugin_does_not_bring_a_second_kubectl():
    """`az aks install-cli` would also drop a kubectl that shadows the apt one
    whose channel bosun manages."""
    script = providers.AZURE.installer_for("kubelogin").script
    assert "install-cli" not in script
    assert "kubectl" not in script


def test_an_installed_credential_plugin_is_left_alone():
    runner = FakeRunner().out("command -v kubelogin", "/usr/local/bin/kubelogin\n")
    assert azure_tools(runner).ensure_extra_tools(lambda *a: True) == []
    assert not runner.ran("sha256sum")


def test_a_failed_plugin_install_fails_the_setup():
    runner = FakeRunner().on("command -v kubelogin", Result(1))
    runner.on("sha256sum -c", Result(1, "", "kubelogin-linux-amd64.zip: FAILED"))
    with pytest.raises(BosunError, match="could not install kubelogin"):
        azure_tools(runner).ensure_extra_tools(lambda *a: True)


def test_a_tool_without_a_recipe_is_still_reported():
    bare = providers.Provider(name="x", title="X", cli="x", extra_tools=("plugin",))
    runner = FakeRunner().on("command -v plugin", Result(1))
    tools = ProviderTools(Wsl(runner, "Ubuntu-24.04"), cfg(), bare, lambda _: None)
    assert tools.ensure_extra_tools(lambda *a: True) == ["plugin"]


def test_kube_setup_installs_the_credential_plugin():
    runner = healthy_machine().out("command -v kubectl", "/usr/bin/kubectl\n")
    runner.out("command -v az", "/usr/bin/az\n").on("command -v kubelogin", Result(1))
    logs: list[str] = []
    flows.kube(runner, cfg(enabled=True, provider="azure"), logs.append, "setup")

    assert runner.ran("sha256sum -c")
    assert not any("cannot install" in line for line in logs)
    assert any("kubelogin convert-kubeconfig -l azurecli" in line for line in logs)


def test_kube_setup_dry_run_installs_nothing(capsys):
    runner = healthy_machine().out("command -v kubectl", "/usr/bin/kubectl\n")
    runner.out("command -v az", "/usr/bin/az\n").on("command -v kubelogin", Result(1))
    dry = DryRunRunner(runner)
    flows.kube(dry, cfg(enabled=True, provider="azure"), lambda _: None, "setup")

    # The recipe is shown, but never reaches the (fake) distro.
    assert "sha256sum -c" in capsys.readouterr().out
    assert not runner.ran("sha256sum -c")


# ── remembering the provider ───────────────────────────────────────────────


def setup_machine():
    runner = healthy_machine().out("command -v kubectl", "/usr/bin/kubectl\n")
    runner.out("command -v az", "/usr/bin/az\n")
    runner.out("command -v kubelogin", "/usr/local/bin/kubelogin\n")
    return runner


def test_setup_with_a_provider_remembers_it_for_status(monkeypatch, capsys):
    """`kube setup --provider azure` followed by a bare `kube status` used to
    report 'none configured': --provider only lived for one run."""
    runner = setup_machine()
    monkeypatch.setattr("bosun.cli.SubprocessRunner", lambda **_k: runner)

    assert cli.main(["kube", "setup", "--provider", "azure"]) == 0
    target = user_config_file()
    assert "remembered provider 'azure'" in capsys.readouterr().out
    assert tomllib.loads(target.read_text(encoding="utf-8"))["kubernetes"] == {
        "enabled": True,
        "provider": "azure",
    }

    cli.main(["kube", "status"])
    out = capsys.readouterr().out
    assert "Azure Kubernetes Service" in out
    assert "none configured" not in out


def test_remembering_the_provider_keeps_the_rest_of_the_file(monkeypatch):
    local = pathlib.Path("bosun.toml")
    local.write_text(
        '# my settings\n[distro]\nuser = "dev"\n\n[kubernetes]\n'
        '# pinned for the cluster\nchannel = "v1.30"\n\n[engine]\nexpose = "tls"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("bosun.cli.SubprocessRunner", lambda **_k: setup_machine())

    cli.main(["kube", "setup", "--provider", "azure"])

    text = local.read_text(encoding="utf-8")
    data = tomllib.loads(text)
    assert data["distro"] == {"user": "dev"}
    assert data["engine"] == {"expose": "tls"}
    assert data["kubernetes"] == {"channel": "v1.30", "enabled": True, "provider": "azure"}
    assert "# my settings" in text and "# pinned for the cluster" in text
    # Written to the file bosun read, not a second one it would then ignore.
    assert not user_config_file().exists()


def test_dry_run_does_not_remember_the_provider(monkeypatch, capsys):
    monkeypatch.setattr("bosun.cli.SubprocessRunner", lambda **_k: setup_machine())
    cli.main(["kube", "setup", "--provider", "azure", "--dry-run"])
    assert "would remember provider 'azure'" in capsys.readouterr().out
    assert not user_config_file().exists()


def test_status_never_writes_the_config(monkeypatch):
    monkeypatch.setattr("bosun.cli.SubprocessRunner", lambda **_k: setup_machine())
    cli.main(["kube", "status", "--provider", "azure"])
    assert not user_config_file().exists()


def test_set_values_replaces_existing_keys_in_place():
    text = '[kubernetes]\nenabled = false\nprovider = ""\n\n[apt]\nretries = 3\n'
    out = set_values(text, "kubernetes", {"enabled": True, "provider": "azure"})
    assert out == '[kubernetes]\nenabled = true\nprovider = "azure"\n\n[apt]\nretries = 3\n'


def test_set_values_adds_a_missing_section():
    out = set_values('[distro]\nuser = "dev"\n', "kubernetes", {"provider": "azure"})
    assert tomllib.loads(out) == {"distro": {"user": "dev"}, "kubernetes": {"provider": "azure"}}


def test_set_values_refuses_what_it_cannot_edit_safely():
    """An inline table elsewhere would make an appended section a duplicate."""
    with pytest.raises(ConfigError):
        set_values('kubernetes = { channel = "v1.30" }\n', "kubernetes", {"provider": "azure"})


# ── the flow ───────────────────────────────────────────────────────────────


def test_kube_status_reports_without_installing():
    runner = healthy_machine().out("command -v kubectl", "/usr/bin/kubectl\n")
    logs: list[str] = []
    flows.kube(runner, cfg(), logs.append, "status")

    assert any("kubectl" in line for line in logs)
    assert not runner.ran("apt-get")


def test_kube_status_needs_a_distro():
    runner = FakeRunner().out("wsl.exe -l -q", "")
    assert flows.kube(runner, cfg(), lambda _: None, "status") == 1


def test_kube_status_says_when_no_provider_is_configured():
    runner = healthy_machine().out("command -v kubectl", "/usr/bin/kubectl\n")
    logs: list[str] = []
    flows.kube(runner, cfg(), logs.append, "status")
    assert any("none configured" in line for line in logs)
