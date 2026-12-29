"""SSRF-safe stdlib Mobile Reader Mode for sites that block iframe embedding (X-Frame-Options)."""

from __future__ import annotations

import ipaddress
import socket
import urllib.error
import urllib.request
from html.parser import HTMLParser
from typing import Any, Dict, List
from urllib.parse import urljoin, urlparse

MAX_FETCH_BYTES = 512 * 1024  # 512KB cap to keep memory minimal


def _is_public_host(hostname: str) -> bool:
    """Reject loopback, link-local, private RFC1918, multicast, and reserved IPs (anti-SSRF)."""
    low = hostname.lower().strip(".")
    if low in ("localhost", "ip6-localhost", "ip6-loopback") or low.endswith(".local"):
        return False
    try:
        ip = ipaddress.ip_address(low)
        return not (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        )
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(hostname, None, proto=socket.IPPROTO_TCP)
    except OSError:
        return True  # Allow proxy-resolved DNS when behind Sentinel proxy
    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
            if (
                ip.is_private
                or ip.is_loopback
                or ip.is_link_local
                or ip.is_multicast
                or ip.is_reserved
                or ip.is_unspecified
            ):
                return False
        except ValueError:
            return False
    return True


class _MobileArticleParser(HTMLParser):
    SKIP_TAGS = {"script", "style", "noscript", "svg", "template", "iframe"}

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.title = ""
        self._in_title = False
        self._skip_depth = 0
        self._block_buf: List[str] = []
        self.blocks: List[Dict[str, str]] = []
        self._current_tag = "p"
        self.links: List[Dict[str, str]] = []
        self._cur_href = ""
        self._cur_link_text: List[str] = []

    def _flush_block(self) -> None:
        text = " ".join("".join(self._block_buf).split())
        self._block_buf.clear()
        if text and len(self.blocks) < 120:
            self.blocks.append({"tag": self._current_tag, "text": text[:800]})

    def handle_starttag(self, tag: str, attrs: List[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t == "title":
            self._in_title = True
        elif t in ("h1", "h2", "h3", "p", "li", "blockquote", "pre"):
            self._flush_block()
            self._current_tag = t
        elif t == "a":
            amap = dict(attrs)
            href = (amap.get("href") or "").strip()
            if href and not href.lower().startswith(("javascript:", "mailto:", "#")):
                self._cur_href = urljoin(self.base_url, href)
                self._cur_link_text.clear()

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth > 0:
            return
        if t == "title":
            self._in_title = False
        elif t in ("h1", "h2", "h3", "p", "li", "blockquote", "pre"):
            self._flush_block()
            self._current_tag = "p"
        elif t == "a" and self._cur_href:
            label = " ".join("".join(self._cur_link_text).split())[:80]
            if label and len(self.links) < 30 and self._cur_href.startswith(("http://", "https://")):
                self.links.append({"text": label, "url": self._cur_href})
            self._cur_href = ""
            self._cur_link_text.clear()

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title += data
            return
        if self._cur_href:
            self._cur_link_text.append(data)
        self._block_buf.append(data)


def fetch_reader_view(url: str, timeout: float = 8.0) -> Dict[str, Any]:
    """Fetch a public HTTP(S) page and extract a clean mobile reader representation."""
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return {"ok": False, "error": "仅支持公开 http:// 或 https:// 网址"}
    if not _is_public_host(parsed.hostname):
        return {"ok": False, "error": "出于安全策略，阅读模式禁止访问内网或本机地址"}

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Linux; Android 14; MusePhone) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Mobile Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            final_url = resp.geturl()
            final_host = urlparse(final_url).hostname or ""
            if final_host and not _is_public_host(final_host):
                return {"ok": False, "error": "重定向目标为受限内网地址，已拦截"}
            raw = resp.read(MAX_FETCH_BYTES)
            charset = resp.headers.get_content_charset() or "utf-8"
            html_text = raw.decode(charset, errors="replace")
    except Exception as exc:
        return {"ok": False, "error": f"抓取页面失败: {exc}"}

    parser = _MobileArticleParser(final_url)
    parser.feed(html_text)
    parser._flush_block()

    return {
        "ok": True,
        "url": final_url,
        "title": " ".join(parser.title.split())[:120] or final_url,
        "blocks": parser.blocks[:80],
        "links": parser.links[:25],
    }
