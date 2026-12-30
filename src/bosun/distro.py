"""Finding, installing and preparing the WSL distro.

Privilege note — bosun does **not** create a temporary NOPASSWD sudoers
drop-in, and does not ask for a Linux password in order to provision.

``wsl.exe -u root`` already gives an unauthenticated root shell inside the
distro: the Windows user owns the distro image, so WSL does not pretend
otherwise. The pre-bosun script prompted for a sudo password, wrote a
``/etc/sudoers.d`` entry granting NOPASSWD on a list that included
``/usr/bin/bash`` (which is simply unrestricted root, spelled at length), and
removed it in a ``finally`` — leaving the machine permanently weakened if the
process was killed between the two. Running the privileged steps as root
directly is both simpler and strictly safer: nothing persists, nothing can leak,
and no secret is ever collected.

The only remaining password prompt is for setting a *new* Linux user's password,
which is for the human's later convenience and is never needed by bosun itself.
"""

from __future__ import annotations

import getpass
import re
import secrets
import string
import time
from collections.abc import Callable

from . import programs, wslconf
from .config import Config
from .exec import ABSENT, BosunError, Result, Runner, Wsl

# What useradd will actually accept. Checked before the account is created,
# because useradd's own refusal is a bare exit code and a message about an
# "invalid user name" that does not say which rule was broken.
VALID_USERNAME = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")


def validate_username(username: str) -> str:
    """Return ``username`` if Linux will accept it, else explain why not."""
    candidate = (username or "").strip()
    if not VALID_USERNAME.match(candidate):
        raise BosunError(
            f"{candidate!r} is not a valid Linux username: lowercase letters, digits, "
            "'-' and '_', starting with a letter or underscore, at most 32 characters."
        )
    return candidate


def generate_password(length: int = 20) -> str:
    """A password for an account nobody asked to choose one for.

    Used when a new account has to be created with no console to prompt at. A
    sudo-capable account with no password at all is worse: it cannot be used
    interactively later, and the failure shows up long after this run.
    """
    alphabet = string.ascii_letters + string.digits + "!@#%^*-_=+"
    return "".join(secrets.choice(alphabet) for _ in range(length))


# The only names WSL registers a distro under. A line that is anything else is a
# message, whatever language it is in.
DISTRO_NAME = re.compile(r"[A-Za-z0-9._-]+")

# Where WSL keeps its registrations, one GUID-named subkey each. Its service
# builds every listing from this key.
LXSS_KEY = r"Software\Microsoft\Windows\CurrentVersion\Lxss"


def registered_count() -> int:
    """How many distros the registry says this user has, without asking wsl.exe.

    Raises OSError when the key cannot be read, and ImportError off Windows.
    """
    import winreg

    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, LXSS_KEY)
    except FileNotFoundError:
        return 0  # WSL has never run for this user
    with key:
        subkeys = [winreg.EnumKey(key, i) for i in range(winreg.QueryInfoKey(key)[0])]
    return sum(name.startswith("{") for name in subkeys)


def list_distros(runner: Runner) -> list[str]:
    """Registered WSL distro names. Empty only when there really are none.

    ``wsl.exe -l -q`` emits UTF-16LE, which :func:`~bosun.exec.decode_output`
    detects. Falls back to the verbose table when the quiet listing comes back
    empty: it also has the distros that are being installed or converted. Its
    header is localised (English "NAME", Norwegian "NAVN", ...) and so is
    skipped by position rather than by matching text.

    wsl.exe does not say "none" in a way that can be relied on: with ``-q`` it
    prints nothing, with ``-v`` it fails with a localised message and no error
    code, and where WSL is not installed yet it fails differently again. So
    "none" is taken from the registry. When that does not confirm it, the answer
    is not known and BosunError is raised: a distro taken for missing would get
    a second one installed beside it.
    """
    res = runner.run(["wsl.exe", "-l", "-q"], timeout=20, read_only=True)
    names = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
    if res.ok and not names:
        res = runner.run(["wsl.exe", "-l", "-v"], timeout=20, read_only=True)
        rows = [ln.replace("*", " ", 1).split() for ln in res.stdout.splitlines() if ln.strip()]
        # A row ends in the WSL version, 1 or 2; a line of a message does not.
        names = [row[0] if row and row[-1].isdigit() else "" for row in rows[1:]]
    if res.ok and names and all(DISTRO_NAME.fullmatch(name) for name in names):
        return names

    try:
        count = registered_count()
        if count == 0:
            return []
        registry = f"the registry has {count}"
    except (OSError, ImportError) as exc:
        registry = f"the registry could not be read: {exc}"
    raise BosunError(f"could not list the WSL distros ({registry}). wsl.exe said: {res.reason}")


