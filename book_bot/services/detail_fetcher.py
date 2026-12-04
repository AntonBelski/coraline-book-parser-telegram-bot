from __future__ import annotations

import asyncio
import logging
import re
from typing import Optional
from urllib.parse import urlsplit
from bs4 import BeautifulSoup

from book_bot.book_spec import score_book_probability
from book_bot.models import BookOffer
from book_bot.scrapers.base import is_waf_challenge_page, normalize_image_url
from book_bot.services.http_client import http_client

logger = logging.getLogger(__name__)


def _clean_text(raw: str, max_len: int = 1800) -> str:
    return " ".join((raw or "").split())[:max_len]


def _extract_html_detail_text(html: str, source: str) -> str:
    if not html:
        return ""
    soup = BeautifulSoup(html, "lxml")

    parts: list[str] = []
    # 1. Meta description (often holds clean summary on Vinted, Ay.by, Allegro Lokalnie)
    for sel in ("meta[name='description']", "meta[property='og:description']"):
        el = soup.select_one(sel)
        if el and el.get("content"):
            parts.append(str(el["content"]))

    # 2. Platform-specific content containers
    specific_selectors = (
        "[data-marker='item-view/item-description']",
        "[data-marker='item-view/item-params']",
        "#viewad-description-text",
        "#viewad-details",
        "[itemprop='description']",
        ".b-lot-desc",
        ".lot-description",
        ".bookswap-text",
        ".offer-description",
        ".description",
        "dl",
        "table",
    )
    for sel in specific_selectors:
        for el in soup.select(sel)[:3]:
            txt = _clean_text(el.get_text(" "), 900)
            if txt and txt not in parts:
                parts.append(txt)

    if not parts and source != "avito.ru":
        for tag in soup.select("script, style, nav, footer, header, noscript"):
            tag.decompose()
        body_txt = _clean_text(soup.get_text(" "), 1600)
        if body_txt:
            parts.append(body_txt)

    return _clean_text("\n".join(parts), 2000)


def _extract_html_image_url(html: str, page_url: str) -> Optional[str]:
    if not html:
        return None
    parts = urlsplit(page_url or "")
    base_url = f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else ""
    soup = BeautifulSoup(html, "lxml")

    for sel, attr in (
        ("meta[property='og:image']", "content"),
        ("meta[property='og:image:url']", "content"),
        ("meta[name='twitter:image']", "content"),
        ("link[rel='image_src']", "href"),
    ):
        el = soup.select_one(sel)
        if el and el.get(attr):
            norm = normalize_image_url(str(el.get(attr)), base_url=base_url)
            if norm:
                return norm

    for sel in (
        "[data-marker='image-frame/image-wrapper'] img",
        "[itemprop='image']",
        ".gallery img",
        ".item-photo img",
    ):
        el = soup.select_one(sel)
        if el:
            raw = el.get("src") or el.get("data-src") or el.get("content")
            norm = normalize_image_url(str(raw or ""), base_url=base_url)
            if norm:
                return norm
    return None


async def _fetch_kufar_detail(ad_id: str) -> tuple[Optional[str], Optional[str]]:
    api_url = f"https://api.kufar.by/search-api/v2/item/{ad_id}/rendered"
    for attempt in range(2):
        status, payload = await http_client.get_json(api_url, timeout=14.0)
        if status == 200 and isinstance(payload, dict):
            res = payload.get("result") or {}
            if not isinstance(res, dict):
                return None, None
            body = str(res.get("body") or "").strip()
            params = [
                f"{p.get('pl')}: {p.get('vl')}"
                for p in (res.get("ad_parameters") or [])
                if p.get("pl") and p.get("vl")
            ]
            img_url = None
            imgs = res.get("images") or []
            if imgs and isinstance(imgs[0], dict):
                ipath = str(imgs[0].get("path") or "").lstrip("/")
                if ipath:
                    if imgs[0].get("yams_storage"):
                        img_url = f"https://yams.kufar.by/api/v1/kufar-ads/images/{ipath[:2]}/{ipath}.jpg?rule=gallery"
                    else:
                        img_url = f"https://rms.kufar.by/v1/gallery/{ipath}"
            combined = _clean_text(" | ".join(filter(None, [body, "; ".join(params)])), 2000)
            if combined:
                return combined, img_url
        if attempt == 0:
            await asyncio.sleep(1.5)
    return None, None


async def _fetch_olx_detail(offer: BookOffer) -> tuple[Optional[str], Optional[str]]:
    if len((offer.description or "").strip()) >= 35 and offer.image_url:
        return offer.description.strip(), offer.image_url
    api_url = f"https://www.{offer.source}/api/v1/offers/{offer.external_id}/"
    for attempt in range(2):
        status, payload = await http_client.get_json(api_url, timeout=14.0)
        if status == 200 and isinstance(payload, dict):
            data = payload.get("data") or payload
            if isinstance(data, dict):
                desc = str(data.get("description") or "").strip()
                params = []
                for p in data.get("params") or []:
                    val = p.get("value")
                    if isinstance(val, dict) and val.get("label"):
                        params.append(f"{p.get('name', '')}: {val.get('label')}")
                img_url = offer.image_url
                photos = data.get("photos") or []
                if not img_url and photos and isinstance(photos[0], dict):
                    raw_link = str(photos[0].get("link") or "").strip()
                    if raw_link:
                        img_url = (
                            raw_link.replace("{width}", str(photos[0].get("width") or 800))
                            .replace("{height}", str(photos[0].get("height") or 800))
                        )
                combined = _clean_text(" | ".join(filter(None, [desc, "; ".join(params)])), 2000)
                if combined:
                    return combined, img_url
        if attempt == 0:
            await asyncio.sleep(1.5)
    return None, None


