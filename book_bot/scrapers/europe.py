from __future__ import annotations

import asyncio
import base64
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from urllib.parse import quote
from bs4 import BeautifulSoup
import httpx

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
from book_bot.services.http_client import http_client


class KleinanzeigenScraper(BaseBookScraper):
    """Kleinanzeigen.de (Germany) Books & Magazines sorted by newest."""

    source_name = "kleinanzeigen.de"
    region = "EU"
    interval_minutes = 5

    async def fetch_offers(self) -> list[BookOffer]:
        urls = (
            ("koralina", "https://www.kleinanzeigen.de/s-buecher-zeitschriften/sortierung:neueste/koralina/k0c76"),
            ("Коралина", f"https://www.kleinanzeigen.de/s-buecher-zeitschriften/sortierung:neueste/{quote('коралина')}/k0c76"),
        )
        offers: list[BookOffer] = []
        any_200 = False
        de_headers = {"Accept-Language": "de-DE,de;q=0.9,en;q=0.8"}

        for q, url in urls:
            self._record_url(url)
            status, html, _ = await http_client.get_text(
                url,
                headers=de_headers,
                prefer_profile_order=(0, 1, 2),
                use_jina_html_on_block=False,
                timeout=22.0,
            )
            if status in (403, 429, 503):
                await asyncio.sleep(3.0)
                status, html, _ = await http_client.get_text(
                    url,
                    headers=de_headers,
                    prefer_profile_order=(1, 2, 0),
                    use_jina_html_on_block=False,
                    use_cache=False,
                    timeout=22.0,
                )

            if status == 200 and html and not is_waf_challenge_page(html):
                any_200 = True
                soup = BeautifulSoup(html, "lxml")
                seen_hrefs: set[str] = set()
                for idx, a in enumerate(soup.select("a.ellipsis[href*='/s-anzeige/'], h2 a[href*='/s-anzeige/'], a[href*='/s-anzeige/']")):
                    href = str(a.get("href") or "").strip()
                    norm_href = href.split("?")[0]
                    if not href or norm_href in seen_hrefs:
                        continue
                    title = " ".join(a.get_text(" ").split())
                    if not title or title.isdigit():
                        continue
                    seen_hrefs.add(norm_href)
                    card = a.find_parent("article") or a.find_parent("li") or a.find_parent("div") or a
                    ctx = " ".join(card.get_text(" ").split())
                    m = re.search(r"/(\d+)-\d+-\d+", href)
                    ext_id = m.group(1) if m else f"kl-{idx}"
                    p_el = card.select_one(".aditem-main--middle--price-shipping--price")
                    if p_el:
                        price_val = parse_price_number(p_el.get_text(" ", strip=True))
                    else:
                        pm = re.search(r"(\d[\d\s.,]*)\s*€", ctx)
                        price_val = parse_price_number(pm.group(1)) if pm else None
                    full_url = href if href.startswith("http") else f"https://www.kleinanzeigen.de{href}"

                    off = build_classified_offer(
                        title=title,
                        description=ctx,
                        source=self.source_name,
                        region=self.region,
                        url=full_url,
                        external_id=ext_id,
                        price_amount=price_val,
                        currency="EUR",
                        location="Германия",
                        query_used=q,
                        image_url=extract_card_image_url(card, "https://www.kleinanzeigen.de"),
                        is_book_category=True,
                    )
                    if off:
                        offers.append(off)
                continue

            # Fallback to r.jina.ai Markdown output if direct HTML is blocked (403/429)
            edge_url = f"https://r.jina.ai/{url}"
            e_st, md_text, _ = await http_client.get_text(
                edge_url,
                use_cf_worker_on_block=False,
                use_jina_html_on_block=False,
                timeout=22.0,
            )
            if (
                e_st == 200
                and md_text
                and "kleinanzeigen" in md_text.lower()
                and not is_waf_challenge_page(md_text)
                and "error 403" not in md_text[:1500].lower()
            ):
                any_200 = True
                seen_urls: set[str] = set()
                pat = re.compile(
                    r"\[([^\]]{3,180})\]\((https://www\.kleinanzeigen\.de/s-anzeige/[^\s)\"]+)"
                )
                for idx, m in enumerate(pat.finditer(md_text)):
                    title = " ".join(m.group(1).split())
                    full_url = m.group(2).split("?")[0]
                    if not title or full_url in seen_urls or title.startswith("!"):
                        continue
                    seen_urls.add(full_url)
                    idm = re.search(r"/(\d+)-\d+-\d+", full_url)
                    ext_id = idm.group(1) if idm else f"kl-md-{idx}"
                    snippet = md_text[max(0, m.start() - 60): min(len(md_text), m.end() + 180)]
                    pm = re.search(r"(\d[\d\s.,]*)\s*€", snippet)
                    price_val = parse_price_number(pm.group(1)) if pm else None
                    img_m = re.search(r"!\[[^\]]*\]\((https?://[^\s)\"]+)", snippet)
                    off = build_classified_offer(
                        title=title,
                        description=snippet,
                        source=self.source_name,
                        region=self.region,
                        url=full_url,
                        external_id=ext_id,
                        price_amount=price_val,
                        currency="EUR",
                        location="Германия",
                        query_used=q,
                        image_url=img_m.group(1) if img_m else None,
                        is_book_category=True,
                    )
                    if off:
                        offers.append(off)
            else:
                self._record_failure(f"HTTP {status} on {url}")

        if any_200:
            self.last_error = None
        return offers


