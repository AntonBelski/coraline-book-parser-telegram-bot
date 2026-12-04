from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from urllib.parse import quote, urlparse

import httpx
from book_bot.config import settings

try:
    from curl_cffi.requests import AsyncSession as CurlAsyncSession
    HAS_CURL_CFFI = True
except ImportError:
    HAS_CURL_CFFI = False

logger = logging.getLogger(__name__)

BROWSER_PROFILES: tuple[tuple[str, str], ...] = (
    (
        "safari17_0",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_6_1) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.6 Safari/605.1.15",
    ),
    (
        "chrome124",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    ),
    (
        "chrome120",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    ),
)


def _decode_response_text(raw: bytes, headers: dict[str, str], fallback_text: str) -> str:
    """Decode windows-1251 responses accurately when Content-Type or meta charset specifies it."""
    if raw:
        ctype = (headers.get("content-type") or "").lower()
        head = raw[:2048].lower()
        if "windows-1251" in ctype or "cp1251" in ctype or b"windows-1251" in head or b"cp1251" in head:
            return raw.decode("windows-1251", errors="replace")
    return fallback_text


class AntiBlockHttpClient:
    """
    HTTP client adapted from `lego-cheapest-sets-parser-telegram-bot`:
    - TLS/JA3/HTTP2 browser fingerprint impersonation via `curl_cffi`
    - Per-domain rate limiting with jitter
    - Short-lived in-memory cache per cycle
    - Optional proxy rotation (`PROXY_URLS` / `RU_PROXY_URLS`), Cloudflare Worker, and `r.jina.ai` fallback
    """

    def __init__(self) -> None:
        self._domain_locks: dict[str, asyncio.Lock] = {}
        self._domain_last_call: dict[str, float] = {}
        self._url_locks: dict[str, asyncio.Lock] = {}
        self._response_cache: dict[tuple[str, bool], tuple[float, int, str, dict[str, str]]] = {}
        self._sticky_ru_proxy: str | None = None
        self._sticky_proxy: str | None = None
        self.total_requests_made: int = 0
        self.requests_by_domain: dict[str, int] = {}

    def clear_cache(self) -> None:
        self._response_cache.clear()
        self._sticky_ru_proxy = None
        self._sticky_proxy = None

    def record_external_call(self, url: str) -> None:
        domain = urlparse(url).netloc.lower() or "unknown"
        if domain.startswith("www."):
            domain = domain[4:]
        self.total_requests_made += 1
        self.requests_by_domain[domain] = self.requests_by_domain.get(domain, 0) + 1

    def format_api_calls_summary(self) -> str:
        lines = [
            "=" * 88,
            f"EXTERNAL SITE HTTP / API CALLS SUMMARY (Total: {self.total_requests_made} requests)",
            "=" * 88,
        ]
        for dom, cnt in sorted(self.requests_by_domain.items(), key=lambda x: (-x[1], x[0])):
            lines.append(f"  • {dom:<32} : {cnt} call(s)")
        lines.append("=" * 88)
        return "\n".join(lines)

    def _get_domain_lock(self, domain: str) -> asyncio.Lock:
        if domain not in self._domain_locks:
            self._domain_locks[domain] = asyncio.Lock()
        return self._domain_locks[domain]

    def _get_url_lock(self, url: str) -> asyncio.Lock:
        if url not in self._url_locks:
            self._url_locks[url] = asyncio.Lock()
        return self._url_locks[url]

    async def _throttle_domain(self, domain: str) -> None:
        lock = self._get_domain_lock(domain)
        async with lock:
            last = self._domain_last_call.get(domain, 0.0)
            now = time.monotonic()
            if domain == "r.jina.ai":
                delay = random.uniform(3.2, 4.0)
            else:
                delay = random.uniform(settings.min_domain_delay_sec, settings.max_domain_delay_sec)
            wait_for = (last + delay) - now
            if wait_for > 0:
                await asyncio.sleep(wait_for)
            self._domain_last_call[domain] = time.monotonic()

    def _choose_proxy(self, prefer_ru: bool = False, use_eu_proxy: bool = False) -> str | None:
        # Hold one sticky proxy per pass and use proxies ONLY when explicitly requested
        if prefer_ru and settings.ru_proxy_urls:
            if self._sticky_ru_proxy not in settings.ru_proxy_urls:
                self._sticky_ru_proxy = random.choice(settings.ru_proxy_urls)
            return self._sticky_ru_proxy
        if use_eu_proxy and settings.proxy_urls:
            if self._sticky_proxy not in settings.proxy_urls:
                self._sticky_proxy = random.choice(settings.proxy_urls)
            return self._sticky_proxy
        return None

    def get_active_ru_proxy(self) -> str | None:
        return self._choose_proxy(prefer_ru=True)

    def rotate_ru_proxy(self) -> str | None:
        if not settings.ru_proxy_urls:
            self._sticky_ru_proxy = None
            return None
        if len(settings.ru_proxy_urls) == 1:
            self._sticky_ru_proxy = settings.ru_proxy_urls[0]
            return self._sticky_ru_proxy
        candidates = [p for p in settings.ru_proxy_urls if p != self._sticky_ru_proxy]
        self._sticky_ru_proxy = random.choice(candidates or settings.ru_proxy_urls)
        return self._sticky_ru_proxy

    def _build_target_url_and_headers(
        self,
        url: str,
        extra_headers: dict[str, str] | None = None,
        use_cf_worker: bool = False,
        accept_language: str = "ru-RU,ru;q=0.9,pl-PL;q=0.8,en-US;q=0.7,en;q=0.6",
    ) -> tuple[str, dict[str, str]]:
        headers = {
            "User-Agent": BROWSER_PROFILES[0][1],
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": accept_language,
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        }
        if extra_headers:
            headers.update(extra_headers)
        if use_cf_worker and settings.cf_worker_proxy_url:
            worker_base = settings.cf_worker_proxy_url.rstrip("/")
            target = f"{worker_base}/?url={quote(url, safe='')}"
            if settings.cf_worker_secret:
                headers["X-Proxy-Secret"] = settings.cf_worker_secret
            return target, headers
        return url, headers

    async def get_text(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        timeout: float = 20.0,
        use_cf_worker_on_block: bool = True,
        use_jina_html_on_block: bool = True,
        use_cache: bool = True,
        prefer_ru_proxy: bool = False,
        use_proxy: bool = False,
        prefer_profile_order: tuple[int, ...] = (0, 1),
    ) -> tuple[int, str, dict[str, str]]:
        if use_cache:
            now = time.monotonic()
            entry = self._response_cache.get((url, use_jina_html_on_block))
            if entry and entry[0] > now:
                return entry[1], entry[2], entry[3]

        async with self._get_url_lock(url):
            if use_cache:
                now = time.monotonic()
                entry = self._response_cache.get((url, use_jina_html_on_block))
                if entry and entry[0] > now:
                    return entry[1], entry[2], entry[3]

            domain = urlparse(url).netloc.lower()
            await self._throttle_domain(domain)
            self.record_external_call(url)

            proxy = self._choose_proxy(prefer_ru=prefer_ru_proxy, use_eu_proxy=use_proxy)
            target_url, req_headers = self._build_target_url_and_headers(url, headers, use_cf_worker=False)
            status, text, resp_headers = await self._execute_get(
                target_url,
                req_headers,
                proxy,
                timeout,
                retry_on_429=(domain == "r.jina.ai"),
                prefer_profile_order=prefer_profile_order,
            )

            blocked_markers = (
                "403 forbidden",
                "warning: target url returned error 403",
                "<title>just a moment...</title>",
                "just a moment",
                "attention required! | cloudflare",
                "ddos-guard",
                "доступ ограничен",
                "проверка безопасности",
            )
            looks_blocked = status in (0, 403, 429, 503) or (
                status == 200 and any(m in (text or "")[:16000].lower() for m in blocked_markers)
            )

            if looks_blocked and use_cf_worker_on_block and settings.cf_worker_proxy_url:
                cf_url, cf_headers = self._build_target_url_and_headers(url, headers, use_cf_worker=True)
                self.record_external_call(url)
                status, text, resp_headers = await self._execute_get(
                    cf_url, cf_headers, None, timeout, prefer_profile_order=prefer_profile_order
                )
                looks_blocked = status in (0, 403, 429, 503) or (
                    status == 200 and any(m in (text or "")[:16000].lower() for m in blocked_markers)
                )

            if (
                looks_blocked
                and use_jina_html_on_block
                and not url.startswith("https://r.jina.ai/")
            ):
                jina_url = f"https://r.jina.ai/{url}"
                jina_headers = {
                    "User-Agent": BROWSER_PROFILES[0][1],
                    "X-Return-Format": "html",
                }
                if settings.jina_api_key:
                    jina_headers["Authorization"] = f"Bearer {settings.jina_api_key}"
                await self._throttle_domain("r.jina.ai")
                self.record_external_call(jina_url)
                j_status, j_text, j_hdrs = await self._execute_get(
                    jina_url, jina_headers, None, timeout=24.0, retry_on_429=True
                )
                if (
                    j_status == 200
                    and j_text
                    and len(j_text) > 1000
                    and not any(m in j_text[:2500].lower() for m in blocked_markers)
                ):
                    status, text, resp_headers = 200, j_text, j_hdrs

            if use_cache and status == 200 and text:
                if len(self._response_cache) > 250:
                    self._response_cache.clear()
                self._response_cache[(url, use_jina_html_on_block)] = (
                    time.monotonic() + 90.0,
                    status,
                    text,
                    resp_headers,
                )
            return status, text, resp_headers

    async def get_json(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        timeout: float = 20.0,
        prefer_ru_proxy: bool = False,
        use_proxy: bool = False,
    ) -> tuple[int, dict | list | None]:
        json_headers = {"Accept": "application/json, text/plain, */*"}
        if headers:
            json_headers.update(headers)
        status, text, _ = await self.get_text(
            url,
            headers=json_headers,
            timeout=timeout,
            use_jina_html_on_block=False,
            prefer_ru_proxy=prefer_ru_proxy,
            use_proxy=use_proxy,
        )
        if status >= 400 or not text:
            return status, None
        try:
            return status, json.loads(text)
        except Exception:
            return status, None

    async def get_bytes(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        timeout: float = 15.0,
        prefer_ru_proxy: bool = False,
        use_proxy: bool = False,
        max_bytes: int = 9_500_000,
    ) -> tuple[int, bytes, str]:
        """Download binary media (e.g., listing cover photo) safely for Telegram upload."""
        req_hdrs = {
            "User-Agent": BROWSER_PROFILES[0][1],
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        }
        if headers:
            req_hdrs.update(headers)
        proxy = self._choose_proxy(prefer_ru=prefer_ru_proxy, use_eu_proxy=use_proxy)
        self.record_external_call(url)

        if HAS_CURL_CFFI:
            try:
                async with CurlAsyncSession(
                    impersonate=BROWSER_PROFILES[0][0],
                    proxy=proxy,
                    timeout=timeout,
                ) as session:
                    resp = await session.get(url, headers=req_hdrs, allow_redirects=True)
                    ctype = str(resp.headers.get("content-type") or "").lower()
                    content = resp.content or b""
                    if 0 < len(content) <= max_bytes:
                        return int(resp.status_code), content, ctype
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("curl_cffi get_bytes failed for %s: %s", url, exc)

        try:
            async with httpx.AsyncClient(proxy=proxy, timeout=timeout, follow_redirects=True) as client:
                resp = await client.get(url, headers=req_hdrs)
                ctype = str(resp.headers.get("content-type") or "").lower()
                content = resp.content or b""
                if len(content) <= max_bytes:
                    return int(resp.status_code), content, ctype
        except Exception as exc:
            logger.debug("httpx get_bytes failed for %s: %s", url, exc)
        return 0, b"", ""

    async def _execute_get(
        self,
        url: str,
        headers: dict[str, str],
        proxy: str | None,
        timeout: float,
        retry_on_429: bool = False,
        prefer_profile_order: tuple[int, ...] = (0, 1),
    ) -> tuple[int, str, dict[str, str]]:
        transient_statuses = {0, 500, 502, 503, 504}
        if retry_on_429:
            transient_statuses.add(429)

        last_result: tuple[int, str, dict[str, str]] = (0, "", {})
        for attempt in range(2):
            last_result = await self._execute_get_once(
                url, headers, proxy, timeout, prefer_profile_order=prefer_profile_order
            )
            status, _, resp_hdrs = last_result
            if status not in transient_statuses or attempt == 1:
                return last_result
            backoff = random.uniform(1.5, 3.0)
            if status == 429:
                retry_after = resp_hdrs.get("retry-after", "")
                try:
                    backoff = min(max(float(retry_after), 4.0), 10.0)
                except ValueError:
                    backoff = 5.0
            await asyncio.sleep(backoff)
        return last_result

    async def _execute_get_once(
        self,
        url: str,
        headers: dict[str, str],
        proxy: str | None,
        timeout: float,
        prefer_profile_order: tuple[int, ...] = (0, 1),
    ) -> tuple[int, str, dict[str, str]]:
        if HAS_CURL_CFFI:
            for pos, prof_idx in enumerate(prefer_profile_order):
                impersonate, matching_ua = BROWSER_PROFILES[prof_idx]
                req_hdrs = dict(headers)
                req_hdrs["User-Agent"] = matching_ua
                try:
                    async with CurlAsyncSession(
                        impersonate=impersonate,
                        proxy=proxy,
                        timeout=timeout,
                    ) as session:
                        resp = await session.get(url, headers=req_hdrs, allow_redirects=True)
                        hdrs = {k.lower(): v for k, v in resp.headers.items()}
                        if resp.status_code not in (403, 405) or pos == len(prefer_profile_order) - 1:
                            decoded = _decode_response_text(resp.content or b"", hdrs, resp.text)
                            return resp.status_code, decoded, hdrs
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.debug("curl_cffi (%s) failed for %s: %s", impersonate, url, exc)

        try:
            async with httpx.AsyncClient(proxy=proxy, timeout=timeout, follow_redirects=True) as client:
                resp = await client.get(url, headers=headers)
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                decoded = _decode_response_text(resp.content or b"", hdrs, resp.text)
                return resp.status_code, decoded, hdrs
        except Exception as exc:
            logger.warning("HTTP request failed for %s: %s", url, exc)
            return 0, "", {}


http_client = AntiBlockHttpClient()
