from __future__ import annotations

import asyncio
import random
import re
from urllib.parse import quote
from bs4 import BeautifulSoup

from book_bot.config import settings
from book_bot.models import BookOffer
from book_bot.scrapers.base import (
    BaseBookScraper,
    build_classified_offer,
    detect_currency,
    extract_card_image_url,
    is_waf_challenge_page,
    parse_price_number,
)
from book_bot.services.http_client import BROWSER_PROFILES, HAS_CURL_CFFI, http_client

if HAS_CURL_CFFI:
    from curl_cffi.requests import AsyncSession as CurlAsyncSession
else:
    CurlAsyncSession = None  # type: ignore[assignment,misc]


class AvitoScraper(BaseBookScraper):
    """
    Avito.ru Books & Magazines scraper sorted by date (`s=104`).
    Uses a persistent cookie session, realistic navigation headers, polite inter-query
    delays, and RU residential proxy + TLS profile rotation on 429/403 blocks.
    """

    source_name = "avito.ru"
    region = "RU"
    interval_minutes = 30

    @staticmethod
    def _avito_headers(ua: str, referer: str) -> dict[str, str]:
        return {
            "User-Agent": ua,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.5,en;q=0.3",
            "Referer": referer,
            "Upgrade-Insecure-Requests": "1",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-User": "?1",
        }

    async def _close_avito_session(self, state: dict) -> None:
        sess = state.pop("session", None)
        if sess is not None:
            try:
                await sess.close()
            except Exception:
                pass

    async def _fetch_avito_page(self, state: dict, url: str, referer: str) -> tuple[int, str]:
        if not HAS_CURL_CFFI or CurlAsyncSession is None:
            st, html, _ = await http_client.get_text(
                url,
                headers={"Accept-Language": "ru-RU,ru;q=0.9", "Referer": referer},
                prefer_ru_proxy=True,
                use_cf_worker_on_block=False,
                use_jina_html_on_block=False,
                use_cache=False,
                timeout=25.0,
            )
            return st, html

        last_status = 0
        for attempt in range(3):
            prof_idx = int(state.get("prof_idx", 0)) % len(BROWSER_PROFILES)
            impersonate, ua = BROWSER_PROFILES[prof_idx]
            if state.get("session") is None:
                state["session"] = CurlAsyncSession(
                    impersonate=impersonate,
                    proxy=state.get("proxy"),
                    timeout=25.0,
                )
            sess = state["session"]
            http_client.record_external_call(url)
            status = 0
            text = ""
            try:
                resp = await sess.get(
                    url,
                    headers=self._avito_headers(ua, referer),
                    allow_redirects=True,
                )
                status = int(resp.status_code)
                text = resp.text or ""
            except asyncio.CancelledError:
                raise
            except Exception:
                status = 0
                text = ""

            last_status = status
            if status == 200 and text and not is_waf_challenge_page(text):
                return 200, text

            if attempt < 2:
                await self._close_avito_session(state)
                backoff = random.uniform(6.0, 9.0) if attempt == 0 else random.uniform(9.0, 13.0)
                await asyncio.sleep(backoff)
                state["proxy"] = http_client.rotate_ru_proxy()
                state["prof_idx"] = (prof_idx + 1) % len(BROWSER_PROFILES)

        return last_status, ""

    async def fetch_offers(self) -> list[BookOffer]:
        allowed, skip_reason = settings.should_run_avito()
        if not allowed:
            self._mark_skipped(skip_reason)
            return []

        query_specs: tuple[tuple[str, bool], ...] = (
            ("Коралина", False),
            ("Каролина", True),
            ("978-5-17-059627-0", False),
            ("978-5-271-24001-0", False),
        )
        offers: list[BookOffer] = []
        failed_queries: list[str] = []
        session_state: dict = {
            "session": None,
            "proxy": http_client.get_active_ru_proxy(),
            "prof_idx": 1,  # Start with chrome124 (less blocked on Avito)
        }
        prev_referer = "https://www.avito.ru/"

        try:
            for q_idx, (q, is_karolina_typo) in enumerate(query_specs):
                if q_idx > 0:
                    await asyncio.sleep(random.uniform(3.5, 5.5))
                url = f"https://www.avito.ru/all/knigi_i_zhurnaly?q={quote(q)}&s=104"
                self._record_url(url)
                status, html = await self._fetch_avito_page(session_state, url, prev_referer)
                prev_referer = url

                if status != 200 or not html or is_waf_challenge_page(html):
                    failed_queries.append(f"{q} (HTTP {status})")
                    continue

                soup = BeautifulSoup(html, "lxml")
                cards = soup.select("[data-marker='item']")
                for idx, card in enumerate(cards):
                    title_el = card.select_one("[itemprop='name'], [data-marker='item-title']")
                    link_el = card.select_one("a[data-marker='item-title'], a[itemprop='url']")
                    if not title_el or not link_el:
                        continue
                    title = " ".join(title_el.get_text(" ").split())
                    href = str(link_el.get("href") or "").strip()
                    if not title or not href:
                        continue
                    full_url = (href if href.startswith("http") else f"https://www.avito.ru{href}").split("?")[0]
                    ext_id = str(card.get("data-item-id") or "")
                    if not ext_id:
                        m = re.search(r"_(\d+)(?:\?|$)", full_url)
                        ext_id = m.group(1) if m else f"avito-{idx}"

                    price_el = card.select_one("[itemprop='price'], [data-marker='item-price']")
                    price_val = None
                    if price_el:
                        raw_p = str(price_el.get("content") or price_el.get_text(" ", strip=True))
                        price_val = parse_price_number(raw_p)

                    desc_el = card.select_one("[class*='description'], [itemprop='description']")
                    desc = " ".join(desc_el.get_text(" ").split()) if desc_el else ""
                    loc_el = card.select_one("[data-marker='item-location'], [class*='geo']")
                    loc = " ".join(loc_el.get_text(" ").split()) if loc_el else "Россия"

                    off = build_classified_offer(
                        title=title,
                        description=f"{desc} | {loc}".strip(" |") if desc else loc,
                        source=self.source_name,
                        region=self.region,
                        url=full_url,
                        external_id=ext_id,
                        price_amount=price_val,
                        currency="RUB",
                        location=loc,
                        query_used=q,
                        image_url=extract_card_image_url(card, "https://www.avito.ru"),
                        is_book_category=True,
                        allow_karolina_typo=is_karolina_typo,
                    )
                    if off:
                        offers.append(off)
        finally:
            await self._close_avito_session(session_state)

        if failed_queries:
            err = f"{len(failed_queries)}/{len(query_specs)} queries failed: {', '.join(failed_queries)}"
            if not settings.ru_proxy_urls:
                err += " [add RU_PROXY_URLS secret with RU residential proxy]"
            self._record_failure(err)
        else:
            self.last_error = None
        return offers