class EbayBooksScraper(BaseBookScraper):
    """Official eBay Browse API (`sort=newlyListed`) with HTML fallback for eBay DE & PL."""

    interval_minutes = 5
    MARKETPLACE_IDS: dict[str, str] = {
        "ebay.de": "EBAY_DE",
        "ebay.pl": "EBAY_PL",
    }

    def __init__(self, domain: str, region: str, default_currency: str) -> None:
        super().__init__()
        self.source_name = domain
        self.domain = domain
        self.region = region
        self.default_currency = default_currency
        self._token: str | None = None
        self._token_expires_at: float = 0.0

    async def _get_browse_token(self) -> str | None:
        if not settings.ebay_client_id or not settings.ebay_client_secret:
            return None
        if self._token and time.time() < self._token_expires_at - 60:
            return self._token
        creds = f"{settings.ebay_client_id}:{settings.ebay_client_secret}".encode()
        b64 = base64.b64encode(creds).decode()
        token_url = "https://api.ebay.com/identity/v1/oauth2/token"
        http_client.record_external_call(token_url)
        async with httpx.AsyncClient(timeout=14.0) as client:
            resp = await client.post(
                token_url,
                headers={
                    "Authorization": f"Basic {b64}",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                data={
                    "grant_type": "client_credentials",
                    "scope": "https://api.ebay.com/oauth/api_scope",
                },
            )
            if resp.status_code == 200:
                data = resp.json()
                self._token = data.get("access_token")
                self._token_expires_at = time.time() + int(data.get("expires_in", 7200))
                return self._token
            self._record_failure(f"eBay OAuth HTTP {resp.status_code}")
        return None

    async def _fetch_via_browse_api(self, token: str) -> list[BookOffer]:
        marketplace_id = self.MARKETPLACE_IDS.get(self.domain, "EBAY_DE")
        queries = (
            ("9785170596270", "9785271240010", "Коралина Гейман", "Koralina Gaiman")
            if self.domain == "ebay.pl"
            else ("9785170596270", "9785271240010", "Коралина Гейман")
        )
        offers: list[BookOffer] = []
        any_200 = False
        async with httpx.AsyncClient(timeout=18.0) as client:
            for q in queries:
                url = (
                    "https://api.ebay.com/buy/browse/v1/item_summary/search"
                    f"?q={quote(q)}&sort=newlyListed&limit=40"
                )
                self._record_url(url)
                http_client.record_external_call(url)
                resp = await client.get(
                    url,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "X-EBAY-C-MARKETPLACE-ID": marketplace_id,
                        "Accept": "application/json",
                    },
                )
                if resp.status_code != 200:
                    self._record_failure(f"Browse API HTTP {resp.status_code} on {url}")
                    continue
                any_200 = True
                data = resp.json()
                for idx, item in enumerate(data.get("itemSummaries") or []):
                    title = str(item.get("title") or "").strip()
                    item_url = str(item.get("itemWebUrl") or "").split("?")[0]
                    raw_id = str(item.get("itemId") or f"ebay-{idx}")
                    m = re.search(r"\|(\d+)\|", raw_id)
                    ext_id = m.group(1) if m else raw_id
                    if not title or not item_url:
                        continue
                    price_obj = item.get("price") or {}
                    price_val = parse_price_number(str(price_obj.get("value") or ""))
                    curr = str(price_obj.get("currency") or self.default_currency).upper()
                    loc_obj = item.get("itemLocation") or {}
                    loc = ", ".join(
                        str(x) for x in (loc_obj.get("city"), loc_obj.get("country")) if x
                    ) or self.region
                    desc_parts = [
                        str(item.get("shortDescription") or ""),
                        str(item.get("condition") or ""),
                    ]
                    thumbs = item.get("thumbnailImages") or []
                    img_url = (
                        (item.get("image") or {}).get("imageUrl")
                        or (thumbs[0].get("imageUrl") if thumbs and isinstance(thumbs[0], dict) else None)
                    )
                    off = build_classified_offer(
                        title=title,
                        description=" ".join(p for p in desc_parts if p),
                        source=self.source_name,
                        region=self.region,
                        url=item_url,
                        external_id=ext_id,
                        price_amount=price_val,
                        currency=curr,
                        location=loc,
                        condition=str(item.get("condition") or "Used / Unknown"),
                        query_used=q,
                        published_at=item.get("itemOriginDate"),
                        image_url=img_url,
                    )
                    if off:
                        offers.append(off)
        if any_200:
            self.last_error = None
        return offers

    async def fetch_offers(self) -> list[BookOffer]:
        if settings.ebay_client_id and settings.ebay_client_secret:
            token = await self._get_browse_token()
            if not token:
                return []
            return await self._fetch_via_browse_api(token)

        allowed, skip_reason = settings.should_run_strict_waf()
        if not allowed:
            self._mark_skipped(f"{skip_reason} (eBay datacenter IP block)")
            return []
        queries = ("9785170596270", "Коралина Гейман")
        offers: list[BookOffer] = []
        any_200 = False

        for q in queries:
            url = f"https://www.{self.domain}/sch/i.html?_nkw={quote(q)}&_sop=10&_ipg=60"
            self._record_url(url)
            status, html, _ = await http_client.get_text(
                url, prefer_profile_order=(0, 1), timeout=22.0
            )
            if status != 200 or not html or is_waf_challenge_page(html):
                hint = " [configure free EBAY_CLIENT_ID/EBAY_CLIENT_SECRET for Browse API or PROXY_URLS/CF_WORKER_PROXY_URL]"
                self._record_failure(f"HTTP {status} on {url}{hint}")
                continue
            any_200 = True

            soup = BeautifulSoup(html, "lxml")
            for idx, item in enumerate(soup.select("li.s-item, li.s-card")):
                a = item.select_one("a[href*='/itm/']")
                if not a:
                    continue
                href = str(a.get("href") or "").split("?")[0]
                m = re.search(r"/itm/(\d+)", href)
                if not m or m.group(1) == "123456":
                    continue
                ext_id = m.group(1)
                t_el = item.select_one(".s-item__title, .s-card__title")
                title = " ".join(t_el.get_text(" ").split()) if t_el else ""
                title = re.sub(
                    r"(Wird in neuem Fenster.*|Otwiera się w nowym oknie.*)$",
                    "",
                    title,
                    flags=re.I,
                ).strip()
                if not title or title.lower().startswith("shop on ebay"):
                    continue
                p_el = item.select_one(".s-item__price, .s-card__price")
                p_txt = p_el.get_text(" ", strip=True) if p_el else ""
                ctx = " ".join(item.get_text(" ").split())

                off = build_classified_offer(
                    title=title,
                    description=ctx,
                    source=self.source_name,
                    region=self.region,
                    url=href,
                    external_id=ext_id,
                    raw_price_text=p_txt,
                    currency=detect_currency(p_txt, default=self.default_currency),
                    location=self.region,
                    query_used=q,
                    image_url=extract_card_image_url(item, f"https://www.{self.domain}"),
                )
                if off:
                    offers.append(off)

        if any_200:
            self.last_error = None
        return offers