async def _fetch_html_detail(offer: BookOffer) -> tuple[Optional[str], Optional[str]]:
    is_avito = offer.source == "avito.ru"
    is_ru_waf = offer.source in ("avito.ru", "alib.ru", "meshok.net")
    is_eu_proxy = offer.source in ("knizkindom.pl", "aukro.cz", "sena.lt", "booklooker.de")
    is_vinted = offer.source.startswith("vinted.")
    extra_hdrs = (
        {"Accept-Language": "ru-RU,ru;q=0.9", "Referer": "https://www.avito.ru/"}
        if is_avito
        else None
    )
    for attempt in range(2):
        status, html, _ = await http_client.get_text(
            offer.url,
            headers=extra_hdrs,
            timeout=18.0 if is_avito else 14.0,
            use_cache=(attempt == 0),
            use_jina_html_on_block=(not is_avito),
            use_cf_worker_on_block=(not is_avito),
            prefer_ru_proxy=is_ru_waf,
            use_proxy=is_eu_proxy,
            prefer_profile_order=(1, 0),
        )
        if status == 200 and html and not is_waf_challenge_page(html):
            text = _extract_html_detail_text(html, offer.source)
            img_url = _extract_html_image_url(html, offer.url)
            if text:
                return text, img_url
        if is_vinted and attempt == 0:
            edge_url = f"https://r.jina.ai/{offer.url}"
            e_st, md, _ = await http_client.get_text(
                edge_url,
                timeout=14.0,
                use_cf_worker_on_block=False,
                use_jina_html_on_block=False,
                use_cache=False,
            )
            if e_st == 200 and md and not is_waf_challenge_page(md):
                img_m = re.search(r"!\[[^\]]*\]\((https?://[^\s)\"]+)", md)
                return _clean_text(md, 1800), (img_m.group(1) if img_m else None)
        if attempt == 0:
            if is_avito:
                http_client.rotate_ru_proxy()
                await asyncio.sleep(3.5)
            else:
                await asyncio.sleep(1.5)
    return None, None


def _apply_probability(offer: BookOffer, res) -> None:
    offer.match_level = res.match_level
    offer.match_reason = res.reason
    offer.probability_level = res.level
    offer.probability_label_ru = res.label_ru
    offer.probability_score = res.score
    offer.positive_signals = list(res.positive_signals)
    offer.negative_signals = list(res.negative_signals)


async def enrich_offer_with_detail(offer: BookOffer) -> tuple[BookOffer, bool]:
    """
    Fetch individual listing page/API details for a newly discovered offer (with 1 retry),
    then re-evaluate book probability.

    If fetching detail fails after retry, keeps the basic search-card offer with
    `detail_fetch_failed=True` so the user is still notified.
    Returns `(offer, accepted)`.
    """
    allow_karolina = offer.source == "avito.ru" and offer.query_used == "Каролина"
    detail_text: Optional[str] = None
    detail_image_url: Optional[str] = None
    try:
        if offer.source == "kufar.by":
            detail_text, detail_image_url = await _fetch_kufar_detail(offer.external_id)
        elif offer.source.startswith("olx."):
            detail_text, detail_image_url = await _fetch_olx_detail(offer)
        else:
            detail_text, detail_image_url = await _fetch_html_detail(offer)
    except Exception as exc:
        logger.debug("Detail fetch error for %s (%s): %s", offer.source, offer.url, exc)
        detail_text = None

    if detail_image_url:
        norm_detail_img = normalize_image_url(detail_image_url)
        if norm_detail_img and (
            not offer.image_url
            or offer.source.startswith("vinted.")
            or offer.source in ("avito.ru", "ay.by", "kleinanzeigen.de")
        ):
            offer.image_url = norm_detail_img

    if not detail_text:
        offer.detail_enriched = False
        offer.detail_fetch_failed = True
        fallback_res = score_book_probability(
            title=offer.title,
            description=offer.description,
            query_used=offer.query_used,
            is_book_category=True,
            allow_karolina_typo=allow_karolina,
        )
        if fallback_res.accepted:
            _apply_probability(offer, fallback_res)
            return offer, True
        return offer, True

    combined_desc = f"{offer.description}\n{detail_text}".strip()
    prob = score_book_probability(
        title=offer.title,
        description=combined_desc,
        query_used=offer.query_used,
        is_book_category=True,
        allow_karolina_typo=allow_karolina,
    )
    if not prob.accepted:
        offer.match_level = "REJECTED"
        offer.match_reason = prob.reason
        offer.detail_enriched = True
        offer.detail_snippet = _clean_text(detail_text, 240)
        return offer, False

    _apply_probability(offer, prob)
    offer.detail_enriched = True
    offer.detail_fetch_failed = False
    # Produce concise snippet excluding redundant title prefix
    snippet = re.sub(r"\s+", " ", detail_text).strip()
    offer.detail_snippet = snippet[:260]
    return offer, True