class FarpostScraper(BaseBookScraper):
    """FarPost.ru Books & Hobbies (Siberia & Russian Far East)."""

    source_name = "farpost.ru"
    region = "RU"
    interval_minutes = 5

    async def fetch_offers(self) -> list[BookOffer]:
        urls = (
            ("Коралина", f"https://www.farpost.ru/vladivostok/hobby/books/?query={quote('Коралина')}"),
            ("Коралина (все)", f"https://www.farpost.ru/hobby/?query={quote('Коралина')}"),
        )
        offers: list[BookOffer] = []
        any_200 = False

        for q, url in urls:
            self._record_url(url)
            status, html, _ = await http_client.get_text(url)
            if status != 200 or not html or is_waf_challenge_page(html):
                self._record_failure(f"HTTP {status} on {url}")
                continue
            any_200 = True

            soup = BeautifulSoup(html, "lxml")
            for idx, row in enumerate(soup.select(".bull-item, [data-bulletin-id], tr.bull-list-item-js")):
                a = row.select_one("a.bulletinLink, a[href*='/hobby/']")
                if not a:
                    continue
                title = " ".join(a.get_text(" ").split())
                href = str(a.get("href") or "").strip()
                if not title or not href:
                    continue
                full_url = href if href.startswith("http") else f"https://www.farpost.ru{href}"
                ext_id = str(row.get("data-bulletin-id") or f"fp-{idx}")
                p_el = row.select_one(".price-block__price, [data-role='price']")
                p_txt = p_el.get_text(" ", strip=True) if p_el else ""
                ctx = " ".join(row.get_text(" ").split())

                off = build_classified_offer(
                    title=title,
                    description=ctx,
                    source=self.source_name,
                    region=self.region,
                    url=full_url,
                    external_id=ext_id,
                    raw_price_text=p_txt,
                    currency="RUB",
                    location="РФ (FarPost)",
                    query_used=q,
                    image_url=extract_card_image_url(row, "https://www.farpost.ru"),
                    is_book_category=True,
                )
                if off:
                    offers.append(off)

        if any_200:
            self.last_error = None
        return offers


