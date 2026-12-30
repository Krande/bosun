"""Installing and configuring the container engine inside the distro.

All privileged work runs through ``wsl -u root`` (see :mod:`bosun.distro` for
why there is no sudoers drop-in). Each step is idempotent: re-running ``bosun
up`` on a provisioned machine should change nothing and restart nothing.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence

from . import daemonjson
from .config import Config
from .engines import EngineSpec
from .exec import ABSENT, BosunError, Wsl, is_dry_run

# What apt and dpkg print when another process holds the lock.
#
# Matched after the fact rather than probed for beforehand, because there is no
# reliable way to ask "is apt busy?" from outside the operation:
#
#   * dpkg takes fcntl locks. `flock -n` reports the lock FREE while dpkg holds
#     it — verified on a live distro — because flock and fcntl locks do not
#     interact on Linux. So the obvious pre-flight check silently always passes.
#   * `fuser` does observe them, but lives in psmisc, which a minimal image need
#     not carry.
#   * Probing process names matches long-lived daemons that never hold the lock
#     at all. `pgrep -f '(apt|...|snapd)'` matches snapd and every snapfuse
#     mount, both of which run permanently — so the wait never ended early and
#     every run burned its full patience window before forcing a dpkg repair
#     that nothing had asked for.
#
# All three are also races: apt can take the lock between the check and the run.
# Running the command and reading the failure is the only signal that is both
# accurate and free of assumptions about how the lock is implemented.
LOCK_MARKERS = (
    "could not get lock",
    "unable to acquire the dpkg frontend lock",
    "is another process using it",
    "temporarily unavailable",
    "waiting for cache lock",
)


def is_lock_error(res) -> bool:
    """True when a failed apt run failed because something else held the lock."""
    blob = f"{res.stdout}\n{res.stderr}".lower()
    return any(marker in blob for marker in LOCK_MARKERS)


def run_apt(
    wsl: Wsl,
    script: str,
    log: Callable[[str], None],
    *,
    attempts: int = 6,
    delay: int = 10,
    timeout: int = 1800,
):
    """Run an apt command, retrying while another process holds the lock.

    A fresh WSL distro routinely runs unattended-upgrades on first boot, so
    contention is the normal case rather than an edge case. Failures that are
    not lock contention return immediately — retrying a broken mirror six times
    just delays the error by a minute.

    Once the retries are exhausted the background upgrade is stopped and any
    interrupted dpkg state is repaired, because waiting indefinitely on a job
    nobody asked for is worse than pre-empting it.
    """
    res = None
    for attempt in range(1, attempts + 1):
        res = wsl.sh(script, user="root", timeout=timeout)
        if res.ok or not is_lock_error(res):
            return res
        if attempt < attempts:
            log(f"apt lock held by another process; retrying in {delay}s ({attempt}/{attempts})")
            # A bounded wait for whoever holds the apt lock.
            # nosemgrep: python.lang.best-practice.sleep.arbitrary-sleep, python.lang.best-practice.arbitrary-sleep
            time.sleep(delay)

    log("apt still locked; stopping unattended-upgrades and repairing dpkg state")
    wsl.sh("systemctl stop unattended-upgrades.service", user="root", timeout=60)
    wsl.sh("DEBIAN_FRONTEND=noninteractive dpkg --configure -a", user="root", timeout=300)
    return wsl.sh(script, user="root", timeout=timeout)


# What apt prints when an index could not be fetched. `apt-get update` treats
# these as warnings and exits 0 — verified on a WSL distro with no working DNS,
# where every mirror failed to resolve and the update still "succeeded". The
# install that followed then found no candidates for anything, and the failure
# surfaced two steps later as a misleading "distro packages insufficient".
FETCH_FAILURE_MARKERS = (
    "failed to fetch",
    "some index files failed to download",
    "temporary failure resolving",
    "could not resolve",
)

# Failures that mean name resolution is broken rather than a mirror being down.
DNS_MARKERS = ("temporary failure resolving", "could not resolve")

DNS_HINT = (
    "\n\nThe distro cannot resolve host names. On WSL this is usually the NAT "
    "DNS proxy being blocked by a VPN or corporate security agent. Fixes, in "
    "order: 'wsl --update' (recent WSL tunnels DNS through Windows by default), "
    "or set 'dnsTunneling=true' under [wsl2] in %USERPROFILE%\\.wslconfig, then "
    "'wsl --shutdown' and re-run bosun up."
)


def fetch_failed(res) -> bool:
    """True when apt could not download one or more indexes, whatever its exit code."""
    blob = f"{res.stdout}\n{res.stderr}".lower()
    return any(marker in blob for marker in FETCH_FAILURE_MARKERS)


def dns_failed(res) -> bool:
    blob = f"{res.stdout}\n{res.stderr}".lower()
    return any(marker in blob for marker in DNS_MARKERS)


def apt_update(wsl: Wsl, cfg: Config, log: Callable[[str], None]) -> None:
    flags = " ".join(cfg.apt_flags())
    log("apt update")
    # Error-Mode=any makes apt itself exit non-zero on a failed fetch; apt older
    # than 2.1.16 ignores the unknown option, which is why the output is also
    # checked below.
    res = run_apt(
        wsl,
        f"DEBIAN_FRONTEND=noninteractive apt-get {flags} -o APT::Update::Error-Mode=any update -y",
        log,
        timeout=600,
    )
    if not res.ok or fetch_failed(res):
        detail = (res.stderr.strip() or res.stdout.strip()).splitlines()[-10:]
        raise BosunError(
            "apt update failed inside the distro. This is almost always DNS or a "
            "proxy rather than bosun:\n" + "\n".join(detail) + (DNS_HINT if dns_failed(res) else "")
        )


def apt_install(
    wsl: Wsl,
    cfg: Config,
    packages: Sequence[str],
    log: Callable[[str], None],
    *,
    check: bool = True,
) -> bool:
    """Install packages. Returns success; raises only when ``check``."""
    flags = " ".join(cfg.apt_flags())
    names = " ".join(packages)
    log(f"apt install {names}")
    res = run_apt(
        wsl,
        f"DEBIAN_FRONTEND=noninteractive apt-get {flags} install -y "
        f"--no-install-recommends {names}",
        log,
    )
    if not res.ok and check:
        raise BosunError(f"failed to install {names}:\n{res.stderr.strip()}")
    return res.ok


def engine_present(wsl: Wsl, spec: EngineSpec) -> bool:
    """Whether the distro has the engine's command. Raises when it cannot tell.

    WSL appends the Windows PATH, where Docker Desktop keeps a ``docker`` script
    that only says it is not set up for this distro. That is not an engine here.
    """
    return wsl.present(
        f"found=$(command -v {spec.name}) || exit {ABSENT}\n"
        f"case $found in /mnt/*) exit {ABSENT};; esac",
        f"{spec.name} is installed",
        timeout=15,
    )


def service_unit_present(wsl: Wsl, spec: EngineSpec) -> bool:
    """Whether systemd knows the engine's service. Raises when it cannot tell.

    The list is taken first and searched afterwards: in a pipeline a systemctl
    that fails looks the same as a list without the unit.
    """
    unit = f"{spec.service}.service"
    return wsl.present(
        "units=$(systemctl list-unit-files) || exit 1\n"
        '[ -n "$units" ] || { echo "systemctl listed no units" >&2; exit 1; }\n'
        f'while read -r unit _; do [ "$unit" != {unit} ] || exit 0; done <<< "$units"\n'
        f"exit {ABSENT}",
        f"{unit} exists",
        timeout=20,
    )


def add_upstream_repo(wsl: Wsl, cfg: Config, spec: EngineSpec, log: Callable[[str], None]) -> None:
    """Add the engine vendor's apt repo and signing key."""
    repo = spec.upstream_repo
    if repo is None:
        raise BosunError(f"no upstream repo configured for engine {spec.name!r}")

    log(f"adding the {spec.name} upstream apt repository")
    wsl.sh("install -d -m 0755 -o root -g root /etc/apt/keyrings", user="root", timeout=30)
    apt_install(wsl, cfg, ["ca-certificates", "curl", "gnupg"], log)

    res = wsl.sh(
        f"set -o pipefail; curl -fsSL {repo.key_url} | gpg --batch --yes --dearmor -o {repo.keyring}",
        user="root",
        timeout=120,
    )
    if not res.ok:
        raise BosunError(
            f"could not fetch the {spec.name} signing key:\n{res.stderr.strip()}"
            + (DNS_HINT if dns_failed(res) else "")
        )
    wsl.sh(f"chmod a+r {repo.keyring}", user="root", timeout=15)

    # $ARCH and $CODENAME are left for the distro's own shell to expand, so the
    # line is correct on arm64 and on whichever release is actually installed.
    line = repo.list_line.replace("$ARCH", "$(dpkg --print-architecture)").replace(
        "$CODENAME", "$(. /etc/os-release && echo $VERSION_CODENAME)"
    )
    res = wsl.sh(f'echo "{line}" > {repo.list_file}', user="root", timeout=30)
    if not res.ok:
        raise BosunError(f"could not write {repo.list_file}:\n{res.stderr.strip()}")

    apt_update(wsl, cfg, log)