def named(names: list[str], wanted: str) -> str | None:
    """``wanted`` as it is registered. WSL ignores case in distro names."""
    return next((name for name in names if name.lower() == wanted.lower()), None)


def similar(names: list[str], cfg: Config) -> str | None:
    """The first distro whose name contains ``[distro].match``."""
    return next((n for n in names if cfg.distro_match and cfg.distro_match in n.lower()), None)


def find(runner: Runner, cfg: Config) -> str | None:
    """The distro bosun should target, or None when it is not registered.

    A name somebody chose is that distro or none. Only the built-in default
    adopts a similar one, so an existing Ubuntu-22.04 is reused rather than a
    second distro being installed beside it.
    """
    names = list_distros(runner)
    name = named(names, cfg.distro_name)
    return name if name or cfg.distro_chosen else similar(names, cfg)


def is_launchable(runner: Runner, name: str, *, timeout: int = 25) -> bool:
    """True when a root shell can be started — i.e. the distro really is ready.

    Checked instead of trusting the listing: a distro can appear in ``wsl -l``
    while still unpacking, and every later step would fail confusingly.
    """
    return runner.run(
        ["wsl.exe", "-d", name, "-u", "root", "--", "true"], timeout=timeout, read_only=True
    ).ok


# wsl.exe does not stop at installing: it then launches the new distro so its
# first-boot wizard can ask for a username and password. Nothing is watching
# that wizard during a bosun run, and wsl --install does not return until it is
# answered, so the install hangs indefinitely on an unattended machine. The
# flag suppresses the launch; bosun creates the account itself afterwards.
NO_LAUNCH = "--no-launch"

# Downloading and unpacking a distro image is slow on a cold network.
INSTALL_TIMEOUT = 1800


def _wsl_install(runner: Runner, name: str) -> Result:
    """``wsl --install`` with the interactive first-run wizard suppressed.

    ``--no-launch`` needs WSL 2.0 or newer. Older wsl.exe rejects the command
    line and quotes the offending option back, which is the only signal worth
    retrying on — any other failure is a real one and the caller's fallbacks
    should handle it rather than a second attempt that hangs.
    """
    res = runner.run(["wsl.exe", "--install", "-d", name, NO_LAUNCH], timeout=INSTALL_TIMEOUT)
    if not res.ok and NO_LAUNCH in res.combined:
        res = runner.run(["wsl.exe", "--install", "-d", name], timeout=INSTALL_TIMEOUT)
    return res


def install(runner: Runner, cfg: Config, log: Callable[[str], None]) -> None:
    """Install the configured distro, trying each available mechanism in turn.

    Three strategies, because which of them works varies between Windows
    installations in ways bosun cannot detect up front: the edition, whether the
    Store is reachable, and how the machine is provisioned all matter.
    """
    name = cfg.distro_name

    log(f"installing {name} (this can take several minutes)")
    res = _wsl_install(runner, name)
    if res.ok:
        return

    log(f"wsl --install failed ({res.reason})")
    pkg = _winget_id(name)
    if pkg and runner.run(["winget", "--version"], timeout=30, read_only=True).ok:
        log(f"trying winget: {pkg}")
        # winget exits non-zero when the package is already installed, so its
        # exit code cannot distinguish success from failure here; the
        # launchability probe in ensure_ready is the real check.
        runner.run(
            [
                "winget",
                "install",
                "--exact",
                "--id",
                pkg,
                "--accept-package-agreements",
                "--accept-source-agreements",
            ],
            timeout=INSTALL_TIMEOUT,
        )
        return

    raise BosunError(
        f"could not install {name}. Install it manually (Microsoft Store, or "
        f"'wsl --install -d {name}' from an elevated prompt) and re-run bosun up."
    )


def _winget_id(distro_name: str) -> str | None:
    """The winget package that registers this distro, if bosun knows one."""
    match = re.fullmatch(r"ubuntu(?:-(\d\d)\.(\d\d))?", distro_name.lower())
    if match is None:
        return None
    return "Canonical.Ubuntu" + (f".{match[1]}{match[2]}" if match[1] else "")


