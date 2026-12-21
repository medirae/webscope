"""URL helpers: validation, normalization, host/extension extraction.

Pure functions, stdlib only. Everything that ends up in the db goes through
`normalize_url` so that equal urls compare equal as plain strings.
"""

from __future__ import annotations

import ipaddress
import re
from pathlib import PurePosixPath
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

from .errors import InvalidURL

_DEFAULT_PORTS = {"http": 80, "https": 443}
# underscores allowed on purpose (seen on real doc hosts); no leading/trailing hyphen
_LABEL = re.compile(r"^[a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9_])?$")
_EXT = re.compile(r"^[a-z0-9]{1,8}$")


def is_valid_host(host: str) -> bool:
    if not host or len(host) > 253:
        return False
    if host == "localhost":
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    labels = host.split(".")
    return len(labels) >= 2 and all(_LABEL.match(label) for label in labels)


def clean_host(value: str) -> str:
    """Lowercase, IDNA-encode and validate a bare hostname."""
    host = str(value).strip().lower().rstrip(".")
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise InvalidURL(f"invalid host: {value!r}") from exc
    if not is_valid_host(host):
        raise InvalidURL(f"invalid host: {value!r}")
    return host


def normalize_url(url: str, base: str | None = None, *, sort_query: bool = True) -> str:
    """Return a canonical absolute http(s) url.

    - resolves against `base` when given
    - lowercases scheme/host (IDNA), drops default port and userinfo
    - drops the fragment (SPA hash-routes are therefore NOT distinguished)
    - empty path becomes "/"; trailing slashes are kept (they can be semantic)
    - query params are sorted as raw strings (no re-encoding)

    Raises InvalidURL for non-http(s) schemes (mailto:, javascript:, data:, ...).
    """
    raw = str(url).strip()
    if not raw:
        raise InvalidURL("empty url")
    try:
        if base:
            raw = urljoin(base, raw)
        parts = urlsplit(raw)
        port = parts.port
    except ValueError as exc:
        raise InvalidURL(f"malformed url: {url!r}") from exc
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS:
        raise InvalidURL(f"unsupported scheme: {url!r}")
    if not parts.hostname:
        raise InvalidURL(f"url has no host: {url!r}")
    host = clean_host(parts.hostname)
    if ":" in host:  # ipv6 literal
        host = f"[{host}]"
    netloc = host if port in (None, _DEFAULT_PORTS[scheme]) else f"{host}:{port}"
    query = parts.query
    if query and sort_query:
        query = "&".join(sorted(p for p in query.split("&") if p))
    path = parts.path or "/"
    if "/." in path:  # resolve dot-segments (a/../b -> b) without touching other characters
        path = urlsplit(urljoin(f"{scheme}://{netloc}/", path.lstrip("/"))).path
    return urlunsplit((scheme, netloc, path, query, ""))


def clean_root_url(value: str) -> str:
    """Turn user input ('docs.example.com', 'https://x.org/docs') into a root url.

    Keeps scheme + host + path prefix (doc sites often live under /docs/),
    drops query/fragment, defaults to https, always ends with '/'.
    """
    v = str(value).strip()
    if not v:
        raise InvalidURL("empty root url")
    if "://" not in v:
        v = "https://" + v
    try:
        parts = urlsplit(v)
    except ValueError as exc:
        raise InvalidURL(f"malformed url: {value!r}") from exc
    normalized = normalize_url(urlunsplit((parts.scheme, parts.netloc, parts.path, "", "")))
    return normalized if normalized.endswith("/") else normalized + "/"


def url_host(url: str) -> str:
    """Hostname of an (already normalized) url."""
    host = urlsplit(url).hostname
    if not host:
        raise InvalidURL(f"url has no host: {url!r}")
    return host


def url_extension(url: str) -> str | None:
    """Lowercase file extension of the last path segment, or None."""
    name = PurePosixPath(unquote(urlsplit(url).path)).name
    suffix = PurePosixPath(name).suffix.lstrip(".").lower()
    return suffix if _EXT.match(suffix) else None
