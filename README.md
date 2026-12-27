# bosun

A small CLI that sets up WSL with a container engine on Windows, so you get a
working `docker` without Docker Desktop.

I needed this on my own machines and got tired of redoing the steps by hand.
Sharing it in case it saves someone else the afternoon. It does what I needed
and not much more.

The steps it automates: install a distro, create a user, turn on systemd,
install the engine, stop its unit file from fighting its own config file, expose
an endpoint, grant socket access, wire up a client context. None of it is
secret — it's all in various docs — it's just tedious, and a couple of the
failure modes are genuinely confusing if you haven't hit them before.

```console
$ bosun up
engine: docker    exposure: tcp
distro ready: Ubuntu-26.04
user dev exists
docker already installed
/etc/docker/daemon.json already correct
docker is responding

Done.
  distro:   Ubuntu-26.04
  engine:   docker (tcp)
  endpoint: tcp://127.0.0.1:2375
  context:  bosun
```

## Getting started with pixi

```console
# 1. install bosun
pixi global install bosun --git https://github.com/Krande/bosun

# 2. provision (asks for a Linux username the first time)
bosun up

# 3. check it worked
bosun status
docker ps
```

`bosun up` is safe to re-run, so if something drifts after a Windows update or a
WSL reset, run it again.

To pin a version:

```console
pixi global install bosun --git https://github.com/Krande/bosun --tag v0.3.0
```

To skip the prompt entirely:

```console
bosun up --user dev --no-prompt
```

## Commands

| Command | What it does |
| --- | --- |
| `bosun up` | Provision the distro into a working container host. Safe to re-run. |
| `bosun status` | Report what works and what does not. Changes nothing. |
| `bosun shrink` | Reclaim disk space from the distro's virtual disk. |
| `bosun keepalive` | Hold the distro open so the endpoint keeps answering. |
| `bosun repair` | Unstick a WSL install that stopped responding. Never deletes a distro. |
| `bosun kube` | kubectl, and a managed-cluster CLI. Opt-in. |
| `bosun down` | Unregister the distro. Destructive; asks first. Needs the exact name, from `[distro].name` or `--distro`. |
| `bosun config` | Print the resolved settings and exit. |

All of them take `--dry-run` (reads execute, writes are only printed) and
`--verbose` (echo each command).

### `bosun status`

Checks run in dependency order, so the first failure is usually the thing to fix
and the ones below it are consequences:

```console
$ bosun status
bosun status - distro 'Ubuntu-26.04', engine 'docker'

  ✓ distro registered ......................... ok  (Ubuntu-26.04)
  ✓ distro starts ............................. ok
  ✓ default user .............................. ok  (dev)
  ✓ systemd is PID 1 .......................... ok
  ✓ docker installed .......................... ok  (/usr/bin/docker)
  ✗ docker service active ..................... FAIL  (inactive)
  ✗ dev in the docker group ................... FAIL  (rootless access needs this)
  ...

First failure: docker service active
Run 'bosun up' to repair, or 'bosun up --verbose' to see each step.
```

(It falls back to `+`/`x` markers when the console can't encode the glyphs,
which on Windows is any time you pipe the output.)

When `wsl.exe` does not answer, or fails to list the distros, bosun does not take
that for "no distro". `status` reports a failed check with what `wsl.exe` said,
and `up`, `down`, `shrink`, `keepalive` and `kube` stop with that error before
they change anything. `bosun repair` is the one to try then: it does its recovery
before it asks for a listing.

### `bosun keepalive`

The one that stops `docker` mysteriously dying.

WSL idles an instance out about a minute after its last Windows-side command,
and the localhost forward to the engine dies with it. So `docker` works right
after `bosun up` and then stops — and every command you run to investigate
wakes the distro back up and reports everything healthy, which is what makes it
so confusing.

`bosun up` turns this on by default. To inspect or change it:

```console
$ bosun keepalive
keep-alive: held by .wslconfig ([general] instanceIdleTimeout=-1)

$ bosun keepalive off     # remove it; takes effect after the next wsl --shutdown
$ bosun keepalive on      # set it again
```