def _launchers(distro_name: str) -> list[str]:
    """Candidate launcher executables for a distro, most specific first.

    Derived from the distro name rather than listed, because the launcher is
    named after the release it ships (``Ubuntu-24.04`` -> ``ubuntu2404.exe``)
    and a hard-coded list goes stale with every new one.
    """
    base = "".join(ch for ch in distro_name.split("-")[0] if ch.isalnum()).lower()
    digits = "".join(ch for ch in distro_name if ch.isdigit())
    names = [f"{base}{digits}.exe"] if digits else []
    names.append(f"{base}.exe")
    return names


def register(runner: Runner, name: str, log: Callable[[str], None]) -> None:
    """Give an installed-but-unregistered distro a filesystem, wizard-free.

    Reached when the install left an image with nothing unpacked yet — the
    winget path does that, and so does an install interrupted part way.

    wsl.exe is asked first because recent WSL releases ship a distro as a
    plain archive and install no launcher executable at all, so there may be
    nothing to call. The launcher is the fallback: its ``install --root`` does
    the same first-run unpack without the username/password wizard, which
    would otherwise block on stdin that nobody is watching.
    """
    if _wsl_install(runner, name).ok:
        return

    for launcher in _launchers(name):
        if programs.find_program(launcher) is not None:
            log(f"registering via {launcher}")
            runner.run([launcher, "install", "--root"], timeout=INSTALL_TIMEOUT)
            return

    log(f"no launcher found for {name}; it may need one manual start before bosun can use it")


def ensure_ready(runner: Runner, cfg: Config, log: Callable[[str], None]) -> str:
    """Return the name of a launchable distro, installing one if needed."""
    name = find(runner, cfg)

    if name is None:
        if not cfg.distro.get("install", True):
            raise BosunError(
                f"no WSL distro matching {cfg.distro_name!r} is registered and "
                "[distro].install is false"
            )
        install(runner, cfg, log)
        # By name only: a similar distro that turned up is not the one installed.
        name = named(list_distros(runner), cfg.distro_name) or cfg.distro_name
        if not is_launchable(runner, name):
            register(runner, name, log)
            name = named(list_distros(runner), cfg.distro_name) or name

    if not is_launchable(runner, name):
        raise BosunError(
            f"WSL distro {name!r} is not registered or will not start. Run 'wsl -l -v' "
            "to inspect it, start it once manually, then re-run bosun up."
        )

    log(f"distro ready: {name}")
    return name


def current_user(wsl: Wsl) -> str | None:
    """The distro's current default login user, if it has one."""
    res = wsl.sh("whoami", timeout=15, read_only=True)
    name = res.out
    return name if res.ok and name and name != "root" else None


def resolve_user(wsl: Wsl, cfg: Config, *, prompt: bool = True) -> str:
    """Decide which Linux username to provision.

    Order: ``[distro].user`` / ``BOSUN_USER`` -> the distro's existing default
    user -> an interactive prompt. Deliberately never defaults to the Windows
    account name, which is how a personal or employer-specific identity ends up
    baked into a config that gets committed.
    """
    if cfg.user:
        return validate_username(cfg.user)

    existing = current_user(wsl)
    if existing:
        return existing  # already created; Linux accepted it once already

    if not prompt:
        raise BosunError(
            "no Linux username configured. Set [distro].user in bosun.toml, "
            "pass --user, or set BOSUN_USER."
        )

    try:
        entered = input("Linux username to create: ").strip()
    except (EOFError, KeyboardInterrupt) as exc:
        # No console to prompt at — a scheduled run, or stdin redirected.
        raise BosunError(
            "no Linux username configured and no console to ask at. Set [distro].user "
            "in bosun.toml, pass --user, or set BOSUN_USER."
        ) from exc
    if not entered:
        raise BosunError("a Linux username is required")
    return validate_username(entered)


def ensure_user(wsl: Wsl, user: str, log: Callable[[str], None], *, prompt: bool = True) -> None:
    """Create ``user`` if missing and put them in the sudo group.

    Runs as root over ``wsl -u root``, so it needs no existing credentials. A
    password is requested only when the account is genuinely new, and only
    because a sudo-capable account with no password is awkward to use later —
    bosun itself never needs it and never stores it.
    """
    # id exits with 1 for "no such user".
    probe = f"id -u {user}; rc=$?; [ $rc -ne 1 ] || exit {ABSENT}; exit $rc"
    if wsl.present(probe, f"user {user} exists", timeout=15):
        log(f"user {user} exists")
    else:
        log(f"creating user {user}")
        res = wsl.sh(f"useradd -m -s /bin/bash {user}", user="root", timeout=60)
        if not res.ok:
            raise BosunError(f"could not create user {user}: {res.stderr.strip()}")
        if prompt:
            _set_password(wsl, user, log)

    wsl.sh(f"usermod -aG sudo {user}", user="root", timeout=30)


