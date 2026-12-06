"""Safe link handling: follow short links / redirects, and never touch private networks.

Because the server can be reachable from the internet, a shared link must not be able to make it
fetch things inside your network (router, NAS, cloud metadata at 169.254.169.254, ...). Every URL
and every redirect hop is checked to resolve only to public internet addresses.
"""

from __future__ import annotations

import ipaddress
import re
import socket
import urllib.error
import urllib.request
from html import unescape
from urllib.parse import urljoin, urlparse

from config import CFG

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0 Safari/537.36")


class UnsafeURL(ValueError):
    """The link is not an http(s) link to a public internet address."""


def check_public(url: str) -> None:
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise UnsafeURL(f"Not a web link (http/https): {url[:120]}")
    if CFG.get("allow_private_networks"):
        return
    host = p.hostname
    try:
        infos = socket.getaddrinfo(host, p.port or (443 if p.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        raise UnsafeURL(f"Couldn't resolve {host}: {e}") from None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not ip.is_global:
            raise UnsafeURL(f"{host} points to a private/local address ({ip}); "
                            "blocked so links can't reach your home or cloud network.")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # handle redirects ourselves (to check each hop)
        return None


_opener = urllib.request.build_opener(_NoRedirect)
_META_REFRESH = re.compile(r"""<meta[^>]+http-equiv=["']?refresh["']?[^>]+content=["']?\s*\d+\s*;\s*url=([^"'>\s]+)""", re.I)


def resolve(url: str, max_hops: int = 10) -> tuple[str, list[str]]:
    """Follow redirects (HTTP 3xx and HTML meta-refresh, as used by short-link services).
    Returns (final_url, chain). Every hop is checked with check_public()."""
    chain = [url]
    current = url
    for _ in range(max_hops):
        check_public(current)
        req = urllib.request.Request(current, headers={"User-Agent": UA, "Accept": "*/*"}, method="GET")
        try:
            with _opener.open(req, timeout=15) as r:
                ctype = r.headers.get("Content-Type", "")
                if "html" in ctype:  # some shorteners redirect with <meta http-equiv="refresh">
                    head = r.read(20000).decode("utf-8", "replace")
                    m = _META_REFRESH.search(head)
                    if m:
                        nxt = urljoin(current, unescape(m.group(1)))
                        if nxt != current:
                            chain.append(nxt)
                            current = nxt
                            continue
                return current, chain
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
                nxt = urljoin(current, e.headers["Location"])
                chain.append(nxt)
                current = nxt
                continue
            return current, chain  # 4xx/5xx: let the downloader report the real problem
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            return current, chain  # unreachable from here: let the downloader try (it has retries)
    raise UnsafeURL(f"Too many redirects (>{max_hops}) starting from {url[:120]}")