On WSL 3.0.5 and newer this is a single setting in `%USERPROFILE%\.wslconfig`,
which bosun adds without touching anything else in the file:

```ini
[general]
instanceIdleTimeout=-1
```

It is read when the WSL VM starts, so `bosun up` writes it before its own WSL
restart. The file keeps its encoding (UTF-8, or UTF-16 little-endian with a
byte order mark) and line endings, and one in any other encoding is refused.
Measured with nothing else holding the distro: without the setting the
instance was stopped within 40 seconds; with it, it was still running and
serving the engine port after four minutes. On upgrade, bosun removes the
older supervisor and logon item described below.

#### Older WSL

Before that setting existed, bosun holds the distro by running `dbus-launch`
through `wsl.exe` — the one command that both satisfies WSL's idle accounting
and returns immediately. `bosun keepalive` then reports
`armed, supervised, re-armed at logon`. Most of the obvious alternatives
simply do not work:

| Attempt | Result |
| --- | --- |
| `.wslconfig` `[experimental] vmIdleTimeout` | unknown key |
| `.wslconfig` `[wsl2] vmIdleTimeout=-1` | no effect |
| a systemd unit running `sleep infinity` | no effect |
| `wsl.conf` `[boot] command=dbus-launch true` | no effect |
| `wsl.exe --exec dbus-launch true` from Windows | **works** |