class LiveLibBookswapScraper(BaseBookScraper):
    """LiveLib.ru reader bookswap / sale listings."""

    source_name = "livelib.ru"
    region = "RU"
    interval_minutes = 5

    async def fetch_offers(self) -> list[BookOffer]:
        url = f"https://www.livelib.ru/bookswap?filter[search]={quote('Коралина')}"
        self._record_url(url)
        status, html, _ = await http_client.get_text(url, prefer_profile_order=(1, 0))
        if status != 200 or not html or is_waf_challenge_page(html):
            self._record_failure(f"HTTP {status} on {url}")
            return []

        soup = BeautifulSoup(html, "lxml")
        offers: list[BookOffer] = []
        for idx, card in enumerate(soup.select(".bookswap-item, .brow-book, [id^='bookswap']")):
            ctx = " ".join(card.get_text(" ").split())
            if "коралин" not in ctx.lower():
                continue
            swap_a = card.select_one("a[href*='/bookswap/']")
            book_a = card.select_one("a[href*='/book/']")
            if not swap_a or not book_a:
                continue
            href = str(swap_a.get("href") or "").strip()
            full_url = href if href.startswith("http") else f"https://www.livelib.ru{href}"
            m = re.search(r"/bookswap/(\d+)", href)
            ext_id = m.group(1) if m else f"ll-{idx}"
            title = " ".join(book_a.get_text(" ").split()) or ctx[:90]
            date_txt = " ".join(swap_a.get_text(" ").split())
            # Only parse explicit ruble price if seller specified one (avoid parsing dates or swap counts)
            pm = re.search(r"(\d[\d\s]*)\s*(?:₽|руб\.?)", ctx, re.I)
            price_val = parse_price_number(pm.group(1)) if pm else None
            off = build_classified_offer(
                title=title,
                description=f"{ctx} ({date_txt})",
                source=self.source_name,
                region=self.region,
                url=full_url,
                external_id=ext_id,
                price_amount=price_val,
                currency="RUB",
                location="LiveLib Книгообмен",
                query_used="Коралина",
                published_at=date_txt,
                image_url=extract_card_image_url(card, "https://www.livelib.ru"),
                is_book_category=True,
            )
            if off:
                offers.append(off)
        return offers


class RuslaniaScraper(BaseBookScraper):
    """Ruslania.com (Finland) Russian-language books with EU/worldwide shipping."""

    source_name = "ruslania.com"
    region = "EU"
    interval_minutes = 5

    async def fetch_offers(self) -> list[BookOffer]:
        urls = (
            ("978-5-17-059627-0", "https://ruslania.com/ru/search/general/?q=978-5-17-059627-0"),
            ("Коралина", f"https://ruslania.com/ru/search/general/?q={quote('Коралина')}"),
        )
        offers: list[BookOffer] = []
        any_200 = False
        for q, url in urls:
            self._record_url(url)
            status, html, _ = await http_client.get_text(url)
            if status != 200 or not html or is_waf_challenge_page(html):
                self._record_failure(f"HTTP {status} on {url}")
                continue
            any_200 = True
            soup = BeautifulSoup(html, "lxml")
            for idx, a in enumerate(soup.select("a[href*='/ru/knigi/']")):
                href = str(a.get("href") or "").strip()
                if not re.search(r"/ru/knigi/\d+", href):
                    continue
                title = " ".join(a.get_text(" ").split())
                if not title:
                    continue
                parent = a.find_parent("li") or a.find_parent("article") or a.find_parent("div") or a
                ctx = " ".join(parent.get_text(" ").split())
                if "нет в наличии" in ctx.lower() or "out of stock" in ctx.lower():
                    continue
                # Storefront listing must actually show a price (skip archived catalog stubs)
                pm = re.search(r"(\d+[.,]\d{2})\s*€", ctx)
                if not pm:
                    continue
                price_val = parse_price_number(pm.group(1))
                full_url = href if href.startswith("http") else f"https://ruslania.com{href}"
                m = re.search(r"/ru/knigi/(\d+)", href)
                ext_id = m.group(1) if m else f"rus-{idx}"
                off = build_classified_offer(
                    title=title,
                    description=ctx,
                    source=self.source_name,
                    region=self.region,
                    url=full_url,
                    external_id=ext_id,
                    price_amount=price_val,
                    currency="EUR",
                    location="Финляндия (доставка по ЕС)",
                    query_used=q,
                    image_url=extract_card_image_url(parent, "https://ruslania.com"),
                    is_book_category=True,
                    require_title_match=True,
                )
                if off:
                    offers.append(off)
        if any_200:
            self.last_error = None
        return offers


