from __future__ import annotations

import re
import time
from abc import ABC, abstractmethod
from typing import Any, Optional

from book_bot.book_spec import score_book_probability
from book_bot.models import BookOffer, ScraperSiteReport
from book_bot.services.currency import currency_converter

WAF_CHALLENGE_MARKERS: tuple[str, ...] = (
    "<title>just a moment...</title>",
    "attention required! | cloudflare",
    "ddos-guard",
    "доступ ограничен",
    "проверка безопасности",
    "подтвердите, что вы не робот",
    "antibot challenge page",
    "kurzer check",
    "verify your browser",
    "robot or human",
)


def is_waf_challenge_page(html: str) -> bool:
    head = (html or "")[:16000].lower()
    return any(marker in head for marker in WAF_CHALLENGE_MARKERS)


def parse_price_number(raw: str) -> Optional[float]:
    if not raw:
        return None
    cleaned = raw.replace("\xa0", " ").replace("\u202f", " ")
    match = re.search(
        r"(\d{1,3}(?:[ ,.]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)",
        cleaned,
    )
    if not match:
        return None
    token = match.group(1).replace(" ", "")
    if "," in token and "." in token:
        if token.rfind(".") > token.rfind(","):
            token = token.replace(",", "")
        else:
            token = token.replace(".", "").replace(",", ".")
    elif "," in token:
        parts = token.split(",")
        if len(parts[-1]) == 3 and len(parts) >= 2:
            token = "".join(parts)
        else:
            token = token.replace(",", ".")
    elif "." in token:
        parts = token.split(".")
        if len(parts[-1]) == 3 and len(parts) >= 2:
            token = "".join(parts)
    try:
        val = float(token)
        return val if val > 0 else None
    except ValueError:
        return None


def detect_currency(raw: str, default: str = "PLN") -> str:
    text = (raw or "").upper()
    if "БЕЛ" in text or "BYN" in text or "Б.Р." in text:
        return "BYN"
    if "₽" in text or "РУБ" in text or "RUB" in text:
        return "RUB"
    if "ГРН" in text or "UAH" in text:
        return "UAH"
    if "ТГ" in text or "KZT" in text:
        return "KZT"
    if "EUR" in text or "€" in text:
        return "EUR"
    if "USD" in text or "$" in text:
        return "USD"
    if "GBP" in text or "£" in text:
        return "GBP"
    if "CZK" in text or "KČ" in text:
        return "CZK"
    if "KR" in text or "SEK" in text:
        return "SEK"
    if "CHF" in text:
        return "CHF"
    if "PLN" in text or "ZŁ" in text or "ZL" in text:
        return "PLN"
    return default


def deduplicate_offers(offers: list[BookOffer]) -> list[BookOffer]:
    priority = {"EXACT_ISBN": 1, "EDITION_HINT": 2, "CANDIDATE": 3, "TYPO_CANDIDATE": 4}
    by_key: dict[tuple[str, str], BookOffer] = {}
    for off in offers:
        k = (off.source, off.external_id)
        if k not in by_key:
            by_key[k] = off
            continue
        existing = by_key[k]
        if priority.get(off.match_level, 9) < priority.get(existing.match_level, 9):
            by_key[k] = off
    return list(by_key.values())


_IMAGE_SKIP_MARKERS: tuple[str, ...] = (
    "data:",
    ".svg",
    "placeholder",
    "no-image",
    "no_image",
    "noimage",
    "default-avatar",
    "avatar",
    "sprite",
    "1x1",
    "spacer",
    "blank.gif",
)


def normalize_image_url(raw: Optional[str], base_url: str = "") -> Optional[str]:
    """Normalize relative/protocol-relative listing photo URLs and filter placeholders."""
    val = (raw or "").strip()
    if not val:
        return None
    low = val.lower()
    if any(marker in low for marker in _IMAGE_SKIP_MARKERS):
        return None
    if val.startswith("//"):
        val = f"https:{val}"
    elif val.startswith("/") and base_url:
        val = f"{base_url.rstrip('/')}{val}"
    elif not val.startswith(("http://", "https://")) and base_url:
        val = f"{base_url.rstrip('/')}/{val.lstrip('/')}"
    if not val.startswith(("http://", "https://")):
        return None
    return val