def ensure_engine(wsl: Wsl, cfg: Config, spec: EngineSpec, log: Callable[[str], None]) -> None:
    """Install the engine, preferring the distro's own packages.

    The distro packages need no third-party repo and are usually sufficient, so
    they are tried first; the vendor repo is a fallback rather than the default.
    A first attempt that installs nothing is not an error, but one that leaves
    only the command or only the service is.

    The fallback purges the distro packages, so it is only for a distro that has
    no engine: none at the start of the run, and neither the command nor the
    service after the first attempt. A probe without an answer raises.
    """
    had_engine = engine_present(wsl, spec)
    if had_engine and service_unit_present(wsl, spec):
        log(f"{spec.name} already installed")
        return

    apt_update(wsl, cfg, log)

    log(f"installing {spec.name} from the distro repositories")
    # An engine from elsewhere can conflict with these; apt would remove it.
    keep = ["--no-remove"] if had_engine else []
    apt_install(wsl, cfg, [*keep, *spec.distro_packages], log, check=False)
    found = {
        f"the {spec.name} command": engine_present(wsl, spec),
        f"{spec.service}.service": service_unit_present(wsl, spec),
    }
    if all(found.values()):
        log(f"{spec.name} installed from the distro repositories")
        return

    if had_engine or any(found.values()):
        missing = " and ".join(what for what, there in found.items() if not there)
        # No advice to remove it: that leaves a mask, which counts as a service.
        message = (
            f"{spec.name} is incomplete in the distro (missing: {missing}), and installing the "
            "distro packages did not fix that.\n"
            "bosun does not replace an engine that is already there. In the distro, reinstall "
            "the package it came from, then re-run bosun up."
        )
        if spec.purge_deletes_data:
            message += (
                f" For example:\n\n    sudo apt-get install --reinstall {spec.purge_deletes_data}"
                f"\n\nDo not purge {spec.purge_deletes_data}: that deletes all images, containers "
                "and volumes."
            )
        raise BosunError(message)

    if spec.upstream_repo is None:
        raise BosunError(
            f"{spec.name} is not available from the distro repositories and has no "
            "upstream repo configured"
        )

    log(f"distro packages insufficient; falling back to the {spec.name} upstream repo")
    for pkg in spec.conflicts:
        wsl.sh(f"apt-get -y purge {pkg}", user="root", timeout=300)
    add_upstream_repo(wsl, cfg, spec, log)
    apt_install(wsl, cfg, spec.upstream_repo.packages, log)

    if not engine_present(wsl, spec):
        raise BosunError(f"{spec.name} still not on PATH after installation")