class SsComRssScraper(BaseBookScraper):
    """SS.com (Latvia) Books section via official 5-minute RSS feed (`ttl=5`)."""

    source_name = "ss.com"
    region = "BALTICS (LV)"
    interval_minutes = 5

    @staticmethod
    def _parse_rss_xml(xml_text: str) -> list[BookOffer]:
        root = ET.fromstring(xml_text)
        offers: list[BookOffer] = []
        for idx, item in enumerate(root.findall(".//item")):
            title = " ".join((item.findtext("title") or "").split())
            link = (item.findtext("link") or "").strip()
            raw_desc = item.findtext("description") or ""
            pub_date = (item.findtext("pubDate") or "").strip() or None
            if not title or not link:
                continue
            desc_soup = BeautifulSoup(raw_desc, "lxml")
            desc_clean = " ".join(desc_soup.get_text(" ").split())
            img_url = extract_card_image_url(desc_soup, "https://www.ss.com")
            m = re.search(r"/([a-z0-9]+)\.html", link, re.I)
            ext_id = m.group(1) if m else f"ss-{idx}-{abs(hash(link)) % 1000000}"
            combined_txt = f"{title} {desc_clean}"
            price_val = parse_price_number(combined_txt)
            off = build_classified_offer(
                title=title,
                description=desc_clean,
                source="ss.com",
                region="BALTICS (LV)",
                url=link,
                external_id=ext_id,
                price_amount=price_val,
                currency=detect_currency(combined_txt, default="EUR"),
                location="Латвия (SS.COM)",
                query_used="RSS books",
                published_at=pub_date,
                image_url=img_url,
                is_book_category=True,
            )
            if off:
                offers.append(off)
        return offers

    async def fetch_offers(self) -> list[BookOffer]:
        url = "https://www.ss.com/ru/entertainment/books/rss/"
        self._record_url(url)
        status, xml_text, _ = await http_client.get_text(
            url, use_jina_html_on_block=False, timeout=20.0
        )
        if status != 200 or not xml_text or "<rss" not in xml_text[:1000].lower():
            self._record_failure(f"RSS HTTP {status} on {url}")
            return []
        try:
            offers = self._parse_rss_xml(xml_text)
            self.last_error = None
            return offers
        except ET.ParseError as exc:
            self._record_failure(f"RSS XML parse error on {url}: {exc}")
            return []


