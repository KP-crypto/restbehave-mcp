"""Fail-closed HTTP target policy configured by the local operator."""
import os
from urllib.parse import urlsplit

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def origin(url):
    """Canonical HTTP origin, including effective port; reject ambiguous URLs."""
    if not isinstance(url, str) or any(c.isspace() or ord(c) < 32 for c in url) or "\\" in url:
        raise ValueError("Invalid target URL")
    parsed = urlsplit(url)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.fragment or "%" in parsed.netloc):
        raise ValueError("Invalid target URL")
    host = parsed.hostname.encode("idna").decode("ascii").lower()
    port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
    if not 1 <= port <= 65535:
        raise ValueError("Invalid target port")
    return parsed.scheme, host, port


def authorize_target(method, url):
    """Require explicit operator-configured origins and separate mutation opt-in."""
    target = origin(url)
    entries = os.environ.get("RESTBEHAVE_ALLOWED_ORIGINS", "").split(",")
    allowed = set()
    for entry in entries:
        entry = entry.strip()
        if not entry:
            continue
        parsed = urlsplit(entry)
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            raise ValueError("Allowed origins must not contain paths or queries")
        allowed.add(origin(entry))
    if target not in allowed:
        raise PermissionError("Target origin is not authorized")
    if method.upper() not in SAFE_METHODS and os.environ.get("RESTBEHAVE_ALLOW_MUTATIONS", "").strip().lower() not in {"1", "true", "yes"}:
        raise PermissionError("HTTP mutations are disabled by operator policy")