class KnizkinDomScraper(BaseBookScraper):
    """KniżkinDom (Warsaw) Russian-language bookstore via WooCommerce Store JSON API + HTML fallback."""

    source_name = "knizkindom.pl"
    region = "PL"
    interval_minutes = 1440  # Once per day

    @staticmethod
    def _strip_html(raw: str) -> str:
        if not raw:
            return ""
        return " ".join(BeautifulSoup(raw, "lxml").get_text(" ").split())

    def _parse_store_api_items(self, payload: list, query: str) -> list[BookOffer]:
        offers: list[BookOffer] = []
        for idx, item in enumerate(payload):
            if not isinstance(item, dict):
                continue
            if item.get("is_in_stock") is False:
                continue
            title = self._strip_html(str(item.get("name") or ""))
            permalink = str(item.get("permalink") or "").strip()
            ext_id = str(item.get("id") or f"kd-{idx}")
            if not title or not permalink:
                continue

            prices = item.get("prices") or {}
            raw_p = prices.get("price")
            minor_unit = int(prices.get("currency_minor_unit") or 2)
            curr = str(prices.get("currency_code") or "PLN").upper()
            price_val = None
            if raw_p is not None and str(raw_p).isdigit():
                price_val = round(float(raw_p) / (10 ** minor_unit), 2)

            desc_parts = [
                str(item.get("sku") or ""),
                self._strip_html(str(item.get("short_description") or "")),
                self._strip_html(str(item.get("description") or "")),
            ]
            desc = " ".join(p for p in desc_parts if p)
            imgs = item.get("images") or []
            img_url = str(imgs[0].get("src") or "") if imgs and isinstance(imgs[0], dict) else None
            off = build_classified_offer(
                title=title,
                description=desc,
                source=self.source_name,
                region=self.region,
                url=permalink,
                external_id=ext_id,
                price_amount=price_val,
                currency=curr,
                location="Варшава (Польша)",
                query_used=query,
                image_url=img_url,
                is_book_category=True,
                require_title_match=True,
            )
            if off:
                offers.append(off)
        return offers

    def _parse_html_cards(self, html: str, query: str) -> list[BookOffer]:
        soup = BeautifulSoup(html, "lxml")
        offers: list[BookOffer] = []
        for idx, card in enumerate(soup.select("li.product, article.product, .product-small")):
            a = card.select_one("a[href*='/product/'], a.woocommerce-LoopProduct-link")
            if not a:
                continue
            href = str(a.get("href") or "").strip()
            ctx = " ".join(card.get_text(" ").split())
            if "brak w magazynie" in ctx.lower() or "нет в наличии" in ctx.lower():
                continue
            title_el = card.select_one("h2, .woocommerce-loop-product__title, .name")
            title = " ".join(title_el.get_text(" ").split()) if title_el else ctx[:90]
            ext_id = re.sub(r"[^a-zA-Z0-9_-]", "", href.rstrip("/").split("/")[-1]) or f"kd-{idx}"
            off = build_classified_offer(
                title=title,
                description=ctx,
                source=self.source_name,
                region=self.region,
                url=href,
                external_id=ext_id,
                raw_price_text=ctx,
                currency="PLN",
                location="Варшава (Польша)",
                query_used=query,
                image_url=extract_card_image_url(card, "https://knizkindom.pl"),
                is_book_category=True,
                require_title_match=True,
            )
            if off:
                offers.append(off)
        return offers

    async def fetch_offers(self) -> list[BookOffer]:
        queries = ("Коралина", "9785170596270")
        offers: list[BookOffer] = []
        any_ok = False

        for q in queries:
            api_url = (
                "https://knizkindom.pl/wp-json/wc/store/v1/products"
                f"?search={quote(q)}&per_page=30&orderby=date&order=desc"
            )
            self._record_url(api_url)
            status, payload = await http_client.get_json(api_url, use_proxy=True)
            if status == 200 and isinstance(payload, list):
                any_ok = True
                offers.extend(self._parse_store_api_items(payload, q))
                continue

            html_url = f"https://knizkindom.pl/?s={quote(q)}&post_type=product"
            self._record_url(html_url)
            h_status, html, _ = await http_client.get_text(html_url, use_proxy=True)
            if h_status == 200 and html and not is_waf_challenge_page(html):
                any_ok = True
                offers.extend(self._parse_html_cards(html, q))
            else:
                self._record_failure(f"Store API HTTP {status} / HTML HTTP {h_status} on {html_url}")

        if any_ok:
            self.last_error = None
        return offers


