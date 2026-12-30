"""The four commands, wired from the adapters.

Each flow takes every side-effecting dependency as an argument — the process
runner, the logger, the confirmation prompt — so the whole surface runs under
pytest with fakes. Nothing here imports subprocess, reads argv or calls print
directly.
"""

from __future__ import annotations

import pathlib
from collections.abc import Callable

from . import client, diagnose, distro, engines, providers, provision, recovery, tls, vhdx
from . import keepalive as keepalive_mod
from . import kube as kube_mod
from .config import Config
from .exec import BosunError, Runner, Wsl, is_dry_run

Logger = Callable[[str], None]
Confirm = Callable[[str], bool]


def up(
    runner: Runner,
    cfg: Config,
    log: Logger,
    *,
    prompt: bool = True,
    home: pathlib.Path | None = None,
) -> int:
    """Provision the distro into a working container host.

    Idempotent by construction: every step checks the live state first, so a
    second run on a healthy machine changes nothing and restarts nothing.
    """
    spec = engines.get(cfg.engine_name)
    log(f"engine: {spec.name}    exposure: {cfg.expose}")

    name = distro.ensure_ready(runner, cfg, log)
    wsl = Wsl(runner, name)

    # First, because the steps before configure_daemon already write files and
    # restart WSL, for a run that could only fail.
    provision.check_daemon_json(wsl, spec)

    user = distro.resolve_user(wsl, cfg, prompt=prompt)
    distro.ensure_user(wsl, user, log, prompt=prompt)

    # The idle-timeout setting in .wslconfig is likewise read only when the VM
    # starts, so on a WSL that has it, it is written here to share the restart.
    keeper = keepalive_mod.KeepAlive(runner, log, home=home)
    keep = cfg.keepalive.get("enabled", True)
    idle_changed = keep and keeper.uses_setting and keeper.write_setting()

    # wsl.conf governs systemd and the default user, and only takes effect on a
    # cold start — so it is written before anything depends on it.
    if distro.configure_wsl_conf(wsl, cfg, user, log) or idle_changed:
        distro.restart(wsl, runner, log)

    if cfg.distro.get("systemd", True) and not distro.systemd_active(wsl):
        raise BosunError(
            f"systemd is enabled in /etc/wsl.conf but is not PID 1 in {name!r}. "
            "Run 'wsl --shutdown', wait a few seconds, then re-run 'bosun up'. "
            "If it persists, the WSL version may predate systemd support "
            "(needs 0.67.6 or newer - check with 'wsl --version')."
        )

    provision.ensure_engine(wsl, cfg, spec, log)

    cert_dir: pathlib.Path | None = None
    certs_changed = False
    if cfg.tls_enabled:
        provision.apt_install(wsl, cfg, ["openssl"], log)
        certs_changed = tls.generate(wsl, cfg, log)
        cert_dir = tls.export_to_windows(wsl, cfg, spec, log, home)

    daemon_changed = provision.configure_daemon(wsl, cfg, spec, log)
    # The daemon reads its certificate only when it starts.
    if (
        daemon_changed
        or certs_changed
        or not provision.wait_for_engine(wsl, spec, log, attempts=1, delay=0)
    ):
        provision.restart_engine(wsl, spec, log)
        if certs_changed:
            tls.mark_loaded(wsl, cfg, log)

    # Group membership is only read at login, so a change here means the distro
    # has to be restarted before the user can reach the socket without root.
    if distro.ensure_in_group(wsl, user, spec.group, log):
        distro.restart(wsl, runner, log)
        # A dry run only printed the WSL restart, so there is nothing to wait for.
        if not is_dry_run(runner) and not provision.wait_for_engine(wsl, spec, log):
            log(f"{spec.name} did not answer after the WSL restart")
            provision.restart_engine(wsl, spec, log)

    provision.verify(wsl, spec, log)

    # The engine can be listening inside the distro while Windows still cannot
    # reach it: WSL's localhost relay misses listeners that came up during the
    # distro's own boot. Restarting the service once the distro is fully up is
    # what makes the relay notice — so check from the Windows side and repair.
    reachable = True
    if cfg.expose != "unix" and not client.endpoint_reachable(cfg):
        log("endpoint not reachable from Windows yet; restarting the engine")
        provision.restart_engine(wsl, spec, log)
        # A dry run only printed that restart, so looking again proves nothing.
        reachable = is_dry_run(runner) or client.wait_for_endpoint(cfg)
        if not reachable:
            # The steps below are still useful once the relay works.
            log(f"warning: {cfg.endpoint} is still not reachable from Windows")

    if client.ensure_cli(runner, cfg, spec, log):
        client.ensure_context(runner, cfg, spec, log, cert_dir)
        # `docker compose` / `docker buildx` are separate executables the CLI
        # discovers in a plugins directory; installing them onto PATH is not
        # enough on its own.
        client.wire_plugins(runner, cfg, spec, log, home)

    if cfg.kubernetes.get("enabled", False):
        _install_kube(wsl, cfg, log, user)

    # Last, because it is what keeps everything above it true: WSL idles the
    # instance out about a minute after the last Windows-side command, taking
    # the endpoint with it.
    if keep:
        # Older WSL only: dbus-launch is the one command that both satisfies
        # WSL's idle accounting and returns immediately; a minimal image may
        # not ship it.
        needs_dbus = not keeper.uses_setting and not wsl.ok(
            "command -v dbus-launch", user="root", timeout=20
        )
        if needs_dbus:
            provision.apt_install(wsl, cfg, [keepalive_mod.KEEPALIVE_PACKAGE], log, check=False)
        # A dry run only showed that install, so looking again would not find it.
        keeper.enable(wsl, name, assume_dbus=needs_dbus and is_dry_run(runner))

    if not reachable:
        log("")
        log(
            f"Failed: Windows cannot reach {cfg.endpoint}, although {spec.name} is running "
            f"inside {name}. Run 'wsl --shutdown', then 'bosun up' again."
        )
        return 1

    _summarise(cfg, spec, name, log)
    return 0


