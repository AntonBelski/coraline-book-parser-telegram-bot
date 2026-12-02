from __future__ import annotations

import re
from urllib.parse import quote
from bs4 import BeautifulSoup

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


class KufarScraper(BaseBookScraper):
    """Kufar.by JSON Search API v2 (catches both Books 4040 and Toys+Books 12090)."""

    source_name = "kufar.by"
    region = "BY"
    interval_minutes = 5

    async def fetch_offers(self) -> list[BookOffer]:
        queries = ("Коралина", "978-5-17-059627-0")
        offers: list[BookOffer] = []
        any_200 = False

        for q in queries:
            api_url = (
                "https://api.kufar.by/search-api/v2/search/rendered-paginated"
                f"?lang=ru&query={quote(q)}&size=30&sort=lst.d"
            )
            self._record_url(api_url)
            status, payload = await http_client.get_json(api_url)
            if status != 200 or not isinstance(payload, dict):
                self._record_failure(f"HTTP {status} on {api_url}")
                continue
            any_200 = True

            for ad in payload.get("ads") or []:
                ad_id = str(ad.get("ad_id") or "")
                title = str(ad.get("subject") or "").strip()
                body = str(ad.get("body_short") or ad.get("body") or "").strip()
                link = str(ad.get("ad_link") or f"https://www.kufar.by/item/{ad_id}")
                if not ad_id or not title:
                    continue

                params = ad.get("ad_parameters") or []
                cat_val = None
                loc_parts: list[str] = []
                cond = "Б/у"
                for p in params:
                    pname = p.get("p")
                    if pname == "category":
                        cat_val = p.get("v")
                    elif pname in ("region", "area") and p.get("vl"):
                        loc_parts.append(str(p.get("vl")))
                    elif pname == "condition" and p.get("vl"):
                        cond = str(p.get("vl"))

                # Keep Books & Toys+Books or listings where no category excludes books
                is_book_cat = cat_val in (4040, 12090, None)
                if cat_val is not None and cat_val not in (4040, 12090):
                    # Skip unrelated categories like clothing (8080) unless exact ISBN
                    is_book_cat = False

                raw_byn = ad.get("price_byn")
                price_byn = round(float(raw_byn) / 100.0, 2) if raw_byn and float(raw_byn) > 0 else None

                img_url = None
                imgs = ad.get("images") or []
                if imgs and isinstance(imgs[0], dict):
                    ipath = str(imgs[0].get("path") or "").lstrip("/")
                    if ipath:
                        if imgs[0].get("yams_storage"):
                            img_url = f"https://yams.kufar.by/api/v1/kufar-ads/images/{ipath[:2]}/{ipath}.jpg?rule=gallery"
                        else:
                            img_url = f"https://rms.kufar.by/v1/gallery/{ipath}"

                off = build_classified_offer(
                    title=title,
                    description=body,
                    source=self.source_name,
                    region=self.region,
                    url=link,
                    external_id=ad_id,
                    price_amount=price_byn,
                    currency="BYN",
                    location=", ".join(loc_parts) if loc_parts else "Беларусь",
                    condition=cond,
                    query_used=q,
                    published_at=ad.get("list_time"),
                    image_url=img_url,
                    is_book_category=is_book_cat,
                )
                if off:
                    offers.append(off)

        if any_200:
            self.last_error = None
        return offers


class AyByScraper(BaseBookScraper):
    """Ay.by Belarus auction & antiquarian book marketplace."""

    source_name = "ay.by"
    region = "BY"
    interval_minutes = 5

    async def fetch_offers(self) -> list[BookOffer]:
        queries = ("Коралина", "978-5-17-059627-0")
        offers: list[BookOffer] = []
        any_200 = False

        for q in queries:
            url = f"https://ay.by/sch/?kwd={quote(q)}&sort=create_date&order=desc"
            self._record_url(url)
            status, html, _ = await http_client.get_text(url)
            if status != 200 or not html or is_waf_challenge_page(html):
                self._record_failure(f"HTTP {status} / WAF on {url}")
                continue
            any_200 = True

            soup = BeautifulSoup(html, "lxml")
            cards = soup.select("li.item-type-card, .item-type-card, [data-lot-id]")
            for idx, card in enumerate(cards):
                a = card.select_one("a[href*='/lot/']")
                if not a:
                    continue
                href = str(a.get("href") or "").strip()
                title = " ".join(a.get_text(" ").split())
                full_text = " ".join(card.get_text(" ").split())
                if not href or not title:
                    continue
                m = re.search(r"-(\d+)\.html", href)
                ext_id = m.group(1) if m else f"ay-{idx}"
                price = parse_price_number(full_text)
                off = build_classified_offer(
                    title=title,
                    description=full_text,
                    source=self.source_name,
                    region=self.region,
                    url=href if href.startswith("http") else f"https://ay.by{href}",
                    external_id=ext_id,
                    raw_price_text=full_text,
                    price_amount=price,
                    currency="BYN",
                    location="Беларусь",
                    query_used=q,
                    image_url=extract_card_image_url(card, "https://ay.by"),
                    is_book_category=True,
                )
                if off:
                    offers.append(off)

        if any_200:
            self.last_error = None
        return offers


class OnlinerBaraholkaScraper(BaseBookScraper):
    """Onliner.by forum flea market (baraholka.onliner.by) sorted by newest."""

    source_name = "baraholka.onliner.by"
    region = "BY"
    interval_minutes = 5

    async def fetch_offers(self) -> list[BookOffer]:
        url = f"https://baraholka.onliner.by/search.php?q={quote('Коралина')}&by=date&sort=desc"
        self._record_url(url)
        status, html, _ = await http_client.get_text(url)
        if status != 200 or not html or is_waf_challenge_page(html):
            self._record_failure(f"HTTP {status} on {url}")
            return []

        soup = BeautifulSoup(html, "lxml")
        offers: list[BookOffer] = []
        for idx, a in enumerate(soup.select("a[href*='viewtopic.php']")):
            href = str(a.get("href") or "").strip()
            title = " ".join(a.get_text(" ").split())
            if not title or not href:
                continue
            full_url = href if href.startswith("http") else f"https://baraholka.onliner.by/{href.lstrip('/')}"
            m = re.search(r"t=(\d+)", href)
            ext_id = m.group(1) if m else f"onliner-{idx}"
            parent = a.find_parent("tr") or a.find_parent("li") or a.find_parent("div")
            ctx = " ".join(parent.get_text(" ").split()) if parent else title
            curr = detect_currency(ctx, default="BYN")
            off = build_classified_offer(
                title=title,
                description=ctx,
                source=self.source_name,
                region=self.region,
                url=full_url,
                external_id=ext_id,
                raw_price_text=ctx,
                currency=curr,
                location="Беларусь (Onliner)",
                query_used="Коралина",
                image_url=extract_card_image_url(parent, "https://baraholka.onliner.by"),
            )
            if off:
                offers.append(off)
        return offers
