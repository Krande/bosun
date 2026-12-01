# CHANGELOG

## v0.3.0 (2026-12-01)


### Feature

* keep-alive via .wslconfig, Ubuntu 26.04 default, and fail loudly when apt cannot fetch (#4) ([`5ae60b5`](https://github.com/Krande/bosun/commit/5ae60b5a39116b8eafce04c656d6958d13f582c1))

<details><summary>Details</summary>

On a fresh corporate Windows machine, `bosun up` failed with `curl: (6)
Could not resolve host: download.docker.com`, after reporting `distro
packages insufficient`. Neither message pointed at the real cause. This
PR fixes the faults that hid it, moves the default distro to Ubuntu
26.04 LTS, and makes `.wslconfig` the keep-alive mechanism on current
WSL.

##### apt update failures were silently ignored

The distro had no working DNS: WSL 2.1.5's NAT DNS proxy was being
refused. `apt-get update` reports fetch failures as `W:` warnings and
**exits 0**, so `apt_update()` treated a run that downloaded nothing as
a success. Every install afterwards found no candidates.

- `apt-get update` now runs with `-o APT::Update::Error-Mode=any`. apt
older than 2.1.16 ignores the option, so the output is also checked for
fetch-failure markers.
- When the failure is name resolution, the error suggests `wsl --update`
or `dnsTunneling=true`.
- The signing-key fetch runs with `set -o pipefail`. Without it, a
failed `curl` was masked by `gpg`'s exit code.

##### The distro-package path could never succeed

`distro_packages` asked for `docker-buildx-plugin` and
`docker-compose-plugin`. Those names exist only in Docker's upstream
repository, so apt rejected the whole transaction on every Ubuntu
release, and every install fell back to download.docker.com.

- The Ubuntu names are now used: `docker-buildx` and
`docker-compose-v2`.
- Both are added to `conflicts`, so the upstream fallback purges them
before installing the `-plugin` packages.

##### Default distro: Ubuntu-26.04

Ubuntu 26.04 LTS is in `wsl --list --online` on current WSL. Verified
end to end: `bosun up` installs Docker from the distro repositories
(buildx 0.30.1, compose 2.40.3, engine 29.1.3), and every check in
`bosun status` passes.

##### Keep-alive through `.wslconfig` on current WSL

Current WSL has a per-instance idle timer: `[general]
instanceIdleTimeout`. This is different from `[wsl2] vmIdleTimeout`,
which the module docstring correctly rules out. Measured on WSL 3.0.5
with the dbus keep-alive off, sampling every 30 s:

| Setting | Result |
| --- | --- |
| none | instance stopped by the first sample (< 40 s) |
| `[general] instanceIdleTimeout=-1` | running, port 2375 answering, at
every sample through 246 s |

On WSL >= 3.0.5:

- `bosun up` writes that one key to `%USERPROFILE%\.wslconfig` before
its own WSL restart. The setting is read at VM start, so it takes effect
in the same run.
- The edit uses the section-preserving `wslconf.set_key`. The new
`wslconf.remove_key` is used by `bosun keepalive off`.
- No supervisor, logon item or dbus is set up. An existing supervisor
and logon item from an earlier bosun are removed.
- `bosun keepalive` reports `held by .wslconfig (...)`.

`IDLE_SETTING_MIN = (3, 0, 5)` is the version this was measured on, not
the version the key was introduced in. Below it, or when `wsl --version`
can't be parsed, the dbus mechanism is used exactly as before. Lower the
threshold only after measuring on an older WSL.

##### Tests

371 pass and ruff is clean. New tests cover:

- `apt-get update` exiting 0 with fetch warnings
- the DNS hint, shown only for name-resolution failures
- the Ubuntu package names
- parsing localised `wsl --version` output
- `.wslconfig` writes being idempotent and preserving other settings
- retiring the old supervisor
- `keepalive off` removing only its own key
- `up` writing the setting before the WSL restart

</details>


### Fix

* install kubelogin on kube setup, and remember the --provider choice (#5) ([`fc6d182`](https://github.com/Krande/bosun/commit/fc6d1827bb764a354877b1793c3cade3ea87a494))

<details><summary>Details</summary>

## Problem

```
> bosun kube setup --provider azure
...
warning: Azure Kubernetes Service also needs kubelogin, which no apt repository ships. ...
provider: Azure Kubernetes Service - az installed
  missing: kubelogin

> bosun kube status
provider: none configured (kubectl only)
```

and kubectl against an Entra-ID AKS cluster then fails with `exec:
executable kubelogin not found`.

Two root causes:

1. **kubelogin was declared but never installed.** `AZURE.extra_tools =
("kubelogin",)` was only used to *report* the tool as missing; nothing
could install it.
2. **`--provider` was not remembered.** It was only the top config layer
for one run (`cli._overrides`), so the next `bosun kube status` (or
`bosun up`) had no provider.

#### Fix

**kubelogin**
- New `ToolInstaller` and `Provider.extra_tool_installers` (plus
`Provider.next_steps`) in `providers.py`;
`ProviderTools.ensure_extra_tools()` in `kube.py` runs them generically.
`kube.py` still names no cloud.
- Azure's recipe resolves the latest kubelogin release tag, downloads
`kubelogin-linux-{amd64,arm64}.zip` plus its published `.sha256` from
that same release, runs `sha256sum -c`, and installs to
`/usr/local/bin/kubelogin`. Unsupported arch fails loudly.
`curl`/`unzip` are apt-installed first.
- Not `az aks install-cli`: it always installs a kubectl as well, which
would shadow the apt kubectl whose channel and skew bosun manages.
- Idempotent (skipped when `kubelogin` is on PATH); under `--dry-run`
the recipe is printed, not run. A failed download or checksum fails
setup instead of warning.
- Setup then prints the next steps (`az login`, `az aks get-credentials
...`, `kubelogin convert-kubeconfig -l azurecli`). bosun doesn't run
these because there is no kubeconfig yet. The README explains why
`convert-kubeconfig -l azurecli` matters.

**Remembering the provider**
- New last entry on the config search path: a per-user file
(`%APPDATA%\bosun\bosun.toml` on Windows,
`$XDG_CONFIG_HOME/bosun/bosun.toml` elsewhere). The order is now `-c`,
`$BOSUN_TOML`, `./bosun.toml`, then the per-user file.
- `bosun kube setup --provider X` writes `enabled = true` / `provider =
"X"` into `[kubernetes]` of the file bosun read, or the per-user file
when there is none, and prints the path. It's a line edit, not a
re-serialise: other settings and comments are kept, and the result is
parsed back and refused if it doesn't read as intended (e.g. an inline
`kubernetes = {...}` table). `--dry-run` only says where it would write.
`kube status` never writes.
- `bosun config` now shows `resolved.config_file`.

#### Tests

`tests/test_kube.py` (fake-WSL style) covers:
- every declared extra tool has an installer;
- install when missing, and skip when present;
- the checksum is verified before install;
- arch handling;
- no kubectl in the recipe;
- a failed checksum fails setup;
- dry-run runs nothing;
- the setup flow installs the plugin and prints next steps;
- `setup --provider` then `status` reports the provider;
- an existing `./bosun.toml` keeps its other keys and comments and is
the file written;
- dry-run and status don't write;
- `set_values` edge cases.

`conftest.py` gains an autouse fixture pointing the per-user config dir
and cwd at a temp dir, so no test touches a real config.

`pixi run test`: 388 passed. `pixi run lint`: clean.

🤖 Generated with [Claude Code](https://claude.com/claude-code)

https://claude.ai/code/session_013iYuG5ZfnxY9Fi8u7gNNcC

Co-authored-by: Claude Opus 5.5 <noreply@anthropic.com>

</details>


## v0.2.1 (2026-09-18)


### Chore

* render the changelog so squashed PR bodies stay readable (#2) ([`325484e`](https://github.com/Krande/bosun/commit/325484e56180d656ec67040deaa45f34d0b53925))


### Fix

* stop `bosun up` hanging forever on a first distro install (#3) ([`e50e155`](https://github.com/Krande/bosun/commit/e50e15514a70aba9e061432d5bcb040fbc1471ee))

<details><summary>Details</summary>

On a fresh machine `bosun up` sat on `installing Ubuntu-24.04`
indefinitely and opened a WSL window nobody asked for. Closing the
window changed nothing. Two separate faults combined into one unbounded
wait.

##### wsl.exe does not stop at installing

Since WSL 2.0 it then launches the new distro so its first-boot wizard
can ask for a username and password, and `wsl --install` does not return
until that is answered. Nothing is watching it during a bosun run — that
window was the wizard.

`--no-launch` registers the image and stops there; bosun creates the
account itself a few steps later. `register()` already documented
avoiding that wizard as its whole reason for existing; it just never got
the chance to run, because the install ahead of it never returned.

The launching form is retried only when wsl.exe rejects the flag by
quoting it back (pre-2.0). Any other failure is a real one, and the
winget fallback handles it better than a second attempt that hangs.
Checked against WSL 2.7.3: a genuine error names the distro, not the
option, so the retry does not misfire.

##### The timeout could not expire

`subprocess.run` kills only the direct child on `TimeoutExpired`, then
re-reads the pipes **with no timeout at all**. Helper processes that
inherited those pipes keep them open, so the 1800s budget became a read
that never returned — the `trying winget` fallback was unreachable no
matter how long you waited.

`run()` now drives `Popen` directly, ends the whole process tree
(`taskkill /F /T`, falling back to `proc.kill()`), and bounds the output
collection that follows.

##### Launcher names

`register()` guessed from a hard-coded list. Recent WSL ships a distro
as a plain archive and installs no launcher executable at all, so there
may be nothing to call. wsl.exe is asked first, the launcher is the
fallback, and its name is derived from the distro (`Ubuntu-24.04` →
`ubuntu2404.exe`, `ubuntu.exe`) rather than enumerated. A run that finds
none now says so instead of returning silently.

##### Tests

8 new, 357 passing, ruff clean — the wizard is suppressed; the retry
fires only on a rejected flag; a genuine failure reaches winget without
a second attempt; register prefers wsl over a launcher and falls back
correctly; launcher-name derivation; a timeout ends the tree and keeps
what was written; a child outliving the kill still times out.

🤖 Generated with [Claude Code](https://claude.com/claude-code)

Co-authored-by: Claude Opus 5 (1M context) <noreply@anthropic.com>

</details>


## v0.2.0 (2026-09-13)


### Feature

* keep-alive, kube and repair commands, and seven real-machine fixes (#1) ([`2e1cce3`](https://github.com/Krande/bosun/commit/2e1cce3b3a7f37389f8da3f63e2de70321c0f459))


## v0.1.0 (2026-09-11)


### Feature

* initial bosun CLI for WSL container-host setup ([`032e7e1`](https://github.com/Krande/bosun/commit/032e7e12a38eac5dea9bf4f8ef15838bd466395e))

<details><summary>Details</summary>

Extracts the WSL + container-engine setup from a personal admin script into
an installable CLI, with the machine-specific bits turned into configuration
so the repo can be public.

Commands: up (provision, idempotent), status (read-only report), shrink
(reclaim vhdx space), down (unregister), config (print resolved settings).

Structure follows deputy: pure decision logic (config, wslconf, daemonjson,
engines) separated from one injectable process adapter (exec), with flows
taking every side-effecting dependency as an argument. 163 tests run against
a fake runner on Linux with no WSL involved, using a virtual clock so the
real retry budgets stay meaningful without the suite waiting them out.

Changes from the original script:

- No sudoers drop-in and no sudo password prompt. Privileged steps run over
  `wsl -u root`, which needs no credentials. The old temporary NOPASSWD entry
  granted the same access but collected a secret and left the machine
  weakened if the process died before its cleanup.
- daemon.json is merged rather than overwritten, and only written when it
  actually differs, so re-running does not restart the engine.
- /etc/wsl.conf is parsed and edited, preserving unrelated sections.
- TLS binds to the configured host rather than 0.0.0.0.
- Certificate subject, username, distro, ports and context are configuration.
- Container engine is a table entry rather than an assumption; podman is
  registered but fails fast as not implemented.
- Status markers fall back to ASCII when the console cannot encode them,
  which on Windows is any time the output is piped.

CI, PR checks and releases are delegated to deputy, pinned to v0.5.6 — below
v0.5.2 a fresh install resolves a GitPython release that breaks tagging
silently. pixi.lock is committed and CI runs through pixi with `--locked`, so
contributors and CI resolve the same pytest and ruff.

</details>