def _summarise(cfg: Config, spec: engines.EngineSpec, name: str, log: Logger) -> None:
    log("")
    log("Done.")
    log(f"  distro:   {name}")
    log(f"  engine:   {spec.name} ({cfg.expose})")
    if cfg.expose != "unix":
        log(f"  endpoint: {cfg.endpoint}")
        log(f"  context:  {cfg.context}")
    log("")
    log("  Verify:")
    log(f"    wsl -d {name} -- {spec.name} info")
    if cfg.expose != "unix":
        log(f"    {spec.host_cli} --context {cfg.context} info")


def down(
    runner: Runner,
    cfg: Config,
    log: Logger,
    confirm: Confirm,
    *,
    assume_yes: bool = False,
) -> int:
    """Unregister the distro, destroying everything inside it.

    Guarded by an explicit confirmation because this is unrecoverable: images,
    volumes, and any work left in the distro's filesystem all go with it, and
    there is no WSL equivalent of a recycle bin.

    Acts on the configured name only. The other commands adopt a similarly
    named distro, but here that would delete one nobody named.
    """
    names = distro.list_distros(runner)
    name = distro.named(names, cfg.distro_name)
    if name is None:
        near = distro.similar(names, cfg)
        if near is None:
            log(f"no WSL distro matching {cfg.distro_name!r} is registered; nothing to do")
            return 0
        log(
            f"no WSL distro named {cfg.distro_name!r} is registered. {near!r} is similar, but "
            f"was left alone; to unregister it, run: bosun down --distro {near}"
        )
        return 1

    if not assume_yes and not confirm(
        f"Unregister WSL distro {name!r}? This permanently deletes everything in it"
    ):
        log("aborted")
        return 1

    spec = engines.ENGINES.get(cfg.engine_name)
    if spec is not None:
        client.remove_context(runner, cfg, spec, log)

    log(f"unregistering {name}")
    res = distro.unregister(runner, name)
    if not res.ok:
        raise BosunError(f"could not unregister {name}: {res.stderr.strip() or res.stdout.strip()}")

    log(f"{name} unregistered")
    return 0


