"""
直接抓取网页并提取正文。

Tavily/Jina 返回的是整页 Markdown，导航常占满调用方的正文窗口；这里拿到原始
HTML 后用 trafilatura 提取正文。抓取发生在 dev 内网，容器内 DNS 又被 clash
解析成 198.18.x.x 假地址，无法据此判断目标是否在内网，所以：
- 域名经 DoH 解析出真实地址，全部是公网地址才继续；
- 直连已核验的 IP（TLS 仍按原域名校验证书），不再二次解析，避免解析被换成内网；
- 不自动跟随跳转，每一跳都重新核验。
任何一步不满足都返回 None，由调用方回退 Tavily/Jina。页面打开了、只是提不出正文时返回 DirectThin，
调用方据此让 Jina 不等 Firecrawl 就一起读（见 main.read_page）。
"""

import asyncio
import ipaddress
import logging
import os
import time
from contextvars import ContextVar
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import httpx
import trafilatura

import code_blocks

logger = logging.getLogger("reader_service")

DIRECT_READ_ENABLED = os.getenv("DIRECT_READ_ENABLED", "1") != "0"
# 实测直接抓取 p50 1.2s、p90 3s；超时留给 Tavily/Jina 回退
DIRECT_READ_TIMEOUT = float(os.getenv("DIRECT_READ_TIMEOUT", "4"))
# 正文太短多半是 JS 渲染页或拦截页，交给回退链路
DIRECT_READ_MIN_CHARS = int(os.getenv("DIRECT_READ_MIN_CHARS", "300"))
DIRECT_READ_MAX_BYTES = int(os.getenv("DIRECT_READ_MAX_BYTES", str(3 * 1024 * 1024)))
DIRECT_READ_MAX_REDIRECTS = 5
DOH_URL = os.getenv("DIRECT_READ_DOH_URL", "https://223.5.5.5/resolve")
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/129.0 Safari/537.36"
)
_DNS_RECORD_TYPES = {"A": 1, "AAAA": 28}
_FAKE_IP_V4 = ipaddress.ip_network("198.18.0.0/15")
_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
_IPV4_COMPAT_V6 = ipaddress.ip_network("::/96")
_SITE_LOCAL_V6 = ipaddress.ip_network("fec0::/10")


