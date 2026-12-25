"""kubectl inside the distro, and a kubeconfig for a managed cluster.

Opt-in: nothing here runs unless ``[kubernetes].enabled`` is set. A container
host does not need kubectl, and installing three apt repositories on a machine
that never asked for them is not a favour.

``kubectl`` comes from the Kubernetes project's own apt repository and is
provider-neutral. Everything cloud-specific — the CLI, the login flow, the
credential plugin — lives in :mod:`bosun.providers`, so nothing in this module
names a cloud.

Two details that are easy to get wrong:

**There is no "latest" channel.** Every pkgs.k8s.io URL names one minor
version, so a channel has to be chosen before the source file can even be
written. bosun asks dl.k8s.io what stable is, and falls back to a pinned minor
only when that is unreachable.

**Version skew matters.** kubectl supports one minor either side of the API
server, and managed offerings deliberately trail upstream stable — so a fresh
install from the stable channel is out of skew against a real cluster more
often than not. Once the Linux user has a kubeconfig, setup asks its cluster for
the server version and :meth:`Kubectl.align_to_server` re-points the repository
at the cluster's own minor. An explicit ``[kubernetes].channel`` wins over that:
then the skew is only reported.

Installs run as root; anything touching a credential runs as the Linux user.
``~/.kube/config`` and the provider's own credential directory are per-user, and
a root-owned pair is invisible from the shell the user actually types in — they
would see "the connection to the server localhost:8080 was refused" while a
perfectly good kubeconfig sat in root's home.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable

from .config import Config
from .exec import BosunError, Wsl, is_dry_run
from .providers import KEYRING_DIR, Provider

KUBECTL_KEYRING = f"{KEYRING_DIR}/kubernetes-apt-keyring.gpg"
KUBECTL_LIST = "/etc/apt/sources.list.d/kubernetes.list"
KUBECTL_STABLE_URL = "https://dl.k8s.io/release/stable.txt"
KUBECTL_CHANNEL_URL = "https://pkgs.k8s.io/core:/stable:/{channel}/deb/"

# Only reached when dl.k8s.io is unreachable. Stale by design rather than
# wrong: the next setup with a reachable cluster re-points the repository at
# that cluster's own minor, which is the version that actually matters.
KUBECTL_FALLBACK_CHANNEL = "v1.31"

# kubectl supports one minor of skew either side of the API server.
MAX_SKEW = 1

_MINOR = re.compile(r"v?(\d+)\.(\d+)")

# The whole value, not a prefix: it goes into a URL and into a root shell script.
_CHANNEL = re.compile(r"v[0-9]+\.[0-9]+")

# A version as a server reports it, without anything unfit for a log line.
_SERVER_VERSION = re.compile(r"v?[0-9]+\.[0-9]+[0-9A-Za-z.+-]*")

# Printed once a current context is known to exist. It tells "no kubeconfig"
# from "no answer", and separates the JSON from whatever a login profile prints.
_CONTEXT_MARKER = "bosun-kube-context"

# Asks the current context's cluster for its version, as the Linux user.
#
# kubectl's stdin is /dev/null because bash reads this very script from stdin,
# and so that an exec credential plugin sees no terminal to prompt on.
# --request-timeout does not stop a plugin that waits for a login, so `bounded`
# does. Not timeout(1): some implementations kill only their direct child, and
# the plugin is a grandchild that would live on and hold the output open.
#
# `set -m` gives the command and the watchdog a process group each, so either
# can be killed with everything it started. The command's group is killed after
# a quick answer too, for whatever kubectl may have left running in it.
SERVER_VERSION_SCRIPT = f"""\
command -v kubectl >/dev/null || exit 0
bounded() (
  exec 2>/dev/null </dev/null
  limit=$1; shift
  set -m
  "$@" &
  command=$!
  (sleep "$limit"; kill -KILL -- "-$command") >/dev/null &
  watchdog=$!
  wait "$command"; status=$?
  kill -KILL -- "-$watchdog" "-$command"
  exit "$status"
)
context=$(bounded 5 kubectl config current-context)
[ -n "$context" ] || exit 0
echo {_CONTEXT_MARKER}
bounded 20 kubectl version -o json --request-timeout=10s
"""
# Longer than everything the script itself allows for.
SERVER_VERSION_TIMEOUT = 40


class RepositoryError(BosunError):
    """An apt repository could not be added; the previous one is still in place."""


def minor_of(version: str | None) -> tuple[int, int] | None:
    """Parse ``v1.31.2`` / ``1.31`` into ``(1, 31)``, or None."""
    if not version:
        return None
    match = _MINOR.search(version)
    return (int(match.group(1)), int(match.group(2))) if match else None


def channel_of(version: str | None) -> str | None:
    """The pkgs.k8s.io channel for a version, e.g. ``v1.31``."""
    parsed = minor_of(version)
    return f"v{parsed[0]}.{parsed[1]}" if parsed else None


def skew(client: str | None, server: str | None) -> int | None:
    """Minor versions between client and server, or None if either is unknown."""
    a, b = minor_of(client), minor_of(server)
    if a is None or b is None:
        return None
    return (a[0] - b[0]) * 100 + (a[1] - b[1])


def within_skew(client: str | None, server: str | None) -> bool:
    """True when kubectl is close enough to the API server to be supported."""
    distance = skew(client, server)
    return distance is None or abs(distance) <= MAX_SKEW


def parse_server_version(output: str) -> str | None:
    """The server version in ``kubectl version -o json`` output, or None.

    Managed offerings add suffixes to gitVersion ("v1.30.5-xyz.100") and to the
    minor ("30+"). The major/minor pair is the fallback for a gitVersion that
    is missing or is not a version.
    """
    try:
        server = json.JSONDecoder().raw_decode(output.lstrip())[0]["serverVersion"]
        candidates = (str(server.get("gitVersion")), f"{server.get('major')}.{server.get('minor')}")
    except (json.JSONDecodeError, KeyError, TypeError, AttributeError):
        return None
    return next((c for c in candidates if _SERVER_VERSION.fullmatch(c)), None)


def add_apt_source(wsl: Wsl, *, key_url: str, keyring: str, line: str, list_file: str) -> None:
    """Install a signing key and the source file that uses it, or neither.

    Both are prepared in full before either live file is replaced, so a failed
    download leaves the previous repository working. ``line`` may use
    ``$(...)``, which the distro's own shell expands.
    """
    script = f"""\
