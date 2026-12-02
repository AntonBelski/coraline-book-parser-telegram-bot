from __future__ import annotations

import asyncio
import re
from urllib.parse import quote
from bs4 import BeautifulSoup

from book_bot.models import BookOffer
from book_bot.scrapers.base import (
    BaseBookScraper,
    build_classified_offer,
    detect_currency,
    extract_card_image_url,
    parse_price_number,
)
from book_bot.services.http_client import http_client


class VintedBooksScraper(BaseBookScraper):
    """
    Parameterized Vinted catalog scraper.
    - vinted.pl covers CEE pool (PL + LT + CZ + SK + HU + RO + SE + DK + FI)
    - vinted.de covers Western/Southern EU (DE + AT + FR + NL + IT + ES + BE + PT)
    - vinted.co.uk covers UK
    """

    interval_minutes = 5

    def __init__(
        self,
        domain: str,
        region: str,
        default_currency: str,
        queries: tuple[str, ...],
    ) -> None:
        super().__init__()
        self.source_name = domain
        self.domain = domain
        self.region = region
        self.default_currency = default_currency
        self.queries = queries

    async def fetch_offers(self) -> list[BookOffer]:
        offers: list[BookOffer] = []
        seen_ids: set[str] = set()
        any_ok = False
        last_status = 0

        for q in self.queries:
            catalog_url = (
                f"https://www.{self.domain}/catalog"
                f"?search_text={quote(q)}&order=newest_first"
            )
            self._record_url(catalog_url)
            status, html, _ = await http_client.get_text(
                catalog_url,
                use_jina_html_on_block=False,
                timeout=20.0,
            )
            if status in (429, 503):
                await asyncio.sleep(3.5)
                status, html, _ = await http_client.get_text(
                    catalog_url,
                    use_jina_html_on_block=False,
                    use_cache=False,
                    timeout=20.0,
                )
            last_status = status

            if status == 200 and html and "vinted" in html.lower() and "cf-challenge" not in html.lower():
                any_ok = True
                soup = BeautifulSoup(html, "lxml")
                for a_tag in soup.select("a[href*='/items/']"):
                    href = str(a_tag.get("href") or "").strip()
                    meta = str(a_tag.get("title") or "").strip()
                    if not meta:
                        meta = " ".join(a_tag.get_text(" ").split())
                    if not href or not meta:
                        continue
                    parent_card = (
                        a_tag.find_parent("div", class_=re.compile(r"box|item|grid|feed", re.I))
                        or a_tag.parent
                    )
                    img_url = extract_card_image_url(parent_card, base_url=f"https://www.{self.domain}")
                    off = self._parse_vinted_item(href, meta, q, seen_ids, image_url=img_url)
                    if off:
                        offers.append(off)
            else:
                # Edge reader fallback (like lego-cheapest-sets-parser-telegram-bot)
                edge_url = f"https://r.jina.ai/{catalog_url}"
                e_st, md_text, _ = await http_client.get_text(
                    edge_url,
                    use_cf_worker_on_block=False,
                    use_jina_html_on_block=False,
                    timeout=22.0,
                )
                if e_st == 200 and md_text and "vinted" in md_text.lower():
                    any_ok = True
                    pat = re.compile(
                        rf'\[([^\]]*)\]\((https://www\.{re.escape(self.domain)}/items/(\d+)[^\s)"]*)(?:\s+"([^"]+)")?\)'
                    )
                    for m in pat.finditer(md_text):
                        text_lbl, item_url, _, title_attr = m.group(1), m.group(2), m.group(3), m.group(4)
                        meta = title_attr or text_lbl
                        off = self._parse_vinted_item(item_url, meta, q, seen_ids)
                        if off:
                            offers.append(off)
                else:
                    last_status = e_st or last_status

        if any_ok:
            self.last_error = None
        else:
            self._record_failure(f"HTTP {last_status} on {self.domain}")
        return offers

    def _parse_vinted_item(
        self,
        href: str,
        meta_text: str,
        query_used: str,
        seen_ids: set[str],
        image_url: str | None = None,
    ) -> BookOffer | None:
        clean_url = href.split("?")[0]
        if not clean_url.startswith("http"):
            clean_url = f"https://www.{self.domain}{clean_url}"
        m = re.search(r"/items/(\d+)", clean_url)
        if not m:
            return None
        ext_id = m.group(1)
        if ext_id in seen_ids:
            return None
        seen_ids.add(ext_id)

        cleaned_meta = meta_text.lstrip(",. ").strip()
        title_part = (
            cleaned_meta.split(", Marka:")[0]
            .split(", Brand:")[0]
            .split(", Marke:")[0]
            .split(", Stan:")[0]
            .split(", Condition:")[0]
            .split(", Zustand:")[0]
            .strip()
        )
        curr = detect_currency(cleaned_meta, default=self.default_currency)
        prices = re.findall(
            r"(\d[\d\s]*[,.]\d{2})\s*(?:z[łl]|zł|€|EUR|£|GBP|Kč|CZK)",
            cleaned_meta,
            flags=re.I,
        )
        price_val = parse_price_number(prices[-1]) if prices else parse_price_number(cleaned_meta)

        return build_classified_offer(
            title=title_part or cleaned_meta[:100],
            description=cleaned_meta,
            source=self.source_name,
            region=self.region,
            url=clean_url,
            external_id=ext_id,
            price_amount=price_val,
            currency=curr,
            location=self.region,
            query_used=query_used,
            image_url=image_url,
            is_book_category=True,
        )
