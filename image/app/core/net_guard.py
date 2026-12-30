"""Guard against SSRF when the app fetches user-supplied URLs server-side
(RSS feeds, meme/POTD "fetch from URL"): only allow http/https and reject
hostnames that resolve to private, loopback, or link-local addresses."""

import ipaddress
import re
import socket
from urllib.parse import urlparse

import httpx


class UnsafeUrlError(ValueError):
    pass


# RFC 6598 Carrier-Grade NAT space — ipaddress.is_private returns False for
# this range, so it needs an explicit check alongside the other blocklists.
_CGNAT = ipaddress.ip_network("100.64.0.0/10")


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
        or (ip.version == 6 and ip.is_site_local)
        or (ip.version == 4 and ip in _CGNAT)
    )


_GIT_SCHEMES = {"http", "https", "ssh", "git", "file"}
_SCP_LIKE = re.compile(r"^(?:[\w.-]+@)?[A-Za-z0-9][\w.-]*:(?!:)[^\s]+$")


def assert_git_url(url: str) -> None:
    """Validate a git remote before it reaches a git command line.

    A value starting with "-" is an option to git, not a URL: with
    `--upload-pack=<cmd>` git runs the command. `ext::` and other remote
    helpers do the same by design. Private addresses are fine here, a git
    server on the LAN is the normal case.
    """
    if not url or url.startswith("-") or re.search(r"[\x00-\x20\x7f]", url):
        raise UnsafeUrlError("Repository URL is empty, starts with '-' or contains spaces")
    if url.startswith("/"):
        return
    scheme, sep, rest = url.partition("://")
    if sep:
        if scheme.lower() not in _GIT_SCHEMES:
            raise UnsafeUrlError(f"Repository URL scheme '{scheme}' not allowed")
        if rest.startswith("-"):
            raise UnsafeUrlError("Repository URL has an invalid host")
        return
    if not _SCP_LIKE.match(url):
        raise UnsafeUrlError("Repository URL must be https://, ssh:// or user@host:path")


LINK_SCHEMES = {"http", "https", "ftp", "ftps", "mailto", "ssh", "git"}


def is_safe_link(url: str) -> bool:
    """Whether a URL may be put into an href: a known scheme or a relative path.

    Links, favourites and feed items come from repo files, imports and foreign
    feeds; `javascript:` in one of them runs on click. Browsers drop control
    characters and leading blanks, so `java\\nscript:` counts as well.
    """
    cleaned = re.sub(r"[\x00-\x20]", "", str(url or ""))
    head = re.split(r"[/?#]", cleaned, maxsplit=1)[0]
    return ":" not in head or head.split(":", 1)[0].lower() in LINK_SCHEMES


def assert_http_or_https(url: str) -> None:
    """Validate scheme and presence of a host — nothing else.

    For URLs pointing at infrastructure the operator configured themselves
    (the git remote in Settings), where a private/LAN address is the normal
    case and blocking it would break the app's primary deployment. Still
    rejects file://, gopher:// and friends, which is the part that matters
    when the URL is handed to urllib.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise UnsafeUrlError(f"URL scheme '{parsed.scheme}' not allowed")
    if not parsed.hostname:
        raise UnsafeUrlError("URL has no host")


def assert_http_scheme(url: str) -> None:
    """Validate a URL that is only being *stored*, not fetched.

    Checks the scheme and (if the host is a literal IP) the address, but
    deliberately does NOT resolve DNS: storing a feed URL performs no
    request, so a temporarily unresolvable host must not block saving it.
    The actual SSRF protection lives on the fetch path
    (assert_public_http_url / fetch_public_url), which is where a request
    is genuinely made.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise UnsafeUrlError(f"URL scheme '{parsed.scheme}' not allowed")
    host = parsed.hostname
    if not host:
        raise UnsafeUrlError("URL has no host")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return  # hostname, not a literal IP — resolved at fetch time instead
    if _is_blocked_ip(ip):
        raise UnsafeUrlError(f"URL points at a non-public address: {ip}")


MAX_FETCH_BYTES = 25 * 1024 * 1024  # 25 MB


class ResponseTooLarge(ValueError):
    pass


async def fetch_public_url(
    client: httpx.AsyncClient, url: str, max_redirects: int = 5, max_bytes: int = MAX_FETCH_BYTES, **kwargs
) -> httpx.Response:
    """GET `url` re-validating against SSRF on every redirect hop, since
    validating only the initial URL wouldn't stop a malicious server from
    302-redirecting to an internal address after the check passed.

    The body is read in chunks and given up past `max_bytes`, counted after
    decompression: 600 KB of gzip used to unpack to over 1 GB in memory before
    the caller could look at the size."""
    for _ in range(max_redirects + 1):
        assert_public_http_url(url)
        async with client.stream("GET", url, follow_redirects=False, **kwargs) as resp:
            if resp.is_redirect and resp.next_request:
                url = str(resp.next_request.url)
                continue
            body = bytearray()
            async for chunk in resp.aiter_bytes(65536):
                body += chunk
                if len(body) > max_bytes:
                    raise ResponseTooLarge(f"Response larger than {max_bytes // (1024 * 1024)} MB")
        # The body is decoded already, these headers describe the original.
        headers = [(k, v) for k, v in resp.headers.items() if k.lower() not in ("content-encoding", "content-length")]
        return httpx.Response(resp.status_code, headers=headers, content=bytes(body), request=resp.request)
    raise UnsafeUrlError("Too many redirects")


# NOTE — accepted residual risk (not fixed here): assert_public_http_url()
# resolves the hostname once to validate it, then hands the *hostname* back
# to httpx/urllib, which re-resolve independently when actually connecting.
# A DNS-rebinding attacker (attacker-controlled DNS, TTL=0) could return a
# public IP for the validation lookup and a private one moments later for
# the real connection. Closing this fully requires pinning the validated IP
# for the actual socket connect (a custom transport/resolver), which adds
# real complexity and its own failure modes (SNI/Host-header handling) for
# a threat model where the attacker already needs the user to add the URL
# themselves (RSS feed / meme / POTD / repo URL) on a single-user internal
# tool. Documented instead of "fixed" per this project's simplicity-first
# convention — revisit if this app is ever exposed beyond a trusted network.
def assert_public_http_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise UnsafeUrlError(f"URL scheme '{parsed.scheme}' not allowed")
    host = parsed.hostname
    if not host:
        raise UnsafeUrlError("URL has no host")
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as e:
        raise UnsafeUrlError(f"Could not resolve host: {host}") from e
    for _family, _, _, _, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0])
        if _is_blocked_ip(ip):
            raise UnsafeUrlError(f"URL resolves to a non-public address: {ip}")
