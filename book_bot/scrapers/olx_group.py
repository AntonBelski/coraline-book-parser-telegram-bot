from __future__ import annotations

from typing import Optional
from urllib.parse import quote

from book_bot.models import BookOffer
from book_bot.scrapers.base import BaseBookScraper, build_classified_offer
from book_bot.services.http_client import http_client


class OlxBooksScraper(BaseBookScraper):
    """Parameterized OLX v1 JSON API scraper for olx.pl, olx.kz, and olx.ua."""

    interval_minutes = 5

    def __init__(
        self,
        domain: str,
        region: str,
        queries: tuple[str, ...],
        default_currency: str,
        category_id: Optional[int] = None,
    ) -> None:
        super().__init__()
        self.source_name = domain
        self.domain = domain
        self.region = region
        self.queries = queries
        self.default_currency = default_currency
        self.category_id = category_id

    async def fetch_offers(self) -> list[BookOffer]:
        offers: list[BookOffer] = []
        any_200 = False
        cat_part = f"&category_id={self.category_id}" if self.category_id else ""

        for q in self.queries:
            api_url = (
                f"https://www.{self.domain}/api/v1/offers/"
                f"?offset=0&limit=40{cat_part}&query={quote(q)}&sort_by=created_at%3Adesc"
            )
            self._record_url(api_url)
            status, payload = await http_client.get_json(api_url)
            if status != 200 or not isinstance(payload, dict):
                self._record_failure(f"HTTP {status} on {api_url}")
                continue
            any_200 = True

            for item in payload.get("data") or []:
                item_id = str(item.get("id") or "")
                title = str(item.get("title") or "").strip()
                desc = str(item.get("description") or "").strip()
                item_url = str(item.get("url") or "").strip()
                if not item_id or not title or not item_url:
                    continue

                price_val: Optional[float] = None
                currency = self.default_currency
                cond = "Used"
                for param in item.get("params") or []:
                    if param.get("key") == "price":
                        val = param.get("value") or {}
                        if isinstance(val, dict) and val.get("value"):
                            try:
                                price_val = float(val["value"])
                            except (TypeError, ValueError):
                                pass
                            if val.get("currency"):
                                currency = str(val["currency"]).upper()
                    elif param.get("key") == "state":
                        val = param.get("value") or {}
                        if isinstance(val, dict) and val.get("label"):
                            cond = str(val["label"])

                loc_obj = item.get("location") or {}
                city = (loc_obj.get("city") or {}).get("name")
                region_name = (loc_obj.get("region") or {}).get("name")
                loc_str = ", ".join(x for x in (city, region_name) if x)

                img_url = None
                photos = item.get("photos") or []
                if photos and isinstance(photos[0], dict):
                    ph = photos[0]
                    raw_link = str(ph.get("link") or "").strip()
                    if raw_link:
                        w = str(ph.get("width") or 800)
                        h = str(ph.get("height") or 800)
                        img_url = raw_link.replace("{width}", w).replace("{height}", h)

                off = build_classified_offer(
                    title=title,
                    description=desc,
                    source=self.source_name,
                    region=self.region,
                    url=item_url,
                    external_id=item_id,
                    price_amount=price_val,
                    currency=currency,
                    location=loc_str or self.region,
                    condition=cond,
                    query_used=q,
                    published_at=item.get("created_time"),
                    image_url=img_url,
                    is_book_category=bool(self.category_id),
                )
                if off:
                    offers.append(off)

        if any_200:
            self.last_error = None
        return offers