class AbeBooksGroupScraper(BaseBookScraper):
    """Parameterized scraper for AbeBooks.com and ZVAB.com sorted by Most Recently Listed (`sortby=17`)."""

    interval_minutes = 5

    def __init__(self, domain: str, region: str, default_currency: str) -> None:
        super().__init__()
        self.source_name = domain
        self.domain = domain
        self.region = region
        self.default_currency = default_currency

    async def fetch_offers(self) -> list[BookOffer]:
        urls = (
            ("9785170596270", f"https://www.{self.domain}/servlet/SearchResults?isbn=9785170596270&sortby=17"),
            ("9785271240010", f"https://www.{self.domain}/servlet/SearchResults?isbn=9785271240010&sortby=17"),
            ("Коралина Гейман", f"https://www.{self.domain}/servlet/SearchResults?kn={quote('Коралина Гейман')}&sortby=17"),
        )
        offers: list[BookOffer] = []
        any_200 = False

        for q, url in urls:
            self._record_url(url)
            status, html, _ = await http_client.get_text(url, prefer_profile_order=(1, 0))
            if status != 200 or not html or is_waf_challenge_page(html):
                self._record_failure(f"HTTP {status} on {url}")
                continue
            any_200 = True

            soup = BeautifulSoup(html, "lxml")
            for idx, li in enumerate(soup.select("li[id^='product-'], li.result-item, div.result-block")):
                a = li.select_one("a[href*='/bd'], a[href*='/servlet/BookDetailsPL']")
                if not a:
                    continue
                href = str(a.get("href") or "").strip()
                full_url = href if href.startswith("http") else f"https://www.{self.domain}{href}"
                m = re.search(r"/(\d{7,})/bd|bi=(\d+)", href)
                ext_id = (m.group(1) or m.group(2)) if m else f"{self.domain}-{idx}"
                title = " ".join(a.get_text(" ").split())
                ctx = " ".join(li.get_text(" ").split())
                p_el = li.select_one(".item-price, [data-test-id='listing-price']")
                p_txt = p_el.get_text(" ", strip=True) if p_el else ctx

                off = build_classified_offer(
                    title=title,
                    description=ctx,
                    source=self.source_name,
                    region=self.region,
                    url=full_url,
                    external_id=ext_id,
                    raw_price_text=p_txt,
                    currency=detect_currency(p_txt, default=self.default_currency),
                    location=self.region,
                    query_used=q,
                    image_url=extract_card_image_url(li, f"https://www.{self.domain}"),
                    is_book_category=True,
                )
                if off:
                    offers.append(off)

        if any_200:
            self.last_error = None
        return offers


