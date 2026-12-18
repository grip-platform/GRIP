"""Check an HTTPS page for declared work markers without resolving hosts during validation."""

import ipaddress
import socket
import urllib.error
import urllib.parse
import urllib.request

MAX_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 3
MIN_MARKER_LEN = 7


class ProbeRefused(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _url_refusal(url) -> str | None:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() != "https":
        return "not https"
    if not parts.hostname or "@" in parts.netloc:
        raise ValueError("Expected a host without userinfo")
    host = parts.hostname.lower().rstrip(".")
    if host == "localhost" or host.endswith((".localhost", ".local")):
        return "private address"

    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # Some platforms also accept integer, abbreviated and hex IPv4 literals.
        try:
            address = ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return None
    if isinstance(address, ipaddress.IPv6Address):
        address = address.ipv4_mapped or address
    if address.is_private or address.is_loopback or address.is_link_local:
        return "private address"
    return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open_once(url, timeout) -> tuple[int, str | None, bytes]:
    opener = urllib.request.build_opener(_NoRedirect())
    request = urllib.request.Request(url, method="GET")
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, response.headers.get("Location"), response.read(MAX_BYTES)
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, exc.headers.get("Location"), b""


def _default_fetch(url, timeout, open_once=_open_once) -> tuple[int, bytes]:
    for _ in range(MAX_REDIRECTS + 1):
        status, location, body = open_once(url, timeout)
        if status not in (301, 302, 303, 307, 308) or not location:
            return status, body
        url = urllib.parse.urljoin(url, location)
        reason = _url_refusal(url)
        if reason:
            raise ProbeRefused(reason)
    raise ProbeRefused("too many redirects")


def probe(url, markers, fetch=None, timeout=10) -> tuple[bool, str]:
    """Require a successful response containing at least one exact UTF-8 marker."""
    try:
        reason = _url_refusal(url)
        if reason:
            return False, reason
        markers = tuple(markers)
        if not markers:
            return False, "marker not found"
        if any(not isinstance(m, str) or len(m.strip()) < MIN_MARKER_LEN for m in markers):
            return False, "marker too short"

        status, body = (fetch or _default_fetch)(url, timeout)
        if status != 200:
            return False, f"http {status}"
        body = bytes(body)[:MAX_BYTES]
        if any(marker.encode("utf-8") in body for marker in markers):
            return True, "marker found"
        return False, "marker not found"
    except ProbeRefused as exc:
        return False, exc.reason
    except (TimeoutError, socket.timeout):
        return False, "timeout"
    except Exception as exc:
        if isinstance(exc, urllib.error.URLError) and isinstance(
            exc.reason, (TimeoutError, socket.timeout)
        ):
            return False, "timeout"
        return False, "error: " + type(exc).__name__
