"""Optional, independently revocable web administrators on a live Linux service."""
from __future__ import annotations

import hashlib
import hmac
import os
from pathlib import Path
import re
import stat

DEFAULT_REGISTRY = Path("/etc/nms-team2/admin-tokens.sha256")
MAX_BYTES = 8192


def team_admin(token: str) -> bool:
    """Check a random bearer token, never a username, password or submitted digest.

    The service only reads this file. An operator replaces it atomically. Check
    each protected request against the current file so removals take effect
    without restarting either collector. Any configuration error fails closed.
    """
    if os.name != "posix" or not re.fullmatch(r"nms2_[A-Za-z0-9_-]{43}", token):
        return False
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(DEFAULT_REGISTRY, flags), "rb") as source:
            info = os.fstat(source.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o027
                    or info.st_uid not in (0, os.geteuid())):
                return False
            raw = source.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                return False
            lines = raw.decode("ascii").splitlines()
    except (OSError, UnicodeError):
        return False
    labels = set()
    fingerprints = set()
    for line in lines:
        match = re.fullmatch(r"([a-z][a-z0-9_-]{0,31}) ([a-f0-9]{64})", line)
        if not match or match[1] in labels or match[2] in fingerprints:
            return False
        labels.add(match[1])
        fingerprints.add(match[2])
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    return any(hmac.compare_digest(digest, registered) for registered in fingerprints)