def status(runner: Runner, cfg: Config, log: Logger) -> int:
    """Report the health of the setup. Exit 0 when every required check passes."""
    spec = engines.get(cfg.engine_name)
    log(f"bosun status - distro {cfg.distro_name!r}, engine {spec.name!r}")
    log("")
    checks = diagnose.run_checks(runner, cfg, spec)
    log(diagnose.render(checks))
    log("")
    # Not a check: it is about the configuration, and must not fail the run.
    if cfg.insecure_host and not cfg.engine["allow_insecure_host"]:
        log(
            f"warning: {cfg.listen_url} is configured without authentication and is not "
            "loopback; 'bosun up' refuses it (see [engine].allow_insecure_host)"
        )

    if diagnose.healthy(checks):
        log("All required checks passed.")
        return 0

    first = next((c for c in checks if c.required and not c.ok), None)
    if first is not None:
        log(f"First failure: {first.name}")
        log("Run 'bosun up' to repair, or 'bosun up --verbose' to see each step.")
    return 1


def shrink(
    runner: Runner,
    cfg: Config,
    log: Logger,
    *,
    clean_only: bool = False,
    prune_all: bool = False,
    vhdx_path: str | None = None,
) -> int:
    """Reclaim disk space from the distro's virtual disk."""
    spec = engines.get(cfg.engine_name)
    name = distro.find(runner, cfg)
    if name is None:
        raise BosunError(f"no WSL distro matching {cfg.distro_name!r} is registered")

    wsl = Wsl(runner, name)
    provision_ok = distro.is_launchable(runner, name)
    if provision_ok:
        vhdx.reclaim_inside(wsl, spec, log, prune_all=prune_all)
    else:
        log(f"{name} will not start; skipping the in-distro cleanup")

    if clean_only:
        log("cleaned inside the distro; skipping the image compaction (--clean-only)")
        return 0

    if vhdx_path:
        cfg = Config(
            distro=cfg.distro,
            engine=cfg.engine,
            client=cfg.client,
            tls=cfg.tls,
            apt=cfg.apt,
            vhdx={**cfg.vhdx, "path": vhdx_path},
        )

    path = vhdx.resolve_path(cfg)
    before = vhdx.size_gb(path)
    vhdx.compact(runner, path, log)
    after = vhdx.size_gb(path)

    log("")
    log(f"  {path}")
    log(f"  {before:.1f} GB -> {after:.1f} GB  (reclaimed {max(0.0, before - after):.1f} GB)")
    return 0


def keepalive(
    runner: Runner,
    cfg: Config,
    log: Logger,
    action: str,
    *,
    distro_name: str | None = None,
) -> int:
    """Turn the keep-alive on or off, report it, or run the supervisor."""
    keeper = keepalive_mod.KeepAlive(runner, log)
    # With a name, neither of these needs a listing. The logon item runs before
    # WSL may be able to give one, and retries by itself; "off" has to work for
    # a distro that is gone too, or its logon item could not be removed.
    given = distro_name if action in ("supervise", "off") else None
    name = given or distro.find(runner, cfg)

    if action == "supervise":
        if name is None:
            raise BosunError("no distro to supervise")
        return keeper.supervise(name)

    if name is None:
        log(f"no WSL distro matching {cfg.distro_name!r} is registered")
        return 1

    wsl = Wsl(runner, name)
    running = distro.is_launchable(runner, name)

    if action == "on":
        keeper.enable(wsl, name)
    elif action == "off":
        keeper.disable(wsl if running else None, name)

    log(f"keep-alive: {keeper.describe(wsl, running)}")
    return 0