def check_daemon_json(wsl: Wsl, spec: EngineSpec) -> None:
    """Raise BosunError when the live daemon.json cannot be read or parsed."""
    daemonjson.parse(wsl.read_existing_bytes(spec.daemon_json), spec.daemon_json)


def configure_daemon(wsl: Wsl, cfg: Config, spec: EngineSpec, log: Callable[[str], None]) -> bool:
    """Write daemon.json and the systemd drop-in. Returns True when changed.

    Only writes when the live file does not already express the desired state,
    so a no-op ``bosun up`` does not restart the engine and kill containers.
    """
    override_dir = f"/etc/systemd/system/{spec.service}.service.d"
    override_path = f"{override_dir}/bosun.conf"

    # Both read before either is written, so a failed read changes nothing. Nor
    # does a daemon.json that does not parse: needs_update raises.
    current = wsl.read_existing_bytes(spec.daemon_json)
    current_override = wsl.read_existing_file(override_path)
    changed = False

    if daemonjson.needs_update(current, cfg, spec):
        log(f"writing {spec.daemon_json}")
        wsl.sh(f"mkdir -p {spec.daemon_dir()}", user="root", timeout=15)
        if current.strip():
            backup = f"{spec.daemon_json}.bosun.bak"
            # The first backup is the file from before bosun, so it is kept.
            # Moved into place, so a copy cut short never passes for it.
            res = wsl.sh(
                f"[ -e {backup} ] || "
                f"{{ cp {spec.daemon_json} {backup}.tmp && mv {backup}.tmp {backup}; }}",
                user="root",
                timeout=15,
                display=f"cp {spec.daemon_json} {backup} (unless it exists)",
            )
            if not res.ok:
                raise BosunError(
                    f"could not back up {spec.daemon_json} to {backup}, so it was left as is: "
                    f"{res.stderr.strip() or res.returncode}"
                )
        res = wsl.write_file(spec.daemon_json, daemonjson.render(current, cfg, spec), mode="0644")
        if not res.ok:
            raise BosunError(f"could not write {spec.daemon_json}: {res.stderr.strip()}")
        changed = True
    else:
        log(f"{spec.daemon_json} already correct")

    want_override = daemonjson.systemd_override(spec)
    if current_override.strip() != want_override.strip():
        log("writing the systemd drop-in")
        wsl.sh(f"mkdir -p {override_dir}", user="root", timeout=15)
        # Checked, unlike before: a failed write here left the packaged unit's
        # -H fd:// in place, so the engine kept refusing to start while bosun
        # reported the repair as done.
        res = wsl.write_file(override_path, want_override, mode="0644")
        if not res.ok:
            raise BosunError(
                f"could not write {override_path}: {res.stderr.strip() or res.returncode}"
            )
        reload_res = wsl.sh("systemctl daemon-reload", user="root", timeout=60)
        if not reload_res.ok:
            raise BosunError(f"systemctl daemon-reload failed: {reload_res.stderr.strip()}")
        changed = True

    return changed