def _set_password(wsl: Wsl, user: str, log: Callable[[str], None]) -> None:
    """Set the new account's password, piping it to chpasswd over stdin.

    Passed on stdin rather than interpolated into the shell command so it never
    appears in a process listing or a shell history inside the distro.
    """
    try:
        pw = getpass.getpass(f"Password for new Linux user {user} (blank to generate one): ")
    except (EOFError, KeyboardInterrupt):
        # No console to prompt at. Generating beats leaving the account without
        # one: a sudo-capable account with no password cannot be used
        # interactively later, and that surfaces long after this run.
        print()
        pw = generate_password()
        log(f"no console for a password prompt; generated one for {user}")
        log(f"  set your own with: wsl -d <distro> -u root passwd {user}")
    if not pw:
        pw = generate_password()
        log(f"generated a password for {user}")
        log(f"  set your own with: wsl -d <distro> -u root passwd {user}")
    res = wsl.sh("chpasswd", user="root", stdin=f"{user}:{pw}\n", timeout=30)
    if not res.ok:
        log(f"warning: could not set password for {user}: {res.stderr.strip()}")


def ensure_in_group(wsl: Wsl, user: str, group: str, log: Callable[[str], None]) -> bool:
    """Add ``user`` to ``group``. Returns True when membership changed.

    The return value matters: group membership is only picked up by new login
    sessions, so a change means the caller must restart WSL before the engine is
    usable without sudo.
    """
    # On what id prints: it also fails for a group id that has no name.
    probe = f'case " $(id -nG {user}) " in *" {group} "*) ;; *) exit {ABSENT};; esac'
    if wsl.present(probe, f"{user} is in the {group} group", timeout=15):
        return False
    res = wsl.sh(f"usermod -aG {group} {user}", user="root", timeout=30)
    if not res.ok:
        raise BosunError(f"could not add {user} to the {group} group: {res.stderr.strip()}")
    log(f"added {user} to the {group} group (needs a WSL restart to take effect)")
    return True


def configure_wsl_conf(wsl: Wsl, cfg: Config, user: str, log: Callable[[str], None]) -> bool:
    """Set the default user and systemd flag in ``/etc/wsl.conf``.

    Returns True when the file changed, meaning WSL must be restarted for the
    settings to apply. Read-modify-write through :mod:`bosun.wslconf` so that
    unrelated sections already in the file survive.
    """
    current = wsl.read_existing_file("/etc/wsl.conf")
    want = wslconf.with_default_user(current, user)
    if cfg.distro.get("systemd", True):
        want = wslconf.with_systemd(want)

    if want.strip() == current.strip():
        return False

    log("updating /etc/wsl.conf")
    res = wsl.write_file("/etc/wsl.conf", want, mode="0644", owner="root:root")
    if not res.ok:
        raise BosunError(f"could not write /etc/wsl.conf: {res.stderr.strip()}")
    return True


def systemd_active(wsl: Wsl) -> bool:
    """True when systemd is PID 1 inside the distro."""
    res = wsl.sh("ps -p 1 -o comm=", user="root", timeout=15, read_only=True)
    return res.ok and res.out == "systemd"


def restart(wsl: Wsl, runner: Runner, log: Callable[[str], None], *, wait: int = 3) -> None:
    """Shut WSL down so wsl.conf and group changes take effect on next start."""
    log("restarting WSL")
    wsl.shutdown()
    # A bounded wait: nothing reports that WSL has finished shutting down.
    # nosemgrep: python.lang.best-practice.sleep.arbitrary-sleep, python.lang.best-practice.arbitrary-sleep
    time.sleep(wait)
    if wsl.distro:
        runner.run(["wsl.exe", "-d", wsl.distro, "-u", "root", "--", "true"], timeout=60)


def unregister(runner: Runner, name: str, timeout: int = 300) -> Result:
    """Permanently delete a distro and everything in it."""
    runner.run(["wsl.exe", "--shutdown"], timeout=60)
    return runner.run(["wsl.exe", "--unregister", name], timeout=timeout)
