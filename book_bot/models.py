from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import quote, urlsplit, urlunsplit


TARGET_ISBNS: tuple[str, ...] = ("978-5-17-059627-0", "978-5-271-24001-0")
TARGET_ISBN_DIGITS: tuple[str, ...] = ("9785170596270", "9785271240010")


def sanitize_url_for_telegram(url: str) -> str:
    """Ensure a URL is RFC-3986 safe for Telegram HTML <a href="..."> tags."""
    raw = (url or "").strip()
    if not raw.startswith(("http://", "https://")):
        return raw
    try:
        parts = urlsplit(raw)
        safe_path = quote(parts.path, safe="/:@!$&'()*+,;=-._~%")
        safe_query = quote(parts.query, safe="?=&/:@!$'()*+,;-._~%")
        safe_fragment = quote(parts.fragment, safe="?=&/:@!$'()*+,;-._~%")
        return urlunsplit((parts.scheme, parts.netloc, safe_path, safe_query, safe_fragment))
    except Exception:
        return (
            raw.replace(" ", "%20")
            .replace('"', "%22")
            .replace("{", "%7B")
            .replace("}", "%7D")
        )


def format_source_label(source: Optional[str]) -> str:
    """Return a clean human-readable source name without turning domains into Telegram auto-links."""
    raw = (source or "").strip()
    if not raw:
        return "Store"
    return raw.replace(".", "·")


@dataclass
class BookOffer:
    title: str
    source: str
    region: str
    url: str
    external_id: str
    match_level: str  # EXACT_ISBN | EDITION_HINT | CANDIDATE | TYPO_CANDIDATE
    match_reason: str
    item_price_original: Optional[float] = None
    currency_original: str = "PLN"
    item_price_pln: Optional[float] = None
    previous_price_pln: Optional[float] = None
    location: Optional[str] = None
    seller_name: Optional[str] = None
    condition: str = "Used / Unknown"
    description: str = ""
    query_used: str = ""
    published_at: Optional[str] = None
    observed_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def fingerprint(self) -> str:
        raw = f"{self.source}|{self.external_id}|{self.url.split('?')[0]}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    @property
    def formatted_price(self) -> str:
        if self.item_price_original is None or self.item_price_original <= 0:
            return "Цена не указана"
        orig = f"{self.item_price_original:.2f} {self.currency_original}"
        if self.item_price_pln and self.currency_original.upper() != "PLN":
            return f"{orig} (~{self.item_price_pln:.2f} PLN)"
        return orig

    def format_log_item_line(self) -> str:
        loc = f" | {self.location}" if self.location else ""
        return (
            f"[{self.match_level}] {self.title[:90]} | {self.formatted_price}{loc} "
            f"| q={self.query_used or '-'} | {self.url}"
        )


@dataclass
class ScraperSiteReport:
    source: str
    region: str
    interval_minutes: int
    urls_scraped: list[str]
    success: bool
    offers: list[BookOffer]
    error_message: Optional[str] = None
    skipped: bool = False
    skip_reason: Optional[str] = None
    duration_sec: float = 0.0
