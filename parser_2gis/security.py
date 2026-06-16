from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlparse


ALLOWED_2GIS_HOSTS = frozenset({
    '2gis.ru', '2gis.com', '2gis.kz', '2gis.uz',
    '2gis.kg', '2gis.tj', '2gis.ua', '2gis.by',
})

_SUPPORTED_2GIS_PATTERNS = (
    re.compile(r'^/[^/]+/search/.+', re.I),
    re.compile(r'^(/[^/]+)?/firm/.+', re.I),
    re.compile(r'^/[^/]+/inside/.+', re.I),
)


def is_allowed_2gis_host(host: str, allow_subdomains: bool = False) -> bool:
    """Check if host belongs to supported 2GIS domains."""
    normalized = (host or '').rstrip('.').lower()
    if allow_subdomains:
        return any(normalized == h or normalized.endswith('.' + h) for h in ALLOWED_2GIS_HOSTS)
    return normalized in ALLOWED_2GIS_HOSTS


def is_supported_2gis_url(url: str, allow_subdomains: bool = False) -> bool:
    """Return True only for supported 2GIS parser routes."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False

    if parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port:
        return False

    if not is_allowed_2gis_host(parsed.hostname or '', allow_subdomains=allow_subdomains):
        return False

    return any(pattern.match(parsed.path) for pattern in _SUPPORTED_2GIS_PATTERNS)


def is_supported_2gis_search_url(url: str) -> bool:
    """Return True only for supported 2GIS search URLs."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False

    if parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port:
        return False

    return is_allowed_2gis_host(parsed.hostname or '') and bool(
        re.match(r'^/[^/]+/search/.+', parsed.path, re.I)
    )


def is_blocked_network_host(host: str) -> bool:
    """Block localhost, link-local and private IP literals."""
    normalized = (host or '').rstrip('.').lower()
    if normalized in {'localhost', 'localhost.localdomain'}:
        return True

    try:
        address = ipaddress.ip_address(normalized)
    except ValueError:
        return False

    return any((
        address.is_private,
        address.is_loopback,
        address.is_link_local,
        address.is_multicast,
        address.is_reserved,
        address.is_unspecified,
    ))


def is_safe_browser_url(url: str) -> bool:
    """Block SSRF vectors (localhost, private/link-local IPs) inside Chrome runtime.

    External CDN hosts are intentionally allowed — 2GIS loads fonts, scripts and
    static assets from third-party CDNs that must not be blocked.
    """
    try:
        parsed = urlparse(url)
    except ValueError:
        return False

    if parsed.scheme in {'about', 'data', 'blob'}:
        return True

    if parsed.scheme not in {'http', 'https'}:
        return False

    host = parsed.hostname or ''
    if not host:
        return False

    return not is_blocked_network_host(host)