def _install_kube(wsl: Wsl, cfg: Config, log: Logger, user: str) -> None:
    """Install kubectl, and a provider's CLI when one is configured."""
    kubectl = kube_mod.Kubectl(wsl, cfg, log)
    kubectl.ensure_installed(provision.apt_install, provision.apt_update)

    name = str(cfg.kubernetes.get("provider") or "").strip()
    provider = providers.get(name) if name else None
    if provider is not None:
        _install_provider(wsl, cfg, provider, log, user)

    # After the provider: reaching the cluster can take its credential plugin,
    # and a kubeconfig the user can read.
    kubectl.align_to_server(
        kubectl.server_version(user), provision.apt_install, provision.apt_update
    )

    if provider is not None and provider.next_steps:
        log(f"next, inside the distro as {user}:")
        for step in provider.next_steps:
            log(f"  {step}")


def _install_provider(
    wsl: Wsl, cfg: Config, provider: providers.Provider, log: Logger, user: str
) -> None:
    """Install a provider's CLI and extra tools."""
    tools = kube_mod.ProviderTools(wsl, cfg, provider, log)
    tools.ensure_installed(provision.apt_install, provision.apt_update)

    missing = tools.ensure_extra_tools(provision.apt_install)
    if missing:
        log(
            f"warning: {provider.title} also needs {', '.join(missing)}, which bosun "
            "cannot install. Install it in the distro before using the cluster."
        )

    # Last: everything above ran as root, and a root-owned kubeconfig is
    # invisible from the user's own shell.
    tools.fix_credential_ownership(user)


def kube(runner: Runner, cfg: Config, log: Logger, action: str) -> int:
    """Report or install the Kubernetes tooling."""
    name = distro.find(runner, cfg)
    if name is None:
        log(f"no WSL distro matching {cfg.distro_name!r} is registered")
        return 1

    wsl = Wsl(runner, name)
    kubectl = kube_mod.Kubectl(wsl, cfg, log)
    provider_name = str(cfg.kubernetes.get("provider") or "").strip()
    provider = providers.get(provider_name) if provider_name else None

    if action == "setup":
        user = distro.resolve_user(wsl, cfg, prompt=False)
        _install_kube(wsl, cfg, log, user)

    installed = kubectl.installed()
    log(
        f"kubectl: {'installed' if installed else 'NOT installed'}"
        + (f" ({kubectl.client_version() or 'unknown version'})" if installed else "")
    )
    if installed:
        log(f"  channel: {kubectl.current_channel() or 'unknown'}")

    if provider is None:
        log("provider: none configured (kubectl only)")
        return 0 if installed else 1

    tools = kube_mod.ProviderTools(wsl, cfg, provider, log)
    ready = tools.installed()
    log(f"provider: {provider.title} - {provider.cli} {'installed' if ready else 'NOT installed'}")
    missing = tools.missing_tools() if ready else list(provider.extra_tools)
    if missing:
        log(f"  missing: {', '.join(missing)}")

    return 0 if (installed and ready and not missing) else 1


def repair(runner: Runner, cfg: Config, log: Logger) -> int:
    """Unstick a WSL install that has stopped responding, then re-check.

    Never unregisters a distro or touches Windows features — both destroy a
    filesystem, and `bosun down` is where that lives, behind a confirmation.
    """
    log("repairing the WSL install (nothing here deletes a distro)")
    recovery.Recovery(runner, log).recover()

    name = distro.find(runner, cfg)
    if name is None:
        log(f"no WSL distro matching {cfg.distro_name!r} is registered")
        return 1
    if not distro.is_launchable(runner, name):
        log(f"{name} still will not start. Try again from an Administrator terminal.")
        return 1

    log(f"{name} is responding again; checking the rest")
    return status(runner, cfg, log)
