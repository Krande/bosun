"""Optional mutual TLS for the engine's TCP endpoint (``[engine].expose = "tls"``).

The default ``tcp`` mode exposes an unauthenticated API on loopback. Anything
running as the Windows user can reach it, and reaching a container engine's API
is equivalent to root on the machine — so on a shared or untrusted host, or when
the endpoint is bound anywhere other than 127.0.0.1, use this mode instead.

bosun acts as its own small CA: it generates a CA, a server certificate for the
daemon and a client certificate for Windows, all inside the distro, then exports
only the client half to ``%USERPROFILE%``. The CA private key never leaves the
distro. Every part of the certificate subject comes from ``[tls]`` in
bosun.toml, so the shipped default identifies nobody and no organisation.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import ipaddress
import os
import pathlib
import re
import shlex
import tempfile
from collections.abc import Callable

from .config import Config
from .engines import EngineSpec
from .exec import BosunError, Wsl, is_dry_run

# Exported to Windows. The CA key and the server key are deliberately absent:
# the client needs to verify the daemon and prove itself, nothing more.
CLIENT_FILES = ("ca.pem", "cert.pem", "key.pem")

CLIENT_EXTENSIONS = "extendedKeyUsage = clientAuth\n"

# Certificates are renewed this long before they expire.
MARGIN_DAYS = 30

# Marks the lines the check script reports with, because a login shell's
# profile may print lines of its own.
REPORT = "bosun-tls "


def _host_san(cfg: Config) -> tuple[str, str] | None:
    """``("IP" | "DNS", value)`` for ``[engine].host``, or None for a wildcard."""
    # A zone index (fe80::1%eth0) cannot be expressed in a certificate.
    host = str(cfg.engine.get("host") or "").strip().strip("[]").split("%")[0]
    if not host:
        return None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "DNS", host
    return None if ip.is_unspecified else ("IP", str(ip))


def _same_name(kind: str, a: str, b: str) -> bool:
    if kind == "IP":
        with contextlib.suppress(ValueError):
            return ipaddress.ip_address(a) == ipaddress.ip_address(b)
    return a.lower() == b.lower()


def openssl_config(cfg: Config) -> str:
    """The x509 extensions file for the server certificate.

    The SANs matter more than the CN here: modern TLS clients ignore the CN
    entirely, so a certificate without a matching SAN is rejected even though
    it looks correct in ``openssl x509 -text``. The address clients are told to
    use, ``[engine].host``, is therefore always among them.
    """
    sans = {
        "DNS": [str(name) for name in cfg.tls.get("san_dns") or []],
        "IP": [str(ip) for ip in cfg.tls.get("san_ip") or []],
    }
    host = _host_san(cfg)
    if host and not any(_same_name(host[0], known, host[1]) for known in sans[host[0]]):
        sans[host[0]].append(host[1])

    lines = [
        "subjectAltName = @alt_names",
        "basicConstraints = critical,CA:FALSE",
        "keyUsage = keyEncipherment,dataEncipherment,digitalSignature",
        "extendedKeyUsage = serverAuth,clientAuth",
        "",
        "[alt_names]",
    ]
    for kind, names in sans.items():
        lines += [f"{kind}.{i} = {name}" for i, name in enumerate(names, start=1)]
    return "\n".join(lines) + "\n"


def subject(cfg: Config, cn: str) -> str:
    """``cfg.subject`` with the characters ``openssl -subj`` gives a meaning escaped."""

    def escape(value: object) -> str:
        return re.sub(r"([\\/+])", r"\\\1", str(value or ""))

    fields = {key: escape(cfg.tls.get(key)) for key in ("country", "org")}
    return dataclasses.replace(cfg, tls={**cfg.tls, **fields}).subject(escape(cn))


# Prints one line for the first problem found with the set in the current
# directory, and nothing when it is good. Also run on a new set before it is
# moved into place.
#
# signed.sha256 ties the three certificates to the settings they were made
# with. That catches a changed SAN or subject, and a set that was only partly
# replaced, without parsing openssl's text output, which differs per version.
_INSPECT = r"""
same_key() {
  cert_pub=$(openssl x509 -in "$1" -noout -pubkey 2>/dev/null) &&
    key_pub=$(openssl pkey -in "$2" -passin pass: -pubout 2>/dev/null) &&
    [ "$cert_pub" = "$key_pub" ]
}
lasts() { openssl x509 -in "$1" -noout -checkend "$2" >/dev/null 2>&1; }
signature() { { echo "$settings"; cat ca.pem server-cert.pem cert.pem; } | sha256sum; }
problem() { echo "bosun-tls $*"; }
leaf_ok() {
  if ! same_key "$1" "$2"; then
    problem "leaf $1 or $2 is missing or unreadable, or they do not match"
  elif ! lasts "$1" "$cert_margin"; then
    problem "leaf $1 has expired or expires soon"
  elif ! openssl verify -no-CApath -CAfile ca.pem -purpose "$3" "$1" >/dev/null 2>&1; then
    problem "leaf $1 does not verify against ca.pem"
  else
    return 0
  fi
  return 1
}
inspect() {
  if [ ! -e ca.pem ] && [ ! -e ca-key.pem ]; then
    problem "first there is no CA yet"
  elif ! same_key ca.pem ca-key.pem; then
    problem "ca ca.pem or ca-key.pem is missing or unreadable, or they do not match"
  elif ! lasts ca.pem "$ca_margin"; then
    problem "ca ca.pem has expired or expires soon"
  elif leaf_ok server-cert.pem server-key.pem sslserver && leaf_ok cert.pem key.pem sslclient; then
    [ "$(signature)" = "$(cat signed.sha256 2>/dev/null)" ] ||
      problem "leaf the certificates were not made with the current settings"
  fi
}
"""

# Both scripts reach bash on its stdin, so their commands get /dev/null instead:
# anything that read stdin would swallow the rest of the script.
_CHECK = r"""
{
  if cd "$dir" 2>/dev/null; then
    inspect
    [ ! -e restart-pending ] || problem restart
  else
    problem "first there is no CA yet"
  fi
  problem checked
} </dev/null
"""

# Everything is made in a staging directory on the same filesystem, so a failure
# up to the final renames leaves the set in use untouched. If those are cut
# short, signed.sha256 (moved last) does not match and the next run signs again.
_SIGN = r"""
{
  set -eu
  command -v openssl >/dev/null || { echo "openssl is not installed in the distro" >&2; exit 1; }
  mkdir -p "$dir"
  chown root:root "$dir"
  chmod 700 "$dir"
  cd "$dir"
  umask 077
  rm -rf .new
  trap 'rm -rf "$dir/.new"' EXIT
  mkdir .new
  for key in ca-key.pem server-key.pem key.pem; do
    if openssl pkey -in "$key" -passin pass: -noout 2>/dev/null; then
      cp "$key" ".new/$key"
    else
      openssl genrsa -out ".new/$key" "$bits"
    fi
  done
  [ "$new_ca" = 1 ] || cp ca.pem .new/ca.pem

  cd .new
  printf %s "$server_ext" > openssl.cnf
  printf %s "$client_ext" > client_ext.cnf
  if [ "$new_ca" = 1 ]; then
    openssl req -x509 -new -utf8 -key ca-key.pem -sha256 -days "$ca_days" \
      -subj "$ca_subject" -out ca.pem
  fi
  sign() {
    openssl req -new -utf8 -key "$1" -subj "$3" -out request.csr
    openssl x509 -req -in request.csr -CA ca.pem -CAkey ca-key.pem -CAcreateserial \
      -days "$cert_days" -sha256 -extfile "$4" -out "$2"
  }
  sign server-key.pem server-cert.pem "$server_subject" openssl.cnf
  sign key.pem cert.pem "$client_subject" client_ext.cnf
  signature > signed.sha256
  bad=$(inspect)
  [ -z "$bad" ] || { echo "the new certificates are not usable: $bad" >&2; exit 1; }

  cd ..
  touch restart-pending
  for file in ca-key.pem server-key.pem key.pem ca.pem server-cert.pem cert.pem \
    openssl.cnf client_ext.cnf signed.sha256; do
    mv -f ".new/$file" "$file"
  done
} </dev/null
"""


def _tls_dir(cfg: Config) -> str:
    return str(cfg.tls["dir"]).rstrip("/")


def _script(body: str, **variables: object) -> str:
    """``body`` behind shell assignments of ``variables``, all quoted."""
    return "".join(f"{k}={shlex.quote(str(v))}\n" for k, v in variables.items()) + body


def _margin_seconds(days: int) -> int:
    """The renewal margin, kept below the lifetime of a short-lived certificate."""
    return min(MARGIN_DAYS, days // 3) * 86400


def generate(wsl: Wsl, cfg: Config, log: Callable[[str], None]) -> bool:
    """Make sure the distro has a usable CA, server and client certificate.

    A good set is left alone. Otherwise the server and client certificates are
    signed again with the existing CA and keys: a new CA invalidates every
    client configured against the old one, so it is made only when the old one
    cannot be used.

    Returns True when the engine has to restart to load the certificates. That
    stays so on later runs until :func:`mark_loaded` is called, so a run that
    stops before its restart does not leave the engine on the old certificate.
    """
    tls_dir = _tls_dir(cfg)
    ca_days, cert_days = int(cfg.tls["ca_days"]), int(cfg.tls["cert_days"])
    server_ext = openssl_config(cfg)
    server_subject = subject(cfg, cfg.tls["server_cn"])
    client_subject = subject(cfg, cfg.tls["client_cn"])
    made_with = (server_ext, CLIENT_EXTENSIONS, server_subject, client_subject, cert_days)
    common = {
        "dir": tls_dir,
        "settings": hashlib.sha256(repr(made_with).encode()).hexdigest(),
        "ca_margin": _margin_seconds(ca_days),
        "cert_margin": _margin_seconds(cert_days),
    }

    res = wsl.sh(
        _script(_INSPECT + _CHECK, **common),
        user="root",
        timeout=60,
        read_only=True,
        display=f"check the TLS certificates in {tls_dir}",
    )
    report: dict[str, str] = {}
    for line in res.stdout.splitlines():
        if line.startswith(REPORT):
            word, _, reason = line.removeprefix(REPORT).partition(" ")
            report[word] = reason
    # Never guess here: taking a failed check for "no CA" would replace a good one.
    if not res.ok or "checked" not in report:
        raise BosunError(f"could not check the TLS certificates in {tls_dir}:\n{res.combined}")

    if "first" in report:
        log("creating a CA and TLS certificates")
    elif "ca" in report:
        log(f"making a new CA: {report['ca']}. Other clients of this engine need the new files")
    elif "leaf" in report:
        log(f"signing new TLS certificates: {report['leaf']}")
    else:
        log("TLS certificates are up to date")
        return "restart" in report

    res = wsl.sh(
        _script(
            _INSPECT + _SIGN,
            **common,
            new_ca=0 if "leaf" in report else 1,
            bits=int(cfg.tls["key_bits"]),
            ca_days=ca_days,
            cert_days=cert_days,
            ca_subject=subject(cfg, cfg.tls["ca_cn"]),
            server_subject=server_subject,
            client_subject=client_subject,
            server_ext=server_ext,
            client_ext=CLIENT_EXTENSIONS,
        ),
        user="root",
        timeout=600,
        display=f"sign TLS certificates in {tls_dir}",
    )
    if not res.ok:
        raise BosunError(f"TLS setup in {tls_dir} failed:\n{res.stderr.strip()}")
    return True


def mark_loaded(wsl: Wsl, cfg: Config, log: Callable[[str], None]) -> None:
    """Record that the engine restarted with the certificates now in place."""
    marker = f"{_tls_dir(cfg)}/restart-pending"
    if not wsl.sh(f"rm -f {shlex.quote(marker)}", user="root", timeout=15).ok:
        log(f"warning: could not remove {marker}; the next run will restart the engine again")


def windows_cert_dir(
    cfg: Config, spec: EngineSpec, home: pathlib.Path | None = None
) -> pathlib.Path:
    """Where the client certificates land on the Windows side."""
    configured = str(cfg.tls.get("windows_cert_dir") or "").strip()
    if configured:
        return pathlib.Path(configured).expanduser()
    return (home or pathlib.Path.home()) / spec.cert_dir


def _read_client_files(wsl: Wsl, cfg: Config) -> dict[str, bytes]:
    """The client trio as stored in the distro, read in one call."""
    tls_dir = _tls_dir(cfg)
    # Through sh rather than read_file, whose bare argv does not survive a
    # directory with a space in it.
    paths = " ".join(shlex.quote(f"{tls_dir}/{name}") for name in CLIENT_FILES)
    res = wsl.sh(f"cat {paths}", user="root", timeout=30, read_only=True)
    # Only the PEM parts: a login shell's profile may print lines of its own.
    pems = re.findall(r"^-----BEGIN [^-]+-----\n[^-]+-----END [^-]+-----\n", res.stdout, re.M)
    if not res.ok or len(pems) != len(CLIENT_FILES):
        raise BosunError(f"could not read {', '.join(CLIENT_FILES)} in {tls_dir} out of the distro")
    return {name: pem.encode() for name, pem in zip(CLIENT_FILES, pems, strict=True)}


def _back_up(dest: pathlib.Path, names: list[str], log: Callable[[str], None]) -> None:
    """Move ``names`` aside, all under the first number that is still free."""
    n = 1
    while any(os.path.lexists(dest / f"{name}.bosun.bak.{n}") for name in CLIENT_FILES):
        n += 1
    for name in names:
        (dest / name).rename(dest / f"{name}.bosun.bak.{n}")
    log(f"{', '.join(names)} in {dest} belong to another CA; kept as *.bosun.bak.{n}")


def export_to_windows(
    wsl: Wsl,
    cfg: Config,
    spec: EngineSpec,
    log: Callable[[str], None],
    home: pathlib.Path | None = None,
) -> pathlib.Path:
    """Copy the client certificate trio out to Windows and return the directory.

    Read back through ``wsl -u root`` because the client key is mode 0600; the
    content comes over stdout rather than through a shared filesystem path so it
    works regardless of where the distro is stored.

    The directory is the client's conventional one, so it may hold the files of
    another engine. Those are recognised by their different CA and moved aside.
    """
    dest = windows_cert_dir(cfg, spec, home)

    # This is the one place bosun writes to the Windows filesystem rather than
    # through a subprocess, so DryRunRunner cannot intercept it and the check
    # has to be explicit.
    if is_dry_run(wsl.runner):
        log(f"  [dry-run] would export client certificates to {dest}")
        return dest

    wanted = _read_client_files(wsl, cfg)
    staged: dict[str, str] = {}
    try:
        dest.mkdir(parents=True, exist_ok=True)
        # Earlier versions wrote CRLF on Windows; that is still the same file.
        existing = {
            name: (dest / name).read_bytes().replace(b"\r\n", b"\n")
            for name in CLIENT_FILES
            if os.path.lexists(dest / name)
        }
        changed = [name for name in CLIENT_FILES if existing.get(name) != wanted[name]]
        for name in changed:
            # mkstemp creates the file readable by its owner only.
            fd, staged[name] = tempfile.mkstemp(dir=dest, prefix=f".{name}.")
            with os.fdopen(fd, "wb") as fh:
                fh.write(wanted[name])

        replaced = [name for name in changed if name in existing]
        if replaced and existing.get("ca.pem") != wanted["ca.pem"]:
            _back_up(dest, replaced, log)
        for name in changed:
            os.replace(staged[name], dest / name)
        (dest / "key.pem").chmod(0o600)
    except OSError as exc:
        raise BosunError(f"could not export client certificates to {dest}: {exc}") from exc
    finally:
        for tmp in staged.values():
            with contextlib.suppress(OSError):
                os.unlink(tmp)

    if changed:
        log(f"exported client certificates to {dest}")
    else:
        log(f"client certificates in {dest} are up to date")
    return dest
