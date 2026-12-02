from __future__ import annotations

import base64
import re
import time
from urllib.parse import quote
from bs4 import BeautifulSoup
import httpx

from book_bot.config import settings
from book_bot.models import BookOffer
from book_bot.scrapers.base import (
    BaseBookScraper,
    build_classified_offer,
    extract_card_image_url,
    is_waf_challenge_page,
    parse_price_number,
)
from book_bot.services.http_client import http_client


class AllegroLokalnieBooksScraper(BaseBookScraper):
    """Allegro Lokalnie Poland private listings sorted by newest (`startingTime-desc`)."""

    source_name = "allegrolokalnie.pl"
    region = "PL"
    interval_minutes = 5

    async def fetch_offers(self) -> list[BookOffer]:
        queries = ("Коралина", "Koralina Gaiman", "9785170596270")
        offers: list[BookOffer] = []
        any_200 = False

        for q in queries:
            url = f"https://allegrolokalnie.pl/oferty/q/{quote(q)}?sort=startingTime-desc&page=1"
            self._record_url(url)
            status, html, _ = await http_client.get_text(url)
            if status != 200 or not html or is_waf_challenge_page(html):
                self._record_failure(f"HTTP {status} on {url}")
                continue
            any_200 = True

            soup = BeautifulSoup(html, "lxml")
            cards = soup.select("article, a.mlc-card, .mlc-itembox, [data-testid='offer-card']")
            for idx, card in enumerate(cards):
                text = card.get_text(" ", strip=True)
                title_el = card.select_one("h2, h3, .mlc-itembox__title")
                title = title_el.get_text(" ", strip=True) if title_el else text[:120]

                href = card.get("href")
                if not href:
                    a_tag = card.select_one("a[href]")
                    href = a_tag.get("href") if a_tag else None
                if not href:
                    continue
                href_str = str(href).strip()
                full_url = href_str if href_str.startswith("http") else f"https://allegrolokalnie.pl{href_str}"
                clean_href = href_str.split("?")[0].split("#")[0].rstrip("/")
                ext_id = re.sub(r"[^a-zA-Z0-9_-]", "", clean_href[-40:]) or f"alok-{idx}"

                price_el = card.select_one(".ml-offer-price__dollars, .mlc-itembox__price, [itemprop='price']")
                price_val = parse_price_number(price_el.get_text(" ", strip=True)) if price_el else None
                if price_val is None:
                    m = re.search(r"(\d[\d\s]*[,.]?\d*)\s*z[łl]", text, flags=re.I)
                    price_val = parse_price_number(m.group(1)) if m else None

                off = build_classified_offer(
                    title=title,
                    description=text,
                    source=self.source_name,
                    region=self.region,
                    url=full_url,
                    external_id=ext_id,
                    price_amount=price_val,
                    currency="PLN",
                    location="Польша",
                    query_used=q,
                    image_url=extract_card_image_url(card, "https://allegrolokalnie.pl"),
                    is_book_category=False,
                )
                if off:
                    offers.append(off)

        if any_200:
            self.last_error = None
        return offers


class AllegroApiBooksScraper(BaseBookScraper):
    """Official Allegro.pl OAuth2 REST API scraper (active when ALLEGRO_CLIENT_ID/SECRET are set)."""

    source_name = "allegro.pl"
    region = "PL"
    interval_minutes = 5

    def __init__(self) -> None:
        super().__init__()
        self._token: str | None = None
        self._token_expires_at: float = 0.0

    async def _get_token(self) -> str | None:
        if not settings.allegro_client_id or not settings.allegro_client_secret:
            return None
        if self._token and time.time() < self._token_expires_at - 60:
            return self._token
        creds = f"{settings.allegro_client_id}:{settings.allegro_client_secret}".encode()
        b64 = base64.b64encode(creds).decode()
        async with httpx.AsyncClient(timeout=12.0) as client:
            resp = await client.post(
                "https://allegro.pl/auth/oauth/token?grant_type=client_credentials",
                headers={"Authorization": f"Basic {b64}"},
            )
            if resp.status_code == 200:
                data = resp.json()
                self._token = data.get("access_token")
                self._token_expires_at = time.time() + int(data.get("expires_in", 3600))
                return self._token
        return None

    async def fetch_offers(self) -> list[BookOffer]:
        token = await self._get_token()
        if not token:
            self._mark_skipped("ALLEGRO_CLIENT_ID/SECRET not configured")
            return []

        queries = ("Коралина", "Koralina Gaiman", "9785170596270")
        offers: list[BookOffer] = []
        any_200 = False
        async with httpx.AsyncClient(timeout=15.0) as client:
            for q in queries:
                url = f"https://api.allegro.pl/offers/listing?phrase={quote(q)}&sort=-startTime&limit=40"
                self._record_url(url)
                resp = await client.get(
                    url,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/vnd.allegro.public.v1+json",
                    },
                )
                if resp.status_code != 200:
                    self._record_failure(f"HTTP {resp.status_code} on {url}")
                    continue
                any_200 = True
                data = resp.json()
                items = (data.get("items") or {}).get("regular") or []
                for it in items:
                    item_id = str(it.get("id") or "")
                    title = str(it.get("name") or "").strip()
                    price_info = (it.get("sellingMode") or {}).get("price") or {}
                    price_val = parse_price_number(str(price_info.get("amount") or ""))
                    curr = str(price_info.get("currency") or "PLN")
                    imgs = it.get("images") or []
                    img_url = str(imgs[0].get("url") or "") if imgs and isinstance(imgs[0], dict) else None
                    off = build_classified_offer(
                        title=title,
                        description=title,
                        source=self.source_name,
                        region=self.region,
                        url=f"https://allegro.pl/oferta/{item_id}",
                        external_id=item_id,
                        price_amount=price_val,
                        currency=curr,
                        location="Польша",
                        query_used=q,
                        image_url=img_url,
                    )
                    if off:
                        offers.append(off)
        if any_200:
            self.last_error = None
        return offers