class AlibRuScraper(BaseBookScraper):
    """Alib.ru antiquarian aggregator (optional; guarded by DDoS-Guard on datacenter IPs)."""

    source_name = "alib.ru"
    region = "RU"
    interval_minutes = 1440  # Once per day

    async def fetch_offers(self) -> list[BookOffer]:
        allowed, skip_reason = settings.should_run_strict_waf()
        if not allowed:
            self._mark_skipped(f"{skip_reason} (DDoS-Guard)")
            return []

        url = f"https://www.alib.ru/find3.php4?tfind={quote('Коралина Гейман')}"
        self._record_url(url)
        status, html, _ = await http_client.get_text(url, prefer_ru_proxy=True)
        if status != 200 or not html or is_waf_challenge_page(html):
            hint = "" if settings.ru_proxy_urls else " [add RU_PROXY_URLS secret]"
            self._record_failure(f"HTTP {status} / DDoS-Guard on {url}{hint}")
            return []

        soup = BeautifulSoup(html, "lxml")
        offers: list[BookOffer] = []
        for idx, p_tag in enumerate(soup.select("p")):
            txt = " ".join(p_tag.get_text(" ").split())
            if "коралина" not in txt.lower() or "цена" not in txt.lower():
                continue
            a = p_tag.select_one("a[href]")
            href = str(a.get("href")) if a else url
            full_url = href if href.startswith("http") else f"https://www.alib.ru/{href.lstrip('/')}"
            off = build_classified_offer(
                title=txt[:120],
                description=txt,
                source=self.source_name,
                region=self.region,
                url=full_url,
                external_id=f"alib-{idx}-{abs(hash(txt)) % 1000000}",
                raw_price_text=txt,
                currency="RUB",
                location="Россия (Alib.ru)",
                query_used="Коралина Гейман",
                is_book_category=True,
            )
            if off:
                offers.append(off)
        return offers


class MeshokScraper(BaseBookScraper):
    """Meshok.net auction (optional; guarded by Cloudflare JS challenge)."""

    source_name = "meshok.net"
    region = "RU"
    interval_minutes = 1440  # Once per day

    async def fetch_offers(self) -> list[BookOffer]:
        allowed, skip_reason = settings.should_run_strict_waf()
        if not allowed:
            self._mark_skipped(f"{skip_reason} (Cloudflare)")
            return []

        url = f"https://meshok.net/listing?search={quote('Коралина Гейман')}"
        self._record_url(url)
        status, html, _ = await http_client.get_text(url, prefer_ru_proxy=True)
        if status != 200 or not html or len(html) < 12000 or is_waf_challenge_page(html):
            hint = "" if settings.ru_proxy_urls else " [add RU_PROXY_URLS secret]"
            self._record_failure(f"HTTP {status} / Cloudflare on {url}{hint}")
            return []

        soup = BeautifulSoup(html, "lxml")
        offers: list[BookOffer] = []
        for idx, a in enumerate(soup.select("a[href*='/item/']")):
            href = str(a.get("href") or "").strip()
            title = " ".join(a.get_text(" ").split())
            if not title:
                continue
            parent = a.find_parent("div") or a
            ctx = " ".join(parent.get_text(" ").split())
            m = re.search(r"/item/(\d+)", href)
            ext_id = m.group(1) if m else f"meshok-{idx}"
            full_url = href if href.startswith("http") else f"https://meshok.net{href}"
            off = build_classified_offer(
                title=title,
                description=ctx,
                source=self.source_name,
                region=self.region,
                url=full_url,
                external_id=ext_id,
                raw_price_text=ctx,
                currency="RUB",
                location="Россия (Мешок)",
                query_used="Коралина Гейман",
                image_url=extract_card_image_url(parent, "https://meshok.net"),
                is_book_category=True,
            )
            if off:
                offers.append(off)
        return offers