def stray_daemons(wsl: Wsl, spec: EngineSpec) -> list[str]:
    """PIDs of engine daemons systemd does not own.

    A daemon started by hand — ``nohup dockerd &``, which is exactly what the
    script bosun replaces fell back to — keeps holding the socket and the TCP
    port while ``systemctl status`` cheerfully reports the service as failed.
    The restart then fails with an address-in-use error that looks nothing like
    its actual cause, so these have to be found and stopped first.
    """
    main_pid = wsl.sh(
        f"systemctl show {spec.service} -p MainPID --value",
        user="root",
        timeout=20,
        read_only=True,
    ).out
    listed = wsl.sh(f"pgrep -x {spec.daemon}", user="root", timeout=20, read_only=True)
    if not listed.ok:
        return []
    return [pid for pid in listed.out.split() if pid and pid != main_pid]


def stop_stray_daemons(wsl: Wsl, spec: EngineSpec, log: Callable[[str], None]) -> bool:
    """Stop any hand-started daemon. Returns True when one was stopped.

    Containers it is running will stop with it. There is no way to hand them
    over to systemd's daemon, so the caller is expected to have warned first.
    """
    pids = stray_daemons(wsl, spec)
    if not pids:
        return False

    log(f"stopping {spec.daemon} started outside systemd (pid {', '.join(pids)})")
    wsl.sh(f"kill {' '.join(pids)}", user="root", timeout=30)
    if is_dry_run(wsl.runner):  # still running, so there is no exit to wait for
        return True

    for _ in range(10):
        if not stray_daemons(wsl, spec):
            return True
        # A bounded poll for the daemon to exit.
        # nosemgrep: python.lang.best-practice.sleep.arbitrary-sleep, python.lang.best-practice.arbitrary-sleep
        time.sleep(2)

    remaining = stray_daemons(wsl, spec)
    if remaining:
        log(f"{spec.daemon} did not exit; sending SIGKILL")
        wsl.sh(f"kill -9 {' '.join(remaining)}", user="root", timeout=30)
        # A short wait for the kernel to end it and release the socket.
        # nosemgrep: python.lang.best-practice.sleep.arbitrary-sleep, python.lang.best-practice.arbitrary-sleep
        time.sleep(2)
    return True


