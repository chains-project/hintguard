"""Whether a `nah nap all` is active: hintguard's own rules pause for as long as it lasts.

`hintguard nap` starts one by running `nah nap all`, so nah's operator-terminal check and its signed
state guard the pause; an agent cannot forge one. `nah status --json` (nah 2.0.1) says which nap nah's
hooks honour, managed installs included. When nah cannot say (older, missing or failing), the nap
is read from ~/.nah/nap.json, signed with HMAC-SHA256 under ~/.nah/nap.key: version 2 (nah 1.x) and 3
(nah 2.x) share the MAC framing. Anything that does not verify reads as no nap. nah keeps that format
private and may change it, so it is only the fallback.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import stat
import struct
import time
from pathlib import Path
from typing import Any

from . import _nah

STATE_DIR = Path.home() / ".nah"
VERSIONS = (2, 3)
DURATION = 600
MAC_DOMAIN = b"nah nap state v2\0"


def paused() -> bool:
    """True while nah honours a nap of scope `all`."""
    scope = _nah.nap_scope()
    return paused_by_file() if scope is None else scope == "all"


def paused_by_file(now: float | None = None) -> bool:
    """True while ~/.nah/nap.json holds an active nap of mode `all`, written and signed by nah."""
    nap = _verified()
    if nap is None or nap["mode"] != "all":
        return False
    t = int(time.time() if now is None else now)
    return bool(nap["started_at"] <= t < nap["expires_at"])


def _verified() -> dict[str, Any] | None:
    try:
        state, key_path = STATE_DIR / "nap.json", STATE_DIR / "nap.key"
        if state.is_symlink() or key_path.is_symlink():
            return None
        key_stat = key_path.stat()
        if not stat.S_ISREG(key_stat.st_mode) or key_stat.st_mode & 0o077:
            return None
        key = key_path.read_bytes()
        nap = json.loads(state.read_bytes())
    except (OSError, ValueError):
        return None
    if len(key) != 32 or not isinstance(nap, dict) or set(nap) != {"v", "mode", "started_at", "expires_at", "mac"}:
        return None
    try:
        message = _framing(nap)
        mac = bytes(nap["mac"])
    except (AttributeError, TypeError, ValueError, struct.error, OverflowError):
        return None
    if not hmac.compare_digest(hmac.new(key, message, hashlib.sha256).digest(), mac):
        return None
    if nap["expires_at"] - nap["started_at"] != DURATION:
        return None
    return nap


def _framing(nap: dict[str, Any]) -> bytes:
    """The bytes nah's update_mac feeds HMAC-SHA256: fixed-width big-endian fields, not the JSON text."""
    v, mode, started, expires = nap["v"], nap["mode"], nap["started_at"], nap["expires_at"]
    if v not in VERSIONS or not all(type(x) is int for x in (v, started, expires)):
        raise ValueError("unsupported nap")
    out = MAC_DOMAIN + struct.pack(">I", v)
    if mode == "self-protection":
        out += b"\0"
    elif mode == "all":
        out += b"\1"
    elif isinstance(mode, dict) and set(mode) == {"guards"} and isinstance(mode["guards"], list):
        names = [n.encode() for n in mode["guards"]]
        out += b"\2" + struct.pack(">Q", len(names)) + b"".join(struct.pack(">Q", len(n)) + n for n in names)
    else:
        raise ValueError("unknown nap mode")
    return out + struct.pack(">QQ", started, expires)