class BooklookerScraper(BaseBookScraper):
    """Booklooker.de (polled once per day via proxy; MyraCloud rate-limits datacenter IPs)."""

    source_name = "booklooker.de"
    region = "EU"
    interval_minutes = 1440  # Once per day

    async def fetch_offers(self) -> list[BookOffer]:
        allowed, skip_reason = settings.should_run_strict_waf()
        if not allowed:
            self._mark_skipped(f"{skip_reason} (MyraCloud)")
            return []
        url = "https://www.booklooker.de/B%C3%BCcher/Angebote/isbn=9785170596270"
        self._record_url(url)
        status, html, _ = await http_client.get_text(url, use_jina_html_on_block=False, use_proxy=True)
        if status != 200 or not html or is_waf_challenge_page(html):
            self._record_failure(f"HTTP {status} / MyraCloud check on {url}")
            return []

        soup = BeautifulSoup(html, "lxml")
        offers: list[BookOffer] = []
        for idx, a in enumerate(soup.select("a[href*='/B%C3%BCcher/'], a[href*='/Bücher/']")):
            href = str(a.get("href") or "")
            if "/id/" not in href:
                continue
            parent = a.find_parent("tr") or a.find_parent("div") or a
            ctx = " ".join(parent.get_text(" ").split())
            title = " ".join(a.get_text(" ").split())
            m = re.search(r"/id/([A-Za-z0-9]+)", href)
            ext_id = m.group(1) if m else f"bl-{idx}"
            full_url = href if href.startswith("http") else f"https://www.booklooker.de{href}"
            off = build_classified_offer(
                title=title,
                description=ctx,
                source=self.source_name,
                region=self.region,
                url=full_url,
                external_id=ext_id,
                raw_price_text=ctx,
                currency="EUR",
                location="Германия",
                query_used="9785170596270",
                image_url=extract_card_image_url(parent, "https://www.booklooker.de"),
                is_book_category=True,
            )
            if off:
                offers.append(off)
        return offers


@dataclass(frozen=True)
class GenericBoardConfig:
    source_name: str
    region: str
    base_url: str
    search_urls: tuple[tuple[str, str], ...]
    link_pattern: str
    default_currency: str
    interval_minutes: int = 15
    is_book_category: bool = False
    requires_strict_waf: bool = False
    require_title_match: bool = False