def _engine_error(wsl: Wsl, spec: EngineSpec, problem: str) -> BosunError:
    """An error with the daemon's own journal, which says why; systemctl does not."""
    journal = wsl.sh(
        f"journalctl -u {spec.service} -n 30 --no-pager",
        user="root",
        timeout=60,
        read_only=True,
    )
    return BosunError(f"{problem}\n\n--- last journal lines ---\n{journal.stdout.strip()}")


def restart_engine(wsl: Wsl, spec: EngineSpec, log: Callable[[str], None]) -> None:
    """Restart the engine. Raises BosunError unless its API answers afterwards.

    A dry run only prints the restart, so it does not wait for an answer.
    """
    # Before systemd's daemon can bind, anything already holding the socket has
    # to let go — see stop_stray_daemons.
    stop_stray_daemons(wsl, spec, log)

    log(f"restarting {spec.service}")
    wsl.sh(f"systemctl enable {spec.service}", user="root", timeout=90)
    res = wsl.sh(f"systemctl restart {spec.service}", user="root", timeout=180)
    if not res.ok:
        raise _engine_error(wsl, spec, f"{spec.service} failed to start:\n{res.stderr.strip()}")
    if is_dry_run(wsl.runner):
        return
    start = time.monotonic()
    if not wait_for_engine(wsl, spec, log):
        waited = round(time.monotonic() - start)
        raise _engine_error(
            wsl, spec, f"{spec.name} is not responding: waited {waited}s for {spec.service}.service"
        )


def wait_for_engine(
    wsl: Wsl, spec: EngineSpec, log: Callable[[str], None], *, attempts: int = 20, delay: int = 3
) -> bool:
    """Poll the engine's API until it answers. Returns False when it never does.

    Probed as root: at this point the invoking user's new group membership has
    not taken effect yet, so a permission error on the socket would be
    indistinguishable from a daemon that never came up.
    """
    for _ in range(attempts):
        if wsl.ok(f"{spec.name} info", user="root", timeout=20):
            log(f"{spec.name} is responding")
            return True
        # A bounded poll for the engine to answer.
        # nosemgrep: python.lang.best-practice.sleep.arbitrary-sleep, python.lang.best-practice.arbitrary-sleep
        time.sleep(delay)
    return False


def verify(wsl: Wsl, spec: EngineSpec, log: Callable[[str], None]) -> None:
    """Report the versions of the engine's bundled sub-commands."""
    for sub in spec.verify:
        res = wsl.sh(f"{spec.name} {sub}", user="root", timeout=30, read_only=True)
        label = f"{spec.name} {sub}"
        log(f"  {label}: {res.out.splitlines()[0] if res.ok and res.out else 'unavailable'}")