set -eu
tmp=$(mktemp -d)
trap 'rm -rf "$tmp" {keyring}.new {list_file}.new' EXIT
curl -fsSL --max-time 60 -o "$tmp/key" {key_url}
gpg --batch --yes --dearmor -o "$tmp/keyring" "$tmp/key"
echo "{line}" > "$tmp/list"
install -d -m 0755 {KEYRING_DIR}
install -m 0644 "$tmp/keyring" {keyring}.new
install -m 0644 "$tmp/list" {list_file}.new
mv -f {keyring}.new {keyring}
mv -f {list_file}.new {list_file}
"""
    res = wsl.sh(script, user="root", timeout=120)
    if not res.ok:
        raise RepositoryError(
            f"could not add the apt repository in {list_file} (signing key: {key_url}):\n"
            f"{res.stderr.strip()}"
        )


class Kubectl:
    """Installs and version-aligns kubectl inside the distro."""

    def __init__(self, wsl: Wsl, cfg: Config, log: Callable[[str], None]) -> None:
        self.wsl = wsl
        self.cfg = cfg
        self.log = log

    # ── state ─────────────────────────────────────────────────────────────
    def installed(self) -> bool:
        return self.wsl.ok("command -v kubectl", user="root", timeout=20)

    def client_version(self) -> str | None:
        res = self.wsl.sh(
            "kubectl version --client -o json 2>/dev/null", user="root", timeout=30, read_only=True
        )
        if not res.ok:
            return None
        try:
            return json.loads(res.out).get("clientVersion", {}).get("gitVersion")
        except (json.JSONDecodeError, AttributeError):
            return None

    def current_channel(self) -> str | None:
        """The channel the apt source file currently points at."""
        content = self.wsl.read_file(KUBECTL_LIST)
        match = re.search(r"stable:/(v\d+\.\d+)/", content or "")
        return match.group(1) if match else None

    def configured_channel(self) -> str | None:
        """The explicit ``[kubernetes].channel``, or None. Raises when malformed."""
        channel = str(self.cfg.kubernetes.get("channel") or "").strip()
        if not channel:
            return None
        if not _CHANNEL.fullmatch(channel):
            raise BosunError(
                f"[kubernetes].channel is {channel!r}, but it has to name one minor version "
                'in the form "v1.31". Leave it empty to let bosun choose.'
            )
        return channel

    def server_version(self, user: str) -> str | None:
        """The version of the cluster ``user``'s kubeconfig points at, or None.

        Bounded in time, and never an error: the cluster may be out of reach, or
        its credential plugin may want a login that nobody can complete here.
        """
        res = self.wsl.sh(
            SERVER_VERSION_SCRIPT, user=user, timeout=SERVER_VERSION_TIMEOUT, read_only=True
        )
        _, context, answer = res.stdout.partition(f"{_CONTEXT_MARKER}\n")
        # A call that timed out may have lost its output, marker included.
        if not context and not res.timed_out:
            return None
        version = parse_server_version(answer)
        if version is None:
            self.log(
                "the cluster in the current kubeconfig context did not report a version; "
                "not checking kubectl's version skew"
            )
        return version

    def latest_channel(self) -> str:
        """Ask dl.k8s.io what stable is; fall back to a pinned minor."""
        res = self.wsl.sh(
            f"curl -fsSL --max-time 15 {KUBECTL_STABLE_URL}",
            user="root",
            timeout=45,
            read_only=True,
        )
        channel = channel_of(res.out) if res.ok else None
        if channel is None:
            self.log(
                f"could not reach {KUBECTL_STABLE_URL}; using {KUBECTL_FALLBACK_CHANNEL} "
                "(realigned by a later setup, once there is a kubeconfig)"
            )
            return KUBECTL_FALLBACK_CHANNEL
        return channel

    # ── install ───────────────────────────────────────────────────────────
    def add_repository(self, channel: str) -> None:
        """Point apt at one pkgs.k8s.io channel. Replaces any previous one."""
        url = KUBECTL_CHANNEL_URL.format(channel=channel)
        add_apt_source(
            self.wsl,
            key_url=f"{url}Release.key",
            keyring=KUBECTL_KEYRING,
            line=f"deb [signed-by={KUBECTL_KEYRING}] {url} /",
            list_file=KUBECTL_LIST,
        )

    def _install_from(self, channel: str, apt_install, apt_update) -> str | None:
        """Install kubectl at ``channel``'s minor, older or newer than the present one.

        Returns the version kubectl reports afterwards; None when unknown, as in
        a dry run.
        """
        held = self.wsl.sh("apt-mark showhold kubectl", user="root", timeout=30, read_only=True)
        if "kubectl" in held.out.split():
            raise BosunError(
                f"the kubectl package is on hold, so it cannot be switched to {channel}. "
                "Run 'sudo apt-mark unhold kubectl' in the distro and re-run, or set "
                "[kubernetes].channel to the version it is held at."
            )
        self.add_repository(channel)
        apt_update(self.wsl, self.cfg, self.log)
        # A plain install keeps a newer kubectl and still exits 0. Naming the
        # version makes apt select an older one, which -y refuses without
        # --allow-downgrades. Only the package named with a version is
        # downgraded: kubectl has no dependencies. Quoted against globbing.
        version = channel.removeprefix("v")
        apt_install(self.wsl, self.cfg, ["--allow-downgrades", f"'kubectl={version}.*'"], self.log)
        if is_dry_run(self.wsl.runner):
            return None

        client = self.client_version()
        if channel_of(client) != channel:
            self.log(
                f"warning: installed kubectl from the {channel} channel, but the kubectl on "
                f"PATH reports {client or 'no version'}. Another copy may come before the "
                "apt one; check 'type -a kubectl' in the distro."
            )
        return client

    def _switch(self, client: str | None, channel: str, apt_install, apt_update) -> str | None:
        """Move an installed kubectl, now at ``client``, to ``channel``'s minor.

        A failure is a warning, not an error: the installed kubectl still works
        as well as it did before, and the next setup tries again. Returns the
        version kubectl reports afterwards; None when it failed or is unknown.
        """
        try:
            return self._install_from(channel, apt_install, apt_update)
        except BosunError as exc:
            self.log(
                f"warning: kubectl stays at {client or 'its present version'}; "
                f"switching it to the {channel} channel failed: {exc}"
            )
            return None

    def ensure_installed(self, apt_install, apt_update) -> None:
        """Install kubectl if missing, or switch it to a changed explicit channel.

        Raises when kubectl is missing and cannot be installed; a failed switch
        is only a warning. Takes the apt helpers as arguments.
        """
        configured = self.configured_channel()
        if not self.installed():
            channel = configured or self.latest_channel()
            self.log(f"installing kubectl from the {channel} channel")
            self._install_from(channel, apt_install, apt_update)
            return

        client = self.client_version()
        self.log(f"kubectl already installed ({client or 'unknown version'})")
        if configured is None:
            return
        # The client is compared as well: an earlier switch may have replaced
        # the source file and then failed to install from it.
        if configured != self.current_channel() or channel_of(client) not in (None, configured):
            self.log(f"switching kubectl to the configured {configured} channel")
            self._switch(client, configured, apt_install, apt_update)

    def align_to_server(self, server_version: str | None, apt_install, apt_update) -> bool:
        """Switch kubectl to the cluster's minor when out of skew. True when it did.

        Managed offerings trail upstream stable deliberately, so the newest
        kubectl is routinely too new for the cluster you actually have. A failed
        switch is only a warning.
        """
        channel = channel_of(server_version)
        if channel is None:
            return False

        # The channel rather than the client: ensure_installed has applied it or
        # warned that it could not, or in a dry run only said that it would.
        configured = self.configured_channel()
        if configured is not None:
            if not within_skew(configured, server_version):
                self.log(
                    f"warning: the configured kubectl channel {configured} is out of skew with "
                    f"the cluster ({server_version}). Keeping it; set [kubernetes].channel to "
                    f'"{channel}" or leave it empty to change that.'
                )
            return False

        client = self.client_version()
        if within_skew(client, server_version):
            return False

        self.log(
            f"kubectl {client} is out of skew with the cluster ({server_version}); "
            f"switching to the {channel} channel"
        )
        client = self._switch(client, channel, apt_install, apt_update)
        return client is not None and within_skew(client, server_version)


class ProviderTools:
    """Installs one provider's CLI and its credential plugin."""

    def __init__(
        self, wsl: Wsl, cfg: Config, provider: Provider, log: Callable[[str], None]
    ) -> None:
        self.wsl = wsl
        self.cfg = cfg
        self.provider = provider
        self.log = log

    def installed(self) -> bool:
        return self.wsl.ok(f"command -v {self.provider.cli}", user="root", timeout=20)

    def missing_tools(self) -> list[str]:
        return [
            tool
            for tool in self.provider.extra_tools
            if not self.wsl.ok(f"command -v {tool}", user="root", timeout=20)
        ]

    def add_repository(self, apt_update) -> None:
        source = self.provider.apt_source
        if source is None:
            return

        self.log(f"adding the {self.provider.title} apt repository")
        line = (
            source.list_line.format(keyring=source.keyring)
            .replace("$ARCH", "$(dpkg --print-architecture)")
            .replace("$CODENAME", "$(. /etc/os-release && echo $VERSION_CODENAME)")
        )
        add_apt_source(
            self.wsl,
            key_url=source.key_url,
            keyring=source.keyring,
            line=line,
            list_file=source.list_file,
        )
        apt_update(self.wsl, self.cfg, self.log)

    def ensure_installed(self, apt_install, apt_update) -> None:
        if self.installed():
            self.log(f"{self.provider.cli} already installed")
        elif self.provider.apt_source is not None:
            self.add_repository(apt_update)
            apt_install(self.wsl, self.cfg, list(self.provider.apt_source.packages), self.log)
        else:
            self.log(f"warning: bosun has no install recipe for {self.provider.cli}")

    def ensure_extra_tools(self, apt_install) -> list[str]:
        """Install the provider's extra tools that are missing and have a recipe.

        Idempotent: a tool already on PATH is left alone. Returns the tools
        still missing afterwards — those with no recipe. Under --dry-run the
        install scripts are printed rather than run, so a tool installed here
        is not re-probed.
        """
        still_missing: list[str] = []
        for tool in self.missing_tools():
            installer = self.provider.installer_for(tool)
            if installer is None:
                still_missing.append(tool)
                continue
            self.log(f"installing {tool}")
            if installer.packages:
                apt_install(self.wsl, self.cfg, list(installer.packages), self.log)
            res = self.wsl.sh(installer.script, user="root", timeout=600)
            if not res.ok:
                raise BosunError(f"could not install {tool}:\n{(res.stderr or res.out).strip()}")
            if res.out.strip():
                self.log(res.out.strip())
        return still_missing

    def fix_credential_ownership(self, user: str) -> None:
        """Hand the credential directories back to the Linux user.

        Everything above installs as root, and a root-owned ~/.kube/config is
        invisible from the shell the user actually types in: they get "the
        connection to the server localhost:8080 was refused" while a perfectly
        good kubeconfig sits in root's home.
        """
        for directory in self.provider.credential_dirs:
            self.wsl.sh(
                f"install -d -o {user} -g {user} -m 0700 ~{user}/{directory}",
                user="root",
                timeout=30,
            )
            self.wsl.sh(f"chown -R {user}:{user} ~{user}/{directory}", user="root", timeout=60)
