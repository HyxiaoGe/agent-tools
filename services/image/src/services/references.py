"""Load caller-supplied reference images (``reference_images``) for the upstream models.

The service fetches arbitrary caller URLs, so every hop is checked to point at a
public address (no loopback / private / link-local targets), size and type are
capped, and images this service generated itself are read from local storage.

Behind a fake-IP DNS proxy (Clash on the dev server) the local resolver answers
every external host with an address in 198.18.0.0/15 and the proxy resolves the
real one. Such hosts are re-resolved over DNS-over-HTTPS and judged by the real
addresses; if that lookup fails the URL is refused, never let through.
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import os
import socket
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from src.config import Settings

# Per image. Images go upstream base64-encoded inline (~4/3 size): 3 x 4 MB stays
# under Gemini's 20 MB inline request limit and Ark's 10 MB per-image limit.
MAX_REFERENCE_BYTES = 4 * 1024 * 1024
DOWNLOAD_TIMEOUT = 20.0
MAX_REDIRECTS = 3
FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")
_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
_IPV4_COMPAT = ipaddress.ip_network("::/96")
_SITE_LOCAL_V6 = ipaddress.ip_network("fec0::/10")
_ALLOWED_PORTS = (None, 80, 443)
DOH_URL = "https://cloudflare-dns.com/dns-query"
DOH_TIMEOUT = 5.0
_DOH_RECORD_TYPES = {"A": 1, "AAAA": 28}
USER_AGENT = "Mozilla/5.0 (compatible; image-service/1.0)"


@dataclass(frozen=True)
class ReferenceImage:
    mime: str
    data: bytes

    @property
    def data_uri(self) -> str:
        return f"data:{self.mime};base64,{base64.b64encode(self.data).decode()}"


class ReferenceImageError(Exception):
    """A reference image could not be used; ``message`` is safe to return to the caller."""

    def __init__(self, index: int, reason: str):
        self.index = index
        self.message = f"reference_images[{index}] {reason}"
        super().__init__(self.message)


async def _resolve_host(host: str) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


async def _resolve_doh(host: str, client: httpx.AsyncClient) -> list[str]:
    """Real A/AAAA addresses of ``host`` via DNS-over-HTTPS. Raises ValueError on any failure."""

    async def query(rtype: str) -> list[str]:
        try:
            resp = await client.get(
                DOH_URL,
                params={"name": host, "type": rtype},
                headers={"Accept": "application/dns-json"},
                timeout=DOH_TIMEOUT,
            )
            resp.raise_for_status()
            body = resp.json()
        except (httpx.HTTPError, ValueError):
            raise ValueError("host could not be verified (DNS-over-HTTPS lookup failed)") from None
        if not isinstance(body, dict) or not isinstance(body.get("Answer", []), list):
            raise ValueError("host could not be verified (DNS-over-HTTPS lookup failed)")
        if body.get("Status") != 0:
            raise ValueError("host could not be resolved")
        code = _DOH_RECORD_TYPES[rtype]
        addresses = [a.get("data") for a in body.get("Answer") or [] if isinstance(a, dict) and a.get("type") == code]
        try:
            # Normalise and reject anything that is not an IP literal.
            return [str(ipaddress.ip_address(a)) for a in addresses]
        except (TypeError, ValueError):
            raise ValueError("host could not be verified (DNS-over-HTTPS lookup failed)") from None

    a, aaaa = await asyncio.gather(query("A"), query("AAAA"))
    return a + aaaa


def _is_fake_ip(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    return isinstance(ip, ipaddress.IPv4Address) and ip in FAKE_IP_NETWORK


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if not ip.is_global or ip.is_multicast:
        return False
    if isinstance(ip, ipaddress.IPv4Address):
        return ip not in FAKE_IP_NETWORK
    return ip not in _NAT64_WELL_KNOWN and ip not in _IPV4_COMPAT and ip not in _SITE_LOCAL_V6


async def _check_public(url: str, client: httpx.AsyncClient) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("must be an http(s) URL")
    if parts.username is not None or parts.password is not None:
        raise ValueError("must not contain user credentials")
    try:
        port = parts.port
    except ValueError:
        raise ValueError("has an invalid port") from None
    if port not in _ALLOWED_PORTS:
        raise ValueError("must use standard HTTP/HTTPS port")
    host = parts.hostname
    if host == "localhost" or host.endswith(".localhost"):
        raise ValueError("points to a private or local address")
    try:
        addresses = [str(ipaddress.ip_address(host))]
    except ValueError:
        try:
            addresses = await _resolve_host(host)
        except OSError:
            raise ValueError("host could not be resolved") from None
        # Only fake-IP answers trigger the extra lookup; real answers are judged as-is.
        if addresses and any(_is_fake_ip(a) for a in addresses):
            addresses = await _resolve_doh(host, client)
    if not addresses or not all(_is_public(a) for a in addresses):
        raise ValueError("points to a private or local address")


async def _download(url: str, client: httpx.AsyncClient) -> bytes:
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        # Checked on every hop: a public URL may redirect to an internal one.
        await _check_public(current, client)
        async with client.stream(
            "GET", current, timeout=DOWNLOAD_TIMEOUT, follow_redirects=False, headers={"User-Agent": USER_AGENT}
        ) as resp:
            if resp.is_redirect and resp.headers.get("location"):
                current = urljoin(current, resp.headers["location"])
                continue
            if resp.status_code != 200:
                raise ValueError(f"could not be downloaded: HTTP {resp.status_code}")
            data = bytearray()
            async for chunk in resp.aiter_bytes():
                data += chunk
                if len(data) > MAX_REFERENCE_BYTES:
                    raise ValueError(f"is larger than {MAX_REFERENCE_BYTES // (1024 * 1024)} MB")
            return bytes(data)
    raise ValueError("was redirected too many times")


def _local_file(url: str, settings: Settings) -> Path | None:
    """Path of an image this service generated, if ``url`` points at its static files."""
    prefix = f"{settings.service_base_url.rstrip('/')}{settings.static_url_prefix}/"
    if not url.startswith(prefix):
        return None
    name = url[len(prefix) :]
    if not name or "/" in name or "\\" in name or name.startswith("."):
        raise ValueError("is not a valid image path")
    # The resolved file must stay inside the storage dir (this also rules out symlinks pointing elsewhere).
    root = os.path.realpath(settings.storage_dir)
    path = os.path.realpath(os.path.join(root, name))
    if not path.startswith(root + os.sep):
        raise ValueError("is not a valid image path")
    if not os.path.isfile(path):
        raise ValueError("was not found")
    return Path(path)


def _sniff_mime(data: bytes) -> str | None:
    """Detect the type from the bytes; Content-Type headers are often wrong or generic."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def image_size(data: bytes) -> tuple[int, int] | None:
    """(width, height) from a PNG / JPEG / WebP header, or None if unreadable."""
    try:
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            chunk = data[12:16]
            if chunk == b"VP8X":
                return 1 + int.from_bytes(data[24:27], "little"), 1 + int.from_bytes(data[27:30], "little")
            if chunk == b"VP8 ":
                return int.from_bytes(data[26:28], "little") & 0x3FFF, int.from_bytes(data[28:30], "little") & 0x3FFF
            if chunk == b"VP8L":
                bits = int.from_bytes(data[21:25], "little")
                return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
            return None
        if data.startswith(b"\xff\xd8"):
            i = 2
            while i + 9 <= len(data):
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:  # standalone markers
                    i += 2
                    continue
                length = int.from_bytes(data[i + 2 : i + 4], "big")
                if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):  # SOFn frame header
                    return int.from_bytes(data[i + 7 : i + 9], "big"), int.from_bytes(data[i + 5 : i + 7], "big")
                i += 2 + length
    except IndexError:
        return None
    return None


async def load_reference_images(urls: list[str], settings: Settings, client: httpx.AsyncClient) -> list[ReferenceImage]:
    """Fetch all reference images concurrently. Raises ReferenceImageError on the first unusable one."""

    async def load(index: int, url: str) -> ReferenceImage:
        try:
            local = _local_file(url, settings)
            data = local.read_bytes() if local else await _download(url, client)
            if len(data) > MAX_REFERENCE_BYTES:
                raise ValueError(f"is larger than {MAX_REFERENCE_BYTES // (1024 * 1024)} MB")
            mime = _sniff_mime(data)
            if mime is None:
                raise ValueError("is not a supported image (PNG, JPEG or WebP)")
            return ReferenceImage(mime, data)
        except ValueError as e:
            raise ReferenceImageError(index, str(e)) from None
        except httpx.TimeoutException:
            raise ReferenceImageError(index, "timed out while downloading") from None
        except httpx.HTTPError as e:
            raise ReferenceImageError(index, f"could not be downloaded ({type(e).__name__})") from None

    return list(await asyncio.gather(*(load(i, url) for i, url in enumerate(urls))))