class GenericLinkBoardScraper(BaseBookScraper):
    """Data-driven HTML link/card scraper for Baltic, Czech, and European marketplaces."""

    def __init__(self, config: GenericBoardConfig) -> None:
        super().__init__()
        self.cfg = config
        self.source_name = config.source_name
        self.region = config.region
        self.interval_minutes = config.interval_minutes

    async def fetch_offers(self) -> list[BookOffer]:
        if self.cfg.requires_strict_waf:
            allowed, skip_reason = settings.should_run_strict_waf()
            if not allowed:
                self._mark_skipped(f"{skip_reason} (Cloudflare)")
                return []
        offers: list[BookOffer] = []
        any_200 = False
        pat = re.compile(self.cfg.link_pattern, re.I)

        for q, url in self.cfg.search_urls:
            self._record_url(url)
            status, html, _ = await http_client.get_text(
                url,
                prefer_profile_order=(1, 0),
                use_proxy=(self.cfg.source_name in ("aukro.cz", "sena.lt")),
            )
            if status != 200 or not html or is_waf_challenge_page(html):
                hint = (
                    " [configure CF_WORKER_PROXY_URL or PROXY_URLS]"
                    if self.cfg.requires_strict_waf and not (settings.proxy_urls or settings.cf_worker_proxy_url)
                    else ""
                )
                self._record_failure(f"HTTP {status} / WAF on {url}{hint}")
                continue
            any_200 = True

            soup = BeautifulSoup(html, "lxml")
            seen_hrefs: set[str] = set()
            for idx, a in enumerate(soup.find_all("a", href=True)):
                href = str(a["href"]).strip()
                if not pat.search(href):
                    continue
                full_url = href if href.startswith("http") else f"{self.cfg.base_url.rstrip('/')}/{href.lstrip('/')}"
                norm_url = full_url.split("?")[0]
                if norm_url in seen_hrefs:
                    continue
                seen_hrefs.add(norm_url)

                title = " ".join(a.get_text(" ").split())
                parent = a.find_parent("article") or a.find_parent("li") or a.find_parent("tr") or a.find_parent("div")
                ctx = " ".join(parent.get_text(" ").split()) if parent else title
                if not title:
                    title = ctx[:100]
                ext_id = re.sub(r"[^a-zA-Z0-9_-]", "", norm_url.rstrip("/")[-42:]) or f"{self.source_name}-{idx}"

                off = build_classified_offer(
                    title=title,
                    description=ctx,
                    source=self.source_name,
                    region=self.region,
                    url=full_url,
                    external_id=ext_id,
                    raw_price_text=ctx,
                    currency=detect_currency(ctx, default=self.cfg.default_currency),
                    location=self.region,
                    query_used=q,
                    image_url=extract_card_image_url(parent, self.cfg.base_url),
                    is_book_category=self.cfg.is_book_category,
                    require_title_match=self.cfg.require_title_match,
                )
                if off:
                    offers.append(off)

        if any_200:
            self.last_error = None
        return offers


