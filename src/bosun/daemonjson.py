"""Pure computation of the engine's ``daemon.json`` contents.

Two reasons this is its own module rather than inline in the provisioning flow:

1. It must be *idempotent*. ``bosun up`` is expected to be re-runnable, and
   rewriting daemon.json on every run means restarting the engine on every run,
   which kills running containers. So the flow asks "does the live file already
   say what we want?" and only writes when the answer is no.

2. It must *merge*, not replace. A machine may carry hand-added keys —
   ``registry-mirrors``, ``insecure-registries``, ``data-root``, proxy settings —
   and a tool that clobbers them to set two of its own is a tool you stop
   trusting. bosun owns only the keys it manages and passes the rest through.
   A file it cannot read in full is therefore an error, never an empty one.
"""

from __future__ import annotations

import codecs
import json
from typing import Any

from .config import Config
from .engines import EngineSpec
from .exec import BosunError

# The keys bosun manages. Anything else found in a live daemon.json is preserved
# verbatim; these are the only ones it will overwrite or remove.
MANAGED_KEYS = ("hosts", "tlsverify", "tlscacert", "tlscert", "tlskey")

# The byte order marks Docker accepts; without one the file has to be UTF-8.
BYTE_ORDER_MARKS = (
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
)


def desired(cfg: Config, spec: EngineSpec) -> dict[str, Any]:
    """The managed keys as they should appear for this configuration."""
    unix = f"unix://{spec.socket}"
    if cfg.expose == "unix":
        return {"hosts": [unix]}

    if cfg.expose == "tls":
        tls_dir = cfg.tls["dir"].rstrip("/")
        # Bound to the configured host like the plain-TCP path, rather than the
        # 0.0.0.0 the pre-bosun script used. TLS authenticates the caller but
        # does not limit who can reach the port; on a laptop that roams between
        # networks, a daemon listening on every interface is an exposure that
        # mutual TLS only partly offsets. Widen deliberately via [engine].host.
        return {
            "hosts": [unix, f"tcp://{cfg.engine['host']}:{cfg.port}"],
            "tlsverify": True,
            "tlscacert": f"{tls_dir}/ca.pem",
            "tlscert": f"{tls_dir}/server-cert.pem",
            "tlskey": f"{tls_dir}/server-key.pem",
        }

    return {"hosts": [unix, f"tcp://{cfg.engine['host']}:{cfg.port}"]}


def parse(raw: str | bytes, path: str = "daemon.json") -> dict[str, Any]:
    """Parse a live daemon.json. Raises BosunError when it cannot be read in full.

    Accepts what Docker accepts: a UTF-8 or UTF-16 byte order mark, duplicate
    keys, and an empty file or ``null`` as "no settings". Anything else is
    refused, because the caller writes the result back and would drop every
    setting that was not understood.
    """
    data = raw.encode("utf-8") if isinstance(raw, str) else raw
    encoding = "utf-8"
    for mark, marked in BYTE_ORDER_MARKS:
        if data.startswith(mark):
            data, encoding = data[len(mark) :], marked
            break

    try:
        text = data.decode(encoding)
    except UnicodeDecodeError as exc:
        before = data[: exc.start].decode(encoding)
        where = json.JSONDecodeError(f"not valid {encoding.upper()} text", before, len(before))
        raise _invalid(path, str(where)) from exc

    # Trimmed first because Docker does, and of more than JSON's own whitespace.
    body = text.strip()
    if not body:
        return {}
    try:
        loaded = json.loads(
            body, parse_constant=_reject_constant, object_pairs_hook=_join_duplicates
        )
    except json.JSONDecodeError as exc:
        # Located in the file as it is, not in the trimmed text.
        start = len(text) - len(text.lstrip())
        raise _invalid(path, str(json.JSONDecodeError(exc.msg, text, start + exc.pos))) from exc
    except ValueError as exc:
        raise _invalid(path, str(exc)) from exc
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise _invalid(path, "the top level is not a JSON object ({...})")
    return loaded


def _join_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Resolve duplicate keys as Docker does: objects are merged, else the last counts."""
    out: dict[str, Any] = {}
    for key, value in pairs:
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            value = {**out[key], **value}
        out[key] = value
    return out


def _reject_constant(name: str) -> None:
    """Refuse NaN and Infinity, which Python reads but JSON does not have."""
    raise ValueError(f"{name} is not a JSON value")


def _invalid(path: str, reason: str) -> BosunError:
    return BosunError(
        f"{path} cannot be parsed: {reason}. bosun left the file as it is; correct it, "
        "or move it away if its settings are not needed, then run 'bosun up' again"
    )


def merge(current: dict[str, Any], want: dict[str, Any]) -> dict[str, Any]:
    """Apply the managed keys onto ``current``, preserving everything else.

    Managed keys absent from ``want`` are dropped — switching from TLS back to
    plain TCP has to remove the ``tls*`` keys, or the daemon keeps demanding
    certificates the client no longer sends.
    """
    out = {k: v for k, v in current.items() if k not in MANAGED_KEYS}
    out.update(want)
    return out


def needs_update(current_raw: str | bytes, cfg: Config, spec: EngineSpec) -> bool:
    """True when the live file does not already express the desired state."""
    current = parse(current_raw, spec.daemon_json)
    return merge(current, desired(cfg, spec)) != current


def render(current_raw: str | bytes, cfg: Config, spec: EngineSpec) -> str:
    """The full JSON document to write."""
    merged = merge(parse(current_raw, spec.daemon_json), desired(cfg, spec))
    return json.dumps(merged, indent=2, sort_keys=True) + "\n"


def systemd_override(spec: EngineSpec) -> str:
    """The drop-in that stops the packaged unit from fighting daemon.json.

    The shipped unit starts the daemon with ``-H fd://``. A ``hosts`` array in
    daemon.json is then a duplicate listener specification and the daemon exits
    with "unable to configure the Docker daemon with file ... hosts". Blanking
    ExecStart and restating it without the flag is the documented fix.
    """
    return f"[Service]\nExecStart=\nExecStart={spec.exec_start}\n"