`vmIdleTimeout` cannot help by construction — it governs the virtual machine,
whose timer only starts once every instance has already terminated (the
per-instance timer is `[general] instanceIdleTimeout`, above). WSL counts
only processes created by a Windows-side `wsl.exe` invocation; anything started
inside the instance is ignored ([microsoft/WSL#13416](https://github.com/microsoft/WSL/issues/13416),
fine on 2.5.10, broken from 2.6.1 on).

A small supervisor keeps watch and re-arms after a `wsl --shutdown`, registered
as an HKCU `Run` value — no administrator rights, and Task Manager lists it
under Startup apps, so bosun is not the only way to see or stop it. It logs to
`%LOCALAPPDATA%\bosun-keepalive.log`.

Turn it off with `[keepalive] enabled = false` if you would rather manage it
yourself.

### `bosun shrink`

A WSL virtual disk grows to fit what you put in it and never shrinks back.
Delete a hundred gigabytes of image layers and the filesystem inside reports the
space as free while `ext4.vhdx` stays exactly as large as it ever got.

`bosun shrink` frees space inside the distro first, runs `fstrim`, and only then
compacts the disk image. Order matters: compaction reclaims only blocks the
filesystem has already released. What it removes inside the distro:

| | Removed |
| --- | --- |
| always | the apt package cache and packages apt no longer needs (`apt-get clean`, `apt-get autoremove`) |
| by default | dangling images (untagged, used by no container) and dangling build cache (`docker image prune -f`, `docker builder prune -f`) |
| with `--prune-all` | **all stopped containers**, **all images no container uses** (tagged ones too), unused networks and all unused build cache (`docker system prune -af`) |

Without `--prune-all` it never removes a container, a network or a tagged image.
Volumes are kept either way. A prune that fails is reported as a warning and the
shrink goes on.

Compaction needs an **elevated prompt** — `diskpart` can't attach the disk
otherwise. `--clean-only` does just the in-distro half, with or without
`--prune-all`, and needs no elevation.

### `bosun kube`

Off by default — a container host does not need kubectl, and adding apt
repositories to a machine that never asked for them is not a favour.

```toml
[kubernetes]
enabled = true
provider = "azure"     # or "" for kubectl only
```

Or `bosun kube setup --provider azure`, or `BOSUN_KUBERNETES=1
BOSUN_KUBE_PROVIDER=azure`. `kube setup --provider` remembers the choice: it
writes `enabled = true` and `provider = "..."` into the `[kubernetes]` section
of the bosun.toml it read — or, when there is none, the per-user file (see
[Configuration](#configuration)) — and prints the path. Only those two keys are
touched; every other setting and comment in the file is kept. So a later
`bosun kube status` or `bosun up` still knows the provider without the flag.
`--dry-run` shows where it would write and writes nothing. It does not create a
file that `-c` or `$BOSUN_TOML` names: a missing one is an error, as for every
other command.

For Azure, setup installs the `az` CLI from Microsoft's apt repository and
**kubelogin**, the credential plugin an Entra-ID-integrated cluster cannot be
reached without (kubectl dropped its built-in azure auth provider in 1.26, so
the kubeconfig `az aks get-credentials` writes names `kubelogin` as an exec
plugin). No apt repository ships kubelogin, so bosun downloads the latest
release zip for the distro's architecture (amd64 or arm64) from its GitHub
releases, verifies it against the release's published `.sha256`, and installs it
to `/usr/local/bin/kubelogin`. It is skipped when `kubelogin` is already on
PATH, so re-running setup is safe. bosun deliberately does not use `az aks
install-cli`, which would also install a second kubectl that shadows the apt one
whose channel bosun manages.

bosun does not log in or fetch a kubeconfig for you — it does not know which
cluster you want. After setup, inside the distro as your own user:

```sh
az login
az aks get-credentials --resource-group <resource-group> --name <cluster>
kubelogin convert-kubeconfig -l azurecli
```

The last step switches the kubeconfig's exec entry from device-code login to
reusing your `az login` session, so kubectl stops asking you to sign in again
whenever a token expires. Re-run it after every `get-credentials`, which
rewrites the entry.

`kubectl` is provider-neutral and talks to any cluster you have a kubeconfig
for. Everything cloud-specific — the CLI, its apt source, its credential plugin
— lives in a provider table, and the install logic names no cloud at all.
Azure is implemented; `aws` and `google` are recognised names that fail
immediately rather than installing a CLI bosun cannot then use.

Two things it handles that are easy to get wrong:

- **There is no "latest" channel.** Every `pkgs.k8s.io` URL names one minor, so
  a channel has to be chosen before the apt source can even be written.
- **Version skew.** kubectl supports one minor either side of the API server,
  and managed offerings deliberately trail upstream stable — so a fresh install
  from the stable channel is out of skew against a real cluster more often than
  not. When your Linux user has a kubeconfig with a current context, `kube
  setup` (and `up` with kubernetes enabled) asks that cluster for its version,
  and if kubectl is more than one minor away it switches the repository and
  kubectl to the cluster's own minor, downgrading kubectl if needed. So re-run
  `bosun kube setup` after fetching a kubeconfig. A cluster that does not answer
  within about 20 seconds, or wants an interactive login, is skipped with a note.

To choose the version yourself, set `channel = "v1.31"` under `[kubernetes]`.
Setup switches an installed kubectl when the channel changes, and an explicit
channel wins over the cluster's version: bosun then only warns about the skew. A
kubectl package on hold (`apt-mark hold`) is never changed. When an installed
kubectl cannot be switched, because of a hold or because apt fails, setup warns,
keeps the version you have and tries again on the next run.

Installs run as root, then the credential directories are handed back to your
Linux user. A root-owned `~/.kube/config` is invisible from the shell you type
in, and you get *"connection to the server localhost:8080 was refused"* while a
perfectly good kubeconfig sits in root's home.

### `bosun repair`

For when `wsl.exe` hangs, or a distro will neither start nor stop, and `bosun
up` can't get far enough to fix anything. It shuts WSL down, clears the
host-side processes that outlive the shutdown, then bounces the WSL service
(that last step needs an elevated prompt and is skipped without one), and
re-runs the status checks.

It will **not** unregister a distro or touch Windows features. Both destroy a
filesystem, and a command called `repair` shouldn't do that behind your back —
`bosun down` is where that lives, behind a confirmation.

## Configuration

bosun runs fine with no config file. If you want one, settings resolve from
three layers, most-specific first:

```
CLI flag  ->  env var (BOSUN_*)  ->  bosun.toml  ->  built-in default
```

Copy [`bosun.toml.example`](bosun.toml.example) to `bosun.toml` and keep only
the lines you change. A real config is usually short:

```toml
[distro]
user = "dev"

[engine]
expose = "tls"
```

bosun reads exactly one config file, the first of:

1. the path given with `-c`;
2. `$BOSUN_TOML`;
3. `./bosun.toml` in the current directory;
4. the per-user file: `%APPDATA%\bosun\bosun.toml` on Windows,
   `$XDG_CONFIG_HOME/bosun/bosun.toml` (default `~/.config`) elsewhere.

A file named by `-c` or `$BOSUN_TOML` has to exist. An unknown section or key, or
a value of the wrong type, is an error naming the file and the key, not a
silent fall back to the default. Boolean env vars take `1`/`true`/`yes`/`on` or
`0`/`false`/`no`/`off`, in any case.

`bosun up --port N` sets the port of the mode in force, wherever that mode was
set: `port` for `tcp`, `tls_port` for `tls`. In `unix` mode it is an error.

The per-user file is found from any directory, which is why choices bosun
remembers for you (such as `kube setup --provider`) land there when no other
file is in use.

`bosun config` prints what a given setup actually resolves to — including which
file it read, under `resolved.config_file` — which is the quickest way to find
out why something isn't taking effect. When the configuration has mistakes it
lists all of them on stderr, prints what the rest resolves to, and exits with 2.
(A file that cannot be read or parsed at all gives only that error.)

Env vars: `BOSUN_TOML`, `BOSUN_DISTRO`, `BOSUN_USER`, `BOSUN_ENGINE`,
`BOSUN_EXPOSE`, `BOSUN_HOST`, `BOSUN_ALLOW_INSECURE_HOST`, `BOSUN_PORT`,
`BOSUN_TLS_PORT`, `BOSUN_CONTEXT`, `BOSUN_INSTALL_CLI`, `BOSUN_KEEPALIVE`,
`BOSUN_KUBERNETES`,
`BOSUN_KUBE_PROVIDER`, `BOSUN_KUBE_CHANNEL`, `BOSUN_VHDX`.

### Which distro

A distro you name, with `--distro`, `BOSUN_DISTRO` or `[distro].name`, is matched
exactly, though not on case, which WSL ignores too: `bosun up` uses that one or
installs it, and the other commands say when it is not registered. If you name
none, the default is `Ubuntu-26.04`, and when that is not registered bosun uses
the first distro whose name contains `[distro].match` (`ubuntu`). A `bosun.toml`
that only repeats the default name counts as naming none. `bosun down` never uses
a similar distro.

## An engine that is already there

`bosun up` never removes an engine it finds in the distro. If `docker` is on the
distro's `PATH` but systemd has no `docker.service`, it tries to add the distro's
own packages, without letting apt remove anything, and otherwise stops and says
what is missing. It only replaces the distro's packages with the vendor's when
the distro has confirmed that neither the command nor the service is there. A
check that fails or times out stops the run instead.

## Exposure modes

`[engine].expose` decides how Windows reaches the engine. Worth picking
deliberately, because reaching a container engine's API is equivalent to root on
the machine.

| Mode | Endpoint | Who can use it |
| --- | --- | --- |
| `tcp` (default) | `tcp://127.0.0.1:2375` | Any process running as you. No authentication. |
| `tls` | `tcp://127.0.0.1:2376` | Only holders of a client certificate bosun issues. |
| `unix` | none | Nothing outside the distro. Use `wsl -- docker ...`. |

`tcp` on loopback is the convenient default and is what a single-user dev
machine usually wants. Use `tls` on a shared or untrusted host, or any time you
move `host` off `127.0.0.1` — binding elsewhere without TLS publishes root in
the distro to that network.

So `bosun up` refuses `tcp` when `[engine].host` is not loopback (`127.0.0.0/8`,
`::1` or `localhost`; any other name counts as not loopback). To do it anyway,
set `allow_insecure_host = true` in `[engine]`, or `BOSUN_ALLOW_INSECURE_HOST=1`;
`bosun up` then logs a warning. Only `up` refuses, because only `up` exposes the
engine: every other command still works with such a host. `bosun status` shows a
warning, and `bosun config` prints the settings, reports the refusal and exits
with 2. `tls` and `unix` are never refused.

With `host = "0.0.0.0"` or `"::"` the engine listens on every interface, and the
client context and the status checks use `127.0.0.1`. For any other host in
`tls` mode, add it to `san_ip` or `san_dns` in `[tls]` before the certificates
are generated, or clients will reject the server's.

In `tls` mode bosun acts as its own small CA: it generates the CA, a server
certificate and a client certificate inside the distro, then exports only the
client half to `%USERPROFILE%\.docker`. The CA key and server key never leave
the distro. Subjects come from `[tls]`, and the defaults name no person,
organisation or country.

`bosun up` reuses the certificates while they are good. It signs new ones with
the same CA, and restarts the engine once to load them, when they expire within
30 days, do not match their keys or the CA, or when `host` or the names in
`[tls]` changed. A specific `host` is added to the server certificate's names
for you. A new CA is made only when the old one is expiring or unusable.

If the export directory already holds the `ca.pem`, `cert.pem` or `key.pem` of
another CA, they are kept beside the new ones as `ca.pem.bosun.bak.1` and so on.

## Privileges

bosun doesn't create a sudoers drop-in and doesn't ask for a Linux password to
provision.

`wsl.exe -u root` already gives an unauthenticated root shell inside a distro —
the Windows user owns the distro image, and WSL doesn't pretend otherwise. So
privileged steps just run as root. The alternative (which my original script
used) is to prompt for a sudo password, write a temporary `NOPASSWD` entry into
`/etc/sudoers.d`, and remove it in a `finally` — same access, but it collects a
secret to get there and leaves the machine weakened if the process dies at the
wrong moment.

The one remaining password prompt is for setting a *new* Linux user's password,
for your own later convenience. bosun never needs it and never stores it.

## Layout

```
src/bosun/
  cli.py          argparse surface
  flows.py        up / down / status / shrink
  config.py       the three-layer config stack          (pure)
  engines.py      per-engine profiles                   (pure)
  wslconf.py      /etc/wsl.conf editing                 (pure)
  daemonjson.py   daemon.json desired state             (pure)
  exec.py         the only module that imports subprocess
  distro.py       find / install / register / users
  provision.py    apt, engine install, daemon, service
  tls.py          certificate generation and export
  client.py       Windows CLI and context
  vhdx.py         disk discovery and compaction
  diagnose.py     the status checks
```

Decisions live in pure functions and the process layer is one adapter passed in
as an argument, which means the tests can run the whole `up` flow against a fake
runner on a Linux CI box with no WSL involved.

The engine is a table entry rather than an assumption. Docker is implemented.
Podman is registered as a known name that isn't wired up, so asking for it fails
immediately rather than half-provisioning a machine — its rootless model needs a
per-user socket unit instead of a system daemon with a `hosts` array, which is
more than a table entry's worth of work.

## Development

```console
git clone https://github.com/Krande/bosun
cd bosun
pixi run test      # pytest
pixi run lint      # ruff check + format --check
```

Or without pixi: `pip install -e ".[dev]" && pytest -q`.

`pixi.lock` is committed, so the dev environment resolves identically for
everyone and CI runs the same pytest and ruff you do. CI checks the lock with
`--locked`, which fails if it has drifted from `pyproject.toml` — so if you
change a dependency, commit the regenerated lock alongside it.

The suite uses a virtual clock — `sleep` advances a fake `monotonic` instead of
actually waiting — so the real retry budgets stay meaningful without the suite
sitting through them.

CI, PR checks and releases run on [deputy](https://github.com/Krande/deputy);
see `deputy.toml`.

PR titles must be conventional commits, and deputy accepts exactly three types:
`feat` (minor bump), `fix` (patch), `chore` (no bump), each with an optional
scope. Anything else fails the check — so `chore(ci):` rather than `ci:`, and
`chore(docs):` rather than `docs:`. A PR also needs exactly one `release-*`
label.

## License

MIT — see [LICENSE](LICENSE).