EU_GENERIC_BOARD_CONFIGS: tuple[GenericBoardConfig, ...] = (
    GenericBoardConfig(
        source_name="sena.lt",
        region="BALTICS (LT)",
        base_url="https://www.sena.lt",
        search_urls=(
            ("Коралина", f"https://www.sena.lt/paieska?search={quote('Коралина')}"),
            ("Gaiman", "https://www.sena.lt/paieska?search=Gaiman"),
        ),
        link_pattern=r"/[a-z0-9_-]+/[a-z0-9_-]+/\d+$",
        default_currency="EUR",
        interval_minutes=1440,  # Once per day
        is_book_category=True,
        requires_strict_waf=True,
        require_title_match=True,
    ),
    GenericBoardConfig(
        source_name="skelbiu.lt",
        region="BALTICS (LT)",
        base_url="https://www.skelbiu.lt",
        search_urls=(
            ("Коралина", f"https://www.skelbiu.lt/skelbimai/?keywords={quote('Коралина')}&orderBy=1"),
        ),
        link_pattern=r"/skelbimai/.*-\d+\.html",
        default_currency="EUR",
        interval_minutes=15,
        requires_strict_waf=True,
    ),
    GenericBoardConfig(
        source_name="aukro.cz",
        region="EU (CZ)",
        base_url="https://aukro.cz",
        search_urls=(
            ("Коралина", f"https://aukro.cz/vysledky-vyhledavani?text={quote('Коралина')}&sort=startingTime:DESC"),
        ),
        link_pattern=r"-\d{8,}$",
        default_currency="CZK",
        interval_minutes=1440,  # Once per day
        requires_strict_waf=True,
    ),
    GenericBoardConfig(
        source_name="trhknih.cz",
        region="EU (CZ)",
        base_url="https://www.trhknih.cz",
        search_urls=(
            ("Коралина", f"https://www.trhknih.cz/hledat?q={quote('Коралина')}"),
            ("Gaiman", "https://www.trhknih.cz/hledat?q=Gaiman"),
        ),
        link_pattern=r"/kniha/",
        default_currency="CZK",
        interval_minutes=5,
        is_book_category=True,
        require_title_match=True,
    ),
    GenericBoardConfig(
        source_name="bazos.cz",
        region="EU (CZ)",
        base_url="https://knihy.bazos.cz",
        search_urls=(
            ("Коралина", f"https://knihy.bazos.cz/?hledat={quote('Коралина')}"),
        ),
        link_pattern=r"/inzerat/\d+/",
        default_currency="CZK",
        interval_minutes=5,
        is_book_category=True,
    ),
    GenericBoardConfig(
        source_name="willhaben.at",
        region="EU (AT)",
        base_url="https://www.willhaben.at",
        search_urls=(
            ("Коралина", f"https://www.willhaben.at/iad/kaufen-und-verkaufen/marktplatz?keyword={quote('Коралина')}&sort=1"),
            ("Koralina", "https://www.willhaben.at/iad/kaufen-und-verkaufen/marktplatz?keyword=Koralina&sort=1"),
        ),
        link_pattern=r"/iad/kaufen-und-verkaufen/d/",
        default_currency="EUR",
        interval_minutes=5,
    ),
    GenericBoardConfig(
        source_name="ricardo.ch",
        region="EU (CH)",
        base_url="https://www.ricardo.ch",
        search_urls=(
            ("Коралина", f"https://www.ricardo.ch/de/s/{quote('Коралина')}/?sort=newest"),
        ),
        link_pattern=r"/de/a/.*-\d+/?$",
        default_currency="CHF",
        interval_minutes=5,
    ),
    GenericBoardConfig(
        source_name="marktplaats.nl",
        region="EU (NL)",
        base_url="https://www.marktplaats.nl",
        search_urls=(
            ("Коралина", f"https://www.marktplaats.nl/q/{quote('Коралина')}/?sortBy=SORT_INDEX&sortOrder=DECREASING"),
        ),
        link_pattern=r"/v/.+/m\d+|/v/.+/a\d+",
        default_currency="EUR",
        interval_minutes=5,
    ),
    GenericBoardConfig(
        source_name="tradera.com",
        region="EU (SE)",
        base_url="https://www.tradera.com",
        search_urls=(
            ("Коралина", f"https://www.tradera.com/search?q={quote('Коралина')}&sortBy=AddedOn"),
        ),
        link_pattern=r"/item/\d+/\d+/",
        default_currency="SEK",
        interval_minutes=5,
    ),
    GenericBoardConfig(
        source_name="medimops.de",
        region="EU (DE)",
        base_url="https://www.medimops.de",
        search_urls=(
            ("9785170596270", "https://www.medimops.de/produkte-C0/?fcIsSearch=1&searchparam=9785170596270"),
        ),
        link_pattern=r"-M0\d+\.html",
        default_currency="EUR",
        interval_minutes=30,
        is_book_category=True,
        requires_strict_waf=True,
        require_title_match=True,
    ),
)