def _is_public_ip(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if not address.is_global or address.is_multicast:
        return False
    if isinstance(address, ipaddress.IPv4Address):
        return address not in _FAKE_IP_V4
    return address not in _NAT64_WELL_KNOWN and address not in _IPV4_COMPAT_V6 and address not in _SITE_LOCAL_V6


@dataclass
class DirectPage:
    content: str
    title: str | None


@dataclass
class DirectThin:
    """页面打开了（没跳转出错、2xx、是 HTML），正文提取太短：多半要靠脚本渲染（今日头条文章就是）或是拦截页。"""


@dataclass
class DirectUnsafe:
    """首跳或跳转目标指向私网/保留地址或携带账密：调用方应直接拒绝，不再把网址转给外部第三方平台。"""

    kind: str


last_skip_kind: ContextVar[str | None] = ContextVar("last_skip_kind", default=None)
preresolved_host: ContextVar[tuple[str, str] | None] = ContextVar("preresolved_host", default=None)


class DirectReadSkipped(Exception):
    """直接读取不适用；kind 只用于日志，不含 URL。"""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


async def _resolve_public_ip(client: httpx.AsyncClient, host: str) -> str:
    normalized = host.lower().rstrip(".")
    cached = preresolved_host.get()
    if cached is not None:
        preresolved_host.set(None)
        if cached[0] == normalized:
            return cached[1]

    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if not _is_public_ip(literal):
            raise DirectReadSkipped("private_address")
        return str(literal)

    record_items = list(_DNS_RECORD_TYPES.items())
    responses = await asyncio.gather(
        *(client.get(DOH_URL, params={"name": host, "type": record_type}) for record_type, _ in record_items)
    )
    addresses = []
    for (_, type_code), response in zip(record_items, responses):
        response.raise_for_status()
        for answer in response.json().get("Answer") or []:
            if isinstance(answer, dict) and answer.get("type") == type_code:
                try:
                    addresses.append(ipaddress.ip_address(answer.get("data")))
                except ValueError:
                    raise DirectReadSkipped("dns_invalid") from None
    if not addresses:
        raise DirectReadSkipped("dns_unresolved")
    # 任一记录指向非公网就整体放弃，不挑“安全”的那条去连。
    if not all(_is_public_ip(address) for address in addresses):
        raise DirectReadSkipped("private_address")
    ipv4 = [address for address in addresses if address.version == 4]
    return str((ipv4 or addresses)[0])


async def _fetch_html(client: httpx.AsyncClient, url: str) -> tuple[str, bytes]:
    current = url
    for _ in range(DIRECT_READ_MAX_REDIRECTS + 1):
        parts = urlsplit(current)
        host = parts.hostname
        if parts.scheme not in ("http", "https") or not host:
            raise DirectReadSkipped("unsupported_url")
        if parts.username is not None or parts.password is not None:
            raise DirectReadSkipped("url_credentials")
        if parts.port not in (None, 80, 443):
            raise DirectReadSkipped("unsupported_port")

        address = await _resolve_public_ip(client, host)
        netloc = f"[{address}]" if ":" in address else address
        host_header = host
        if parts.port:
            netloc = f"{netloc}:{parts.port}"
            host_header = f"{host}:{parts.port}"
        request = client.build_request(
            "GET",
            parts._replace(netloc=netloc, fragment="").geturl(),
            headers={
                "Host": host_header,
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            },
            extensions={"sni_hostname": host} if parts.scheme == "https" else {},
        )
        response = await client.send(request, stream=True)
        try:
            if response.is_redirect:
                location = response.headers.get("location")
                if not location:
                    raise DirectReadSkipped("bad_redirect")
                current = urljoin(current, location)
                continue
            if response.status_code >= 400:
                raise DirectReadSkipped("http_status")
            if "html" not in response.headers.get("content-type", "").lower():
                raise DirectReadSkipped("not_html")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > DIRECT_READ_MAX_BYTES:
                    raise DirectReadSkipped("too_large")
            return current, bytes(body)
        finally:
            await response.aclose()
    raise DirectReadSkipped("too_many_redirects")


def _extract(html: bytes, url: str) -> DirectPage:
    # 交给 trafilatura 按页面声明识别编码，国内站点不少只在 meta 里写 GBK。
    tree = trafilatura.load_html(html)
    blocks: list[tuple[str, str, str]] = []
    if tree is not None:
        # 代码块和标签页先处理，不然常被 trafilatura 当噪声去掉（见 code_blocks）
        try:
            code_blocks.show_tab_panels(tree)
            blocks = code_blocks.take_code_blocks(tree)
        except Exception:
            # 处理不了的页面照原来那样提取（树可能改了一半，从头来），不为这个转去付费的上游
            logger.exception("reader_code_blocks_failed domain=%s", urlsplit(url).hostname)
            tree, blocks = None, []
    content = trafilatura.extract(
        tree if tree is not None else html,
        url=url,
        output_format="markdown",
        include_tables=True,
        include_links=True,
    )
    if content and blocks:
        content = code_blocks.put_back(content, blocks)
    if not content or len(content.strip()) < DIRECT_READ_MIN_CHARS:
        raise DirectReadSkipped("extract_too_short")
    # 只取标题：实测日期常被填成当天、站点名常是版权行，不可靠就不给。
    metadata = trafilatura.extract_metadata(html, default_url=url)
    return DirectPage(content=content, title=getattr(metadata, "title", None) or None)


async def read_direct(url: str, domain: str) -> DirectPage | DirectThin | None:
    """成功返回正文；页面打开了但提不出正文返回 DirectThin；不适用或失败返回 None（原因记在 last_skip_kind）。调用方据此回退。"""
    last_skip_kind.set(None)
    if not DIRECT_READ_ENABLED:
        return None
    started_at = time.monotonic()
    kind = "request_error"
    try:
        async with httpx.AsyncClient(timeout=DIRECT_READ_TIMEOUT, follow_redirects=False, trust_env=False) as client:
            final_url, html = await asyncio.wait_for(
                _fetch_html(client, url), timeout=DIRECT_READ_TIMEOUT
            )
        # 提取是纯 CPU 计算，放到线程里免得卡住其他请求；体积已被 MAX_BYTES 限制。
        return await asyncio.to_thread(_extract, html, final_url)
    except DirectReadSkipped as exc:
        kind = exc.kind
    except (httpx.TimeoutException, asyncio.TimeoutError):
        kind = "timeout"
    except httpx.HTTPStatusError:
        kind = "dns_error"
    except Exception:
        kind = "request_error"
    last_skip_kind.set(kind)
    logger.warning(
        "reader_direct_skipped domain=%s kind=%s duration_ms=%s",
        domain,
        kind,
        max(0, int((time.monotonic() - started_at) * 1000)),
    )
    return DirectThin() if kind == "extract_too_short" else None