def extract_card_image_url(node: Any, base_url: str = "") -> Optional[str]:
    """Extract the first non-placeholder image URL from a BeautifulSoup card/element."""
    if node is None:
        return None
    for img in node.select("img"):
        for attr in ("data-src", "data-original", "data-lazy-src", "src", "data-srcset", "srcset"):
            raw = img.get(attr)
            if not raw:
                continue
            cand = str(raw).split(",")[0].strip().split()[0].strip()
            norm = normalize_image_url(cand, base_url=base_url)
            if norm:
                return norm
    for src_el in node.select("source[srcset]"):
        cand = str(src_el.get("srcset") or "").split(",")[0].strip().split()[0].strip()
        norm = normalize_image_url(cand, base_url=base_url)
        if norm:
            return norm
    return None


def build_classified_offer(
    *,
    title: str,
    description: str,
    source: str,
    region: str,
    url: str,
    external_id: str,
    raw_price_text: str = "",
    price_amount: Optional[float] = None,
    currency: str = "PLN",
    location: Optional[str] = None,
    seller_name: Optional[str] = None,
    condition: str = "Used / Unknown",
    query_used: str = "",
    published_at: Optional[str] = None,
    image_url: Optional[str] = None,
    is_book_category: bool = False,
    allow_karolina_typo: bool = False,
    require_title_match: bool = False,
) -> Optional[BookOffer]:
    prob = score_book_probability(
        title=title,
        description=description,
        query_used=query_used,
        is_book_category=is_book_category,
        allow_karolina_typo=allow_karolina_typo,
        require_title_match=require_title_match,
    )
    if not prob.accepted:
        return None

    amt = price_amount if price_amount is not None else parse_price_number(raw_price_text)
    curr = currency or detect_currency(raw_price_text, default="PLN")
    pln_price = currency_converter.to_pln_sync(amt, curr) if amt else None

    return BookOffer(
        title=" ".join((title or "").split())[:140],
        source=source,
        region=region,
        url=url,
        external_id=str(external_id),
        match_level=prob.match_level,
        match_reason=prob.reason,
        item_price_original=amt,
        currency_original=curr,
        item_price_pln=pln_price,
        location=location,
        seller_name=seller_name,
        condition=condition,
        description=" ".join((description or "").split())[:250],
        query_used=query_used,
        published_at=published_at,
        image_url=normalize_image_url(image_url),
        probability_level=prob.level,
        probability_label_ru=prob.label_ru,
        probability_score=prob.score,
        positive_signals=list(prob.positive_signals),
        negative_signals=list(prob.negative_signals),
    )


class BaseBookScraper(ABC):
    """Base class for all book marketplace scrapers with per-site cadence."""

    source_name: str = "unknown"
    region: str = "OTHER"
    interval_minutes: int = 15

    def __init__(self) -> None:
        self.last_urls_scraped: list[str] = []
        self.last_error: Optional[str] = None
        self.last_skip_reason: Optional[str] = None

    def _reset_run_trace(self) -> None:
        self.last_urls_scraped = []
        self.last_error = None
        self.last_skip_reason = None

    def _record_url(self, url: str) -> None:
        if url and url not in self.last_urls_scraped:
            self.last_urls_scraped.append(url)

    def _record_failure(self, msg: str) -> None:
        if not self.last_error:
            self.last_error = msg
        elif msg not in self.last_error:
            self.last_error = f"{self.last_error}; {msg}"

    def _mark_skipped(self, reason: str) -> None:
        self.last_skip_reason = reason

    @abstractmethod
    async def fetch_offers(self) -> list[BookOffer]:
        raise NotImplementedError

    async def scrape_with_report(self) -> ScraperSiteReport:
        self._reset_run_trace()
        started = time.monotonic()
        try:
            offers = await self.fetch_offers()
            elapsed = round(time.monotonic() - started, 2)
            if self.last_skip_reason:
                return ScraperSiteReport(
                    source=self.source_name,
                    region=self.region,
                    interval_minutes=self.interval_minutes,
                    urls_scraped=list(self.last_urls_scraped),
                    success=True,
                    offers=[],
                    skipped=True,
                    skip_reason=self.last_skip_reason,
                    duration_sec=elapsed,
                )
            deduped = deduplicate_offers(offers)
            success = self.last_error is None
            return ScraperSiteReport(
                source=self.source_name,
                region=self.region,
                interval_minutes=self.interval_minutes,
                urls_scraped=list(self.last_urls_scraped),
                success=success,
                offers=deduped,
                error_message=self.last_error,
                duration_sec=elapsed,
            )
        except Exception as exc:
            elapsed = round(time.monotonic() - started, 2)
            return ScraperSiteReport(
                source=self.source_name,
                region=self.region,
                interval_minutes=self.interval_minutes,
                urls_scraped=list(self.last_urls_scraped),
                success=False,
                offers=[],
                error_message=str(exc)[:250],
                duration_sec=elapsed,
            )
