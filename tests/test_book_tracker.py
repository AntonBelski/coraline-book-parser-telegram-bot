from __future__ import annotations

import json
import pytest

from book_bot.book_spec import classify_book_listing, has_target_isbn, score_book_probability
from book_bot.db import Database
from book_bot.models import BookOffer, ScraperSiteReport
from book_bot.services import detail_fetcher
from book_bot.services.monitor import CoralineMonitorService, WorkflowSessionStats


def test_has_target_isbn_variants() -> None:
    assert has_target_isbn("ISBN: 978-5-17-059627-0") == "9785170596270"
    assert has_target_isbn("9785271240010 Астрель") == "9785271240010"
    assert has_target_isbn("978-5-17-111111-1") is None


def test_classify_book_listing_rules() -> None:
    ok, lvl, _ = classify_book_listing("Коралина", "ISBN 978-5-17-059627-0 АСТ Астрель")
    assert ok and lvl == "EXACT_ISBN"

    ok, lvl, _ = classify_book_listing(
        "Коралина в Стране Кошмаров Нил Гейман", "2009 Астрель мягкая обложка"
    )
    assert ok and lvl == "EDITION_HINT"

    ok, lvl, _ = classify_book_listing("Коралина Нил Гейман", "", is_book_category=True)
    assert ok and lvl == "CANDIDATE"

    # Avito typo search: 'Каролина'
    ok, lvl, _ = classify_book_listing(
        "Каролина книга", "Нил Гейман", is_book_category=True, allow_karolina_typo=True
    )
    assert ok and lvl == "TYPO_CANDIDATE"

    ok, lvl, _ = classify_book_listing(
        "Каролина", "состояние хорошее", is_book_category=True, allow_karolina_typo=True
    )
    assert ok and lvl == "TYPO_CANDIDATE"

    ok, _, _ = classify_book_listing(
        "Каролина Черри", "фантастика", is_book_category=True, allow_karolina_typo=True
    )
    assert not ok

    # Stop words: later Riddell edition, DVD, Funko, Polish Karolina
    ok, _, _ = classify_book_listing("Коралина Нил Гейман иллюстрации Криса Ридделла 2019")
    assert not ok
    ok, _, _ = classify_book_listing("Коралина в стране кошмаров DVD мультфильм")
    assert not ok
    ok, _, _ = classify_book_listing("Błogosławiona Karolina Kózka", is_book_category=True)
    assert not ok

    # Require title match for storefronts so unrelated books mentioning 'Коралина' in blurb are rejected
    ok, _, _ = classify_book_listing(
        "Та самая старшеклассница",
        "Сможет ли Коралина их вынести? Год выхода 2026 АСТ",
        is_book_category=True,
        require_title_match=True,
    )
    assert not ok
    ok, _, _ = classify_book_listing(
        "Коралина",
        "Автор Нил Гейман Год выхода 2022 Издатель АСТ",
        is_book_category=True,
        require_title_match=True,
    )
    assert not ok


def test_cadence_selection(tmp_path) -> None:
    db = Database(tmp_path / "test.db")
    svc = CoralineMonitorService(db=db, bot=None)

    tick0 = {s.source_name for s in svc.select_due_scrapers(tick_index=0, base_interval_minutes=5)}
    tick1 = {s.source_name for s in svc.select_due_scrapers(tick_index=1, base_interval_minutes=5)}
    tick6 = {s.source_name for s in svc.select_due_scrapers(tick_index=6, base_interval_minutes=5)}
    tick288 = {s.source_name for s in svc.select_due_scrapers(tick_index=288, base_interval_minutes=5)}

    assert {"kufar.by", "olx.pl", "vinted.pl", "abebooks.com", "ruslania.com", "willhaben.at", "ss.com"}.issubset(tick1)
    assert "avito.ru" not in tick1
    assert "avito.ru" in tick6 and "medimops.de" in tick6
    assert "knizkindom.pl" not in tick6
    assert "booklooker.de" not in tick6
    assert {"alib.ru", "meshok.net", "knizkindom.pl", "aukro.cz", "sena.lt", "booklooker.de"}.issubset(tick288)
    assert len(tick0) == len(svc.scrapers)


@pytest.mark.asyncio
async def test_db_deduplication_and_price_drop(tmp_path) -> None:
    db = Database(tmp_path / "test.db")
    await db.init()
    await db.ensure_subscriber(111)

    offer = BookOffer(
        title="Нил Гейман - Коралина",
        source="ay.by",
        region="BY",
        url="https://ay.by/lot/123.html",
        external_id="123",
        match_level="CANDIDATE",
        match_reason="test",
        item_price_original=10.0,
        currency_original="BYN",
        item_price_pln=12.3,
    )
    await db.upsert_offer(offer)
    assert await db.should_notify_offer(111, offer) is True
    await db.mark_offer_notified(111, offer)
    assert await db.should_notify_offer(111, offer) is False

    # Strict per-site ID cache: already processed external_id is NOT re-sent on subsequent passes
    cheaper = BookOffer(
        title="Нил Гейман - Коралина",
        source="ay.by",
        region="BY",
        url="https://ay.by/lot/123.html",
        external_id="123",
        match_level="CANDIDATE",
        match_reason="test",
        item_price_original=8.0,
        currency_original="BYN",
        item_price_pln=9.84,
    )
    assert await db.should_notify_offer(111, cheaper) is False


def test_workflow_session_stats_summary() -> None:
    stats = WorkflowSessionStats(base_interval_minutes=5, window_minutes=177)
    stats.record_pass(
        [
            ScraperSiteReport("kufar.by", "BY", 5, ["u1"], True, []),
            ScraperSiteReport("ay.by", "BY", 5, ["u2"], False, [], error_message="HTTP 500"),
            ScraperSiteReport("alib.ru", "RU", 15, [], True, [], skipped=True, skip_reason="disabled"),
        ]
    )
    stats.record_pass(
        [
            ScraperSiteReport("kufar.by", "BY", 5, ["u1"], True, []),
            ScraperSiteReport("ay.by", "BY", 5, ["u2"], True, []),
        ]
    )
    txt = stats.format_text_summary()
    md = stats.format_markdown_summary()
    assert "1/2 passed (50.0%)" in txt
    assert "3/5 attempts succeeded (60.0%)" in txt
    assert "kufar.by" in txt and "2/2" in txt
    assert "ay.by" in txt and "1/2" in txt
    assert "alib.ru" in txt  # SKIP counts as FAILURE
    assert "SITES WITH ERRORS     : 2" in txt
    assert [r["site"] for r in stats.get_site_rows()] == ["alib.ru", "ay.by", "kufar.by"]
    assert "| `kufar.by` |" in md


def test_probability_scoring_levels_and_toy_rejection() -> None:
    p_very_high = score_book_probability("Коралина", "ISBN 978-5-17-059627-0 АСТ Астрель 2009 мягкая обложка")
    assert p_very_high.accepted and p_very_high.level == "VERY_HIGH" and p_very_high.score >= 75

    p_high = score_book_probability("Коралина Нил Гейман", "2010 Астрель 192 стр. мягкая обложка")
    assert p_high.accepted and p_high.level == "HIGH" and 45 <= p_high.score < 75

    p_med = score_book_probability("Коралина Нил Гейман", "Б/у книга в хорошем состоянии", is_book_category=True)
    assert p_med.accepted and p_med.level == "MEDIUM" and 20 <= p_med.score < 45

    p_low = score_book_probability("Каролина", "состояние хорошее", is_book_category=True, allow_karolina_typo=True)
    assert p_low.accepted and p_low.level == "LOW" and p_low.score < 20

    # Plush toy & foreign ISBN rejected
    p_toy = score_book_probability("Каролина в стране кошмаров", "Тип: Игрушки. Высота 20 см", is_book_category=True)
    assert not p_toy.accepted
    p_other_isbn = score_book_probability("Коралина Нил Гейман", "ISBN 978-5-17-123456-7 АСТ")
    assert not p_other_isbn.accepted


@pytest.mark.asyncio
async def test_per_site_cache_and_rejected_items(tmp_path) -> None:
    db = Database(tmp_path / "test.db")
    await db.init()
    await db.ensure_subscriber(222)

    off1 = BookOffer(
        title="Коралина Нил Гейман",
        source="kufar.by",
        region="BY",
        url="https://kufar.by/item/1",
        external_id="1",
        match_level="CANDIDATE",
        match_reason="test",
    )
    off2_other_site_same_id = BookOffer(
        title="Коралина Нил Гейман",
        source="olx.pl",
        region="PL",
        url="https://olx.pl/item/1",
        external_id="1",
        match_level="CANDIDATE",
        match_reason="test",
    )
    rejected = BookOffer(
        title="Игрушка Коралина 20 см",
        source="kufar.by",
        region="BY",
        url="https://kufar.by/item/999",
        external_id="999",
        match_level="CANDIDATE",
        match_reason="test",
    )

    await db.upsert_offer(off1)
    await db.mark_offer_notified(222, off1)
    await db.mark_rejected_seen(rejected, "rejected as toy")

    seen = await db.get_seen_keys()
    assert ("kufar.by", "1") in seen
    assert ("kufar.by", "999") in seen
    assert await db.should_notify_offer(222, off1) is False
    assert await db.should_notify_offer(222, off2_other_site_same_id) is True
    assert await db.should_notify_offer(222, rejected) is False

    recent = await db.get_recent_seen_offers()
    assert all(r["url"] != "https://kufar.by/item/999" for r in recent)
    assert any(r["url"] == "https://kufar.by/item/1" for r in recent)


@pytest.mark.asyncio
async def test_detail_fetcher_fallback_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_get_text(*args, **kwargs):
        return 503, "", {}

    async def fake_get_json(*args, **kwargs):
        return 503, None

    async def fast_sleep(_sec: float) -> None:
        return None

    monkeypatch.setattr(detail_fetcher.http_client, "get_text", fake_get_text)
    monkeypatch.setattr(detail_fetcher.http_client, "get_json", fake_get_json)
    monkeypatch.setattr(detail_fetcher.asyncio, "sleep", fast_sleep)

    off = BookOffer(
        title="Коралина Нил Гейман",
        source="ay.by",
        region="BY",
        url="https://ay.by/lot/123.html",
        external_id="123",
        match_level="CANDIDATE",
        match_reason="base",
        probability_level="MEDIUM",
        probability_label_ru="СРЕДНЯЯ",
        probability_score=25,
    )
    enriched, accepted = await detail_fetcher.enrich_offer_with_detail(off)
    assert accepted is True
    assert enriched.detail_fetch_failed is True
    assert enriched.detail_enriched is False


@pytest.mark.asyncio
async def test_two_pass_rejected_and_cached_preservation(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = Database(tmp_path / "two_pass.db")
    await db.init()
    await db.ensure_subscriber(777)

    svc = CoralineMonitorService(db=db, bot=None)
    valid_book = BookOffer(
        title="Коралина Нил Гейман 2009 Астрель",
        source="kufar.by",
        region="BY",
        url="https://kufar.by/item/100",
        external_id="100",
        match_level="EDITION_HINT",
        match_reason="base",
    )
    toy_item = BookOffer(
        title="Коралина в стране кошмаров",
        source="kufar.by",
        region="BY",
        url="https://kufar.by/item/200",
        external_id="200",
        match_level="CANDIDATE",
        match_reason="base",
    )

    class _StubScraper:
        source_name = "kufar.by"
        region = "BY"
        interval_minutes = 5

        async def scrape_with_report(self) -> ScraperSiteReport:
            return ScraperSiteReport(
                source="kufar.by",
                region="BY",
                interval_minutes=5,
                urls_scraped=["https://example.org/search?sort=newest"],
                success=True,
                offers=[valid_book, toy_item],
            )

    svc.scrapers = [_StubScraper()]

    enriched_calls: list[str] = []

    async def fake_enrich(off: BookOffer) -> tuple[BookOffer, bool]:
        enriched_calls.append(off.external_id)
        if off.external_id == "200":
            off.match_level = "REJECT"
            off.match_reason = "stop-word: тип: игрушки"
            return off, False
        off.probability_level = "HIGH"
        off.probability_label_ru = "ВЫСОКАЯ"
        off.probability_score = 65
        return off, True

    monkeypatch.setattr("book_bot.services.monitor.enrich_offer_with_detail", fake_enrich)

    # Pass #1: both fetched, toy rejected & cached, valid book kept
    offers1, reports1, _ = await svc.run_scan_pass(tick_index=0, force_all=True)
    assert enriched_calls == ["100", "200"]
    assert [o.external_id for o in offers1] == ["100"]
    assert reports1[0].new_offers_count == 1
    assert reports1[0].cached_offers_count == 0
    assert ("kufar.by", "200") in await db.get_rejected_keys()
    await db.mark_offer_notified(777, valid_book)

    # Even if upsert_offer is called for a rejected item, REJECTED must be preserved
    await db.upsert_offer(toy_item)
    assert ("kufar.by", "200") in await db.get_rejected_keys()
    assert await db.should_notify_offer(777, toy_item) is False

    # Pass #2: neither valid_book nor toy re-triggers detail_fetcher; toy stays excluded
    enriched_calls.clear()
    offers2, reports2, _ = await svc.run_scan_pass(tick_index=1, force_all=False)
    assert enriched_calls == []
    assert [o.external_id for o in offers2] == ["100"]
    assert reports2[0].cached_offers_count == 1
    assert reports2[0].new_offers_count == 0
    assert await db.should_notify_offer(777, valid_book) is False
    assert await db.should_notify_offer(777, toy_item) is False


@pytest.mark.asyncio
async def test_skip_counts_as_failure_in_pass_logs(tmp_path) -> None:
    db = Database(tmp_path / "skip_fail.db")
    await db.init()
    svc = CoralineMonitorService(db=db, bot=None)
    summary = await svc._finalize_pass_logs(
        started_at="2026-12-02 00:00:00 UTC",
        finished_at="2026-12-02 00:00:05 UTC",
        tick_index=0,
        reports=[
            ScraperSiteReport("kufar.by", "BY", 5, ["https://api.kufar.by"], True, []),
            ScraperSiteReport("avito.ru", "RU", 5, [], True, [], skipped=True, skip_reason="no RU_PROXY_URLS"),
        ],
        total_offers=0,
        new_alerts=0,
    )
    assert svc.last_run_failed_sites_count == 1
    assert "FAILED (1/2 sites failed)" in summary
    assert "[FAILED/SKIP]" in summary
    assert "skipped_as_fail=1" in summary
    assert "avito.ru [SKIPPED: no RU_PROXY_URLS]" in summary


def test_knizkindom_store_api_and_ss_com_rss_parsers() -> None:
    from book_bot.scrapers.russia import KnizkinDomScraper
    from book_bot.scrapers.europe import SsComRssScraper

    kd = KnizkinDomScraper()
    kd_offers = kd._parse_store_api_items(
        [
            {
                "id": 101,
                "name": "Коралина (Астрель 2009)",
                "permalink": "https://knizkindom.pl/product/koralina-2009/",
                "is_in_stock": True,
                "sku": "9785170596270",
                "short_description": "<p>Нил Гейман. Мягкая обложка</p>",
                "description": "",
                "images": [{"src": "https://knizkindom.pl/wp-content/uploads/coraline.jpg"}],
                "prices": {"price": "6500", "currency_minor_unit": 2, "currency_code": "PLN"},
            },
            {
                "id": 102,
                "name": "Коралина (нет)",
                "permalink": "https://knizkindom.pl/product/out/",
                "is_in_stock": False,
                "prices": {"price": "5000", "currency_minor_unit": 2, "currency_code": "PLN"},
            },
        ],
        "Коралина",
    )
    assert len(kd_offers) == 1
    assert kd_offers[0].external_id == "101"
    assert kd_offers[0].item_price_original == 65.0
    assert kd_offers[0].probability_level == "VERY_HIGH"
    assert kd_offers[0].image_url == "https://knizkindom.pl/wp-content/uploads/coraline.jpg"

    xml_sample = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title><![CDATA[Pārdod grāmatu: Нил Гейман - Коралина (2009, Астрель)]]></title>
        <link>https://www.ss.com/msg/ru/entertainment/books/ab12cd.html</link>
        <pubDate>Wed, 02 Dec 2026 08:56:55 +0300</pubDate>
        <description><![CDATA[<img src="https://i.ss.com/gallery/8/15/book.jpg"> Мягкая обложка, 8 EUR]]></description>
      </item>
      <item>
        <title><![CDATA[Журнал За рулём 1988]]></title>
        <link>https://www.ss.com/msg/ru/entertainment/books/zz99xx.html</link>
        <description><![CDATA[5 EUR]]></description>
      </item>
    </channel></rss>"""
    ss_offers = SsComRssScraper._parse_rss_xml(xml_sample)
    assert len(ss_offers) == 1
    assert ss_offers[0].external_id == "ab12cd"
    assert ss_offers[0].probability_level == "VERY_HIGH"
    assert ss_offers[0].image_url == "https://i.ss.com/gallery/8/15/book.jpg"


@pytest.mark.asyncio
async def test_ebay_browse_api_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    from book_bot.scrapers.europe import EbayBooksScraper

    sc = EbayBooksScraper(domain="ebay.de", region="EU (DE)", default_currency="EUR")

    class _FakeResp:
        def __init__(self, status_code: int, payload: dict) -> None:
            self.status_code = status_code
            self._payload = payload

        def json(self) -> dict:
            return self._payload

    class _FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None):
            return _FakeResp(
                200,
                {
                    "itemSummaries": [
                        {
                            "itemId": "v1|395001122334|0",
                            "title": "Neil Gaiman Коралина 978-5-17-059627-0",
                            "itemWebUrl": "https://www.ebay.de/itm/395001122334?hash=abc",
                            "price": {"value": "19.99", "currency": "EUR"},
                            "itemLocation": {"city": "Berlin", "country": "DE"},
                            "condition": "Used",
                            "shortDescription": "Russian softcover 2009",
                            "image": {"imageUrl": "https://i.ebayimg.com/images/g/test/s-l500.jpg"},
                        }
                    ]
                },
            )

    monkeypatch.setattr("book_bot.scrapers.europe.httpx.AsyncClient", lambda **kw: _FakeClient())
    offers = await sc._fetch_via_browse_api("fake-token")
    assert len(offers) == 3  # 1 match per each of 3 queries
    assert offers[0].external_id == "395001122334"
    assert offers[0].probability_level == "VERY_HIGH"
    assert offers[0].image_url == "https://i.ebayimg.com/images/g/test/s-l500.jpg"


def test_sticky_proxy_per_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    from book_bot.config import settings
    from book_bot.services.http_client import AntiBlockHttpClient

    client = AntiBlockHttpClient()
    monkeypatch.setattr(settings, "ru_proxy_urls", ["http://p1:8000", "http://p2:8000", "http://p3:8000"])
    first = client._choose_proxy(prefer_ru=True)
    assert first in settings.ru_proxy_urls
    for _ in range(10):
        assert client._choose_proxy(prefer_ru=True) == first
    rotated = client.rotate_ru_proxy()
    assert rotated in settings.ru_proxy_urls and rotated != first
    client.clear_cache()
    assert client._sticky_ru_proxy is None


@pytest.mark.asyncio
async def test_digital_books_rejected_and_avito_partial_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    from book_bot.scrapers.russia import AvitoScraper

    p1 = score_book_probability(
        "Сообщество живых теней. Книга первая. Каролина Цифровая книга",
        "Цифровой",
        is_book_category=True,
        allow_karolina_typo=True,
    )
    p2 = score_book_probability(
        "Вареники «Каролина на Хэллоуин» Цифровая книга",
        "Цифровой",
        is_book_category=True,
        allow_karolina_typo=True,
    )
    assert not p1.accepted and not p2.accepted

    sample_html = """
    <div data-marker="item" data-item-id="8501153588">
      <a data-marker="item-title" href="/moskva/knigi/karolina_cifrovaya_8501153588?context=abc">
        <span itemprop="name">Сообщество живых теней. Книга первая. Каролина Цифровая книга</span>
      </a>
      <span data-marker="item-price" content="480">480 ₽</span>
      <span data-marker="item-location">Цифровой</span>
    </div>
    <div data-marker="item" data-item-id="999000111">
      <a data-marker="item-title" href="/moskva/knigi/koralina_2009_astrel_999000111?context=xyz">
        <span itemprop="name">Коралина Нил Гейман 2009 Астрель</span>
      </a>
      <span data-marker="item-price" content="900">900 ₽</span>
      <span data-marker="item-location">Москва</span>
    </div>
    """
    sc = AvitoScraper()

    async def fake_fetch(state, url, referer):
        if "978-5-17-059627-0" in url or "978-5-271-24001-0" in url or "q=%D0%9A%D0%BE%D1%80%D0%B0%D0%BB%D0%B8%D0%BD%D0%B0" in url:
            return 429, ""
        return 200, sample_html

    async def fast_sleep(_sec: float) -> None:
        return None

    monkeypatch.setattr(sc, "_fetch_avito_page", fake_fetch)
    monkeypatch.setattr("book_bot.scrapers.russia.asyncio.sleep", fast_sleep)

    rep = await sc.scrape_with_report()
    assert rep.success is False
    assert "3/4 queries failed" in (rep.error_message or "")
    assert len(rep.offers) == 1
    assert rep.offers[0].external_id == "999000111"
    assert "?" not in rep.offers[0].url


def test_image_extractors_and_alert_layout() -> None:
    from bs4 import BeautifulSoup
    from book_bot.scrapers.base import extract_card_image_url, normalize_image_url
    from book_bot.services.monitor import build_offer_alert_text

    assert normalize_image_url("data:image/gif;base64,R0lGOD") is None
    assert normalize_image_url("/img/no-image.png", "https://example.org") is None
    assert normalize_image_url("//cdn.example.org/book.webp") == "https://cdn.example.org/book.webp"

    soup = BeautifulSoup(
        '<div><img src="data:image/png;base64,AAA"/><img data-src="/photos/123.jpg 1x, /photos/123_2x.jpg 2x"/></div>',
        "lxml",
    )
    assert extract_card_image_url(soup, "https://site.example") == "https://site.example/photos/123.jpg"

    detail_html = '<html><head><meta property="og:image" content="https://cdn.vinted.net/f800/pic.webp"/></head></html>'
    assert detail_fetcher._extract_html_image_url(detail_html, "https://www.vinted.pl/items/1") == "https://cdn.vinted.net/f800/pic.webp"

    offer = BookOffer(
        title="Коралина в Стране Кошмаров",
        source="avito.ru",
        region="RU",
        url="https://www.avito.ru/moskva/knigi/koralina_123",
        external_id="123",
        match_level="EXACT_ISBN",
        match_reason="Exact ISBN 9785170596270",
        probability_level="VERY_HIGH",
        probability_label_ru="ОЧЕНЬ ВЫСОКАЯ",
        probability_score=100,
        positive_signals=["ISBN 9785170596270", "год 2009/2010"],
        detail_snippet="Длинное описание " * 120,
        image_url="https://cdn.example.org/book.webp",
    )
    caption = build_offer_alert_text(offer, max_len=1024)
    lines = caption.splitlines()
    assert lines[0].startswith("🔴 ОЧЕНЬ ВЫСОКАЯ — <b>Вероятность: ОЧЕНЬ ВЫСОКАЯ (100/100)</b>")
    assert lines[1] == '🌐 <a href="https://www.avito.ru/moskva/knigi/koralina_123"><b>avito.ru</b></a> (RU)'
    assert len(caption) <= 1024


@pytest.mark.asyncio
async def test_send_offer_alert_uses_photo_and_falls_back(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    from PIL import Image
    from aiogram.types import BufferedInputFile

    buf = io.BytesIO()
    Image.new("RGB", (60, 80), color=(20, 40, 120)).save(buf, format="WEBP")
    webp_bytes = buf.getvalue()

    calls: list[tuple[str, dict]] = []

    class _FakeBot:
        async def send_photo(self, **kwargs):
            calls.append(("send_photo", kwargs))

        async def send_message(self, **kwargs):
            calls.append(("send_message", kwargs))

    async def fake_get_bytes(*args, **kwargs):
        return 200, webp_bytes, "image/webp"

    monkeypatch.setattr("book_bot.services.monitor.http_client.get_bytes", fake_get_bytes)

    db = Database(tmp_path / "alert_photo.db")
    svc = CoralineMonitorService(db=db, bot=_FakeBot())  # type: ignore[arg-type]

    offer = BookOffer(
        title="Коралина 2009 Астрель",
        source="vinted.pl",
        region="PL",
        url="https://www.vinted.pl/items/123",
        external_id="123",
        match_level="EDITION_HINT",
        match_reason="год 2009/2010",
        image_url="https://images1.vinted.net/test.webp",
    )
    ok = await svc._send_offer_alert(12345, offer)
    assert ok is True
    assert len(calls) == 1
    assert calls[0][0] == "send_photo"
    assert calls[0][1].get("has_spoiler") is True
    assert isinstance(calls[0][1]["photo"], BufferedInputFile)
    assert calls[0][1]["photo"].data[:3] == b"\xff\xd8\xff"  # converted from WebP to JPEG
    assert 'href="https://www.vinted.pl/items/123"' in calls[0][1]["caption"]

    # Fallback to send_message when offer has no image
    calls.clear()
    offer_no_img = BookOffer(
        title="Коралина 2009 Астрель",
        source="ay.by",
        region="BY",
        url="https://ay.by/lot/1.html",
        external_id="1",
        match_level="CANDIDATE",
        match_reason="test",
    )
    ok2 = await svc._send_offer_alert(12345, offer_no_img)
    assert ok2 is True
    assert len(calls) == 1 and calls[0][0] == "send_message"
    assert calls[0][1].get("disable_web_page_preview") is True


@pytest.mark.asyncio
async def test_persistent_schedule_proxy_isolation_and_avito_filters(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, timedelta, timezone
    from book_bot.config import settings
    from book_bot.services.http_client import AntiBlockHttpClient

    # 1. Persistent scheduling across restarts (30m Avito, 1d RU/EU proxy sites)
    db = Database(tmp_path / "sched.db")
    await db.init()
    svc = CoralineMonitorService(db=db, bot=None)

    t0 = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
    all_names = [s.source_name for s in svc.scrapers]
    await db.mark_sites_attempted(all_names, attempted_at=t0)

    # +10m: 5m sites due; 30m/1d skipped
    due_10m = {s.source_name for s in await svc.select_due_scrapers_persistent(base_interval_minutes=5, now_utc=t0 + timedelta(minutes=10))}
    assert "kufar.by" in due_10m and "olx.pl" in due_10m
    assert "avito.ru" not in due_10m
    assert "alib.ru" not in due_10m and "knizkindom.pl" not in due_10m
    assert "aukro.cz" not in due_10m and "booklooker.de" not in due_10m

    # +30m: Avito due; 1d sites still skipped
    due_30m = {s.source_name for s in await svc.select_due_scrapers_persistent(base_interval_minutes=5, now_utc=t0 + timedelta(minutes=30))}
    assert "avito.ru" in due_30m
    assert "alib.ru" not in due_30m
    assert "booklooker.de" not in due_30m

    # +24h: all 6 proxy sites (alib.ru, meshok.net, knizkindom.pl, aukro.cz, sena.lt, booklooker.de) due
    due_1d = {s.source_name for s in await svc.select_due_scrapers_persistent(base_interval_minutes=5, now_utc=t0 + timedelta(hours=24))}
    assert {"alib.ru", "meshok.net", "knizkindom.pl", "aukro.cz", "sena.lt", "booklooker.de"}.issubset(due_1d)

    # 2. Strict proxy isolation: direct sites get None even when proxies are configured
    client = AntiBlockHttpClient()
    monkeypatch.setattr(settings, "ru_proxy_urls", ["http://ru:8000"])
    monkeypatch.setattr(settings, "proxy_urls", ["http://eu:8000"])
    assert client._choose_proxy(prefer_ru=False, use_eu_proxy=False) is None
    assert client._choose_proxy(prefer_ru=False, use_eu_proxy=True) == "http://eu:8000"
    assert client._choose_proxy(prefer_ru=True, use_eu_proxy=False) == "http://ru:8000"

    # 3. Avito detail extractor must ignore recommendations/footer when description is missing
    avito_html = """
    <html><body>
      <nav><a href="/comics">Комикс Правила Дорожного Движения</a></nav>
      <footer>Частное лицо · На Авито c 2025 года</footer>
    </body></html>
    """
    assert detail_fetcher._extract_html_detail_text(avito_html, "avito.ru") == ""

    # 4. Single-'л' Крис Риддел rejected
    res = score_book_probability("Нил Гейман Коралина", "иллюстрации Крис Риддел", is_book_category=True)
    assert not res.accepted and "риддел" in res.reason


def test_real_2009_avito_listing_8485741245_scored_very_high() -> None:
    title = 'Книга "Коралина" Нил Гейман'
    description = (
        "Вид книги: Художественная литература; Состояние: Б/у; Жанр: Фэнтези; Автор: Гейман Нил\n"
        "Отпpавка cдэк и 5рost ❗️\n"
        "🕸️ Редкое изданиe «Кoрaлинa» (Аcтрель, 2009) + Подapки 🎁\n"
        "Bнимaнию кoллeкционеров и пoклонников Bceленной Hилa Гейманa прeдcтавляю тo caмoе paритетнoe "
        "изданиe повeсти «Корaлина» 2009 года c oригинaльнoй oбложкoй из кукольного мультфильма Гeнpи Cелика 🕷️\n"
        "Книга была выпущeнa oграниченным тиражом всего 7 500 экземпляров.\n"
        "Вместе с редкой книгой вы получите классные подарки в комплекте: "
        "• Милый мягкий брелок с привидением 👻 "
        "• Ароматическая свеча от бренда Smоwuki (нет спичек в наборе) 🎃\n"
        "📖 Характеристики и уникальность книги: "
        "• Издательство: Астрель / АСТ, 2009 год. "
        "• Обложка: Мягкая, со знаменитым киноартом (кукла Коралина). "
        "• Внутри: Редкие оригинальные иллюстрации Дэйва Маккина 🖤 "
        "(не Крис Ридделл, который печатается сейчас везде!). "
        "• Тираж: Всего 7 500 экз."
    )
    res = score_book_probability(title, description, query_used="Коралина", is_book_category=True)
    assert res.accepted is True
    assert res.level == "VERY_HIGH"
    assert res.score == 95
    assert res.negative_signals == []

    # Real toys, DVDs, and Riddell editions remain strictly rejected
    assert not score_book_probability("Коралина", "Кукла ручной работы 25 см", is_book_category=True).accepted
    assert not score_book_probability("Коралина", "Коралина DVD мультфильм").accepted
    assert not score_book_probability("Коралина Нил Гейман", "иллюстрации Крис Риддел", is_book_category=True).accepted
    assert not score_book_probability("Каролина в стране кошмаров", "Тип: Игрушки", is_book_category=True).accepted


@pytest.mark.asyncio
async def test_cp1251_decode_and_alib_ru_cp1251_query(monkeypatch: pytest.MonkeyPatch) -> None:
    from book_bot.scrapers.russia import AlibRuScraper
    from book_bot.services.http_client import _decode_response_text

    sample_cp1251 = (
        '<html><head><meta http-equiv="Content-Type" content="text/html; charset=windows-1251"></head>'
        "<body><p>Гейман Нил. Коралина. АСТ 2009г. мягкая обложка. "
        '<a href="find3.php4?id=1">Цена: 900 руб.</a></p></body></html>'
    ).encode("cp1251")
    decoded = _decode_response_text(sample_cp1251, {"content-type": "text/html"}, "")
    assert "Коралина" in decoded and "Цена: 900 руб." in decoded

    captured_urls: list[str] = []

    async def fake_get_text(url: str, **kwargs):
        captured_urls.append(url)
        return 200, decoded, {"content-type": "text/html; charset=windows-1251"}

    monkeypatch.setattr("book_bot.scrapers.russia.http_client.get_text", fake_get_text)
    sc = AlibRuScraper()
    offers = await sc.fetch_offers()
    assert len(captured_urls) == 1
    assert "tfind=%CA%EE%F0%E0%EB%E8%ED%E0+%C3%E5%E9%EC%E0%ED" in captured_urls[0]
    assert len(offers) == 1
    assert "Коралина" in offers[0].title


@pytest.mark.asyncio
async def test_db_30day_retention_preserves_dedup_and_compacts_logs(tmp_path) -> None:
    import aiosqlite
    from datetime import datetime, timedelta, timezone

    db_path = tmp_path / "retention.db"
    db = Database(db_path)
    await db.init()

    offer = BookOffer(
        title="Коралина 2009",
        source="olx.pl",
        region="PL",
        url="https://www.olx.pl/d/oferta/koralina-CID751-ID18IQlr.html",
        external_id="1045031169",
        match_level="CANDIDATE",
        match_reason="Коралина + Гейман",
        item_price_original=90.0,
        currency_original="PLN",
        item_price_pln=90.0,
    )
    await db.ensure_subscriber(196462642)
    await db.upsert_offer(offer)
    await db.mark_offer_notified(196462642, offer)
    await db.mark_sites_attempted(["olx.pl"])

    now = datetime.now(timezone.utc)
    old_ts_space = (now - timedelta(days=35)).strftime("%Y-%m-%d %H:%M:%S UTC")
    old_ts_iso = (now - timedelta(days=35)).isoformat()
    recent_ts_space = (now - timedelta(days=5)).strftime("%Y-%m-%d %H:%M:%S UTC")

    verbose_summary = (
        "=" * 92 + "\n"
        f"SCAN PASS #1 | {recent_ts_space} -> {recent_ts_space}\n"
        "STATUS   : SUCCESS\n"
        "SUMMARY  : OK=1/1 | FAILED=0 (skipped_as_fail=0) | OFFERS=50 | ALERTS=0\n"
        + ("• cached listing line padding\n" * 1200)
        + "ИТОГО ЗА ПРОГОН — ОШИБКИ (0): нет\n"
    )
    rep = ScraperSiteReport(
        source="olx.pl",
        region="PL",
        interval_minutes=5,
        urls_scraped=["https://www.olx.pl/api/v1/offers/?query=test"],
        success=False,
        offers=[offer],
        error_message="E" * 350,
    )

    # Record old run (35d ago) and recent run (5d ago)
    await db.record_scan_run(
        started_at=old_ts_space,
        finished_at=old_ts_space,
        overall_status="SUCCESS",
        reports=[rep],
        total_offers_found=1,
        new_offers_notified=0,
        summary_log=verbose_summary,
    )
    async with aiosqlite.connect(db_path) as raw_db:
        await raw_db.execute("UPDATE scan_run_site_logs SET logged_at = ?;", (old_ts_iso,))
        await raw_db.commit()

    await db.record_scan_run(
        started_at=recent_ts_space,
        finished_at=recent_ts_space,
        overall_status="SUCCESS",
        reports=[rep],
        total_offers_found=1,
        new_offers_notified=0,
        summary_log=verbose_summary,
    )

    # Verify compact storage
    async with aiosqlite.connect(db_path) as raw_db:
        lengths = await (
            await raw_db.execute("SELECT LENGTH(summary_log) FROM scan_runs;")
        ).fetchall()
        assert all(row[0] <= 600 for row in lengths)
        site_rows = await (
            await raw_db.execute("SELECT urls_json, LENGTH(error_message) FROM scan_run_site_logs;")
        ).fetchall()
        assert all(r[0] == "[]" and r[1] <= 200 for r in site_rows)

    stats = await db.prune_and_compact(retention_days=30)
    assert stats["deleted_runs"] == 1
    assert stats["deleted_site_logs"] == 1
    assert stats["vacuumed"] == 1

    async with aiosqlite.connect(db_path) as raw_db:
        runs_left = (await (await raw_db.execute("SELECT COUNT(*) FROM scan_runs;")).fetchone())[0]
        site_left = (await (await raw_db.execute("SELECT COUNT(*) FROM scan_run_site_logs;")).fetchone())[0]
        assert runs_left == 1
        assert site_left == 1

    # Deduplication and schedule state must remain intact
    assert await db.should_notify_offer(196462642, offer) is False
    assert ("olx.pl", "1045031169") in await db.get_seen_keys()
    assert "olx.pl" in await db.get_last_attempt_map()


def test_rotate_run_log_30day_retention_and_size_cap(tmp_path) -> None:
    from datetime import datetime, timedelta, timezone
    from book_bot.services.monitor import rotate_run_log

    log_path = tmp_path / "scraper_runs.log"
    now = datetime.now(timezone.utc)
    old_date = (now - timedelta(days=40)).strftime("%Y-%m-%d %H:%M:%S UTC")
    new_date = (now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S UTC")

    old_block = (
        "=" * 92 + "\n"
        f"SCAN PASS #1 | {old_date} -> {old_date}\n"
        "STATUS   : SUCCESS\n"
        "OLD_SENTINEL_TO_DROP\n"
        + "=" * 92 + "\n\n"
    )
    recent_blocks = "".join(
        "=" * 92 + "\n"
        f"SCAN PASS #{i} | {new_date} -> {new_date}\n"
        "STATUS   : SUCCESS\n"
        f"RECENT_BLOCK_{i} " + ("x" * 240) + "\n"
        + "=" * 92 + "\n\n"
        for i in range(1, 20)
    )
    log_path.write_text(old_block + recent_blocks, encoding="utf-8")

    rotate_run_log(log_path, retention_days=30, max_bytes=2000)
    result = log_path.read_text(encoding="utf-8")
    assert "OLD_SENTINEL_TO_DROP" not in result
    assert "RECENT_BLOCK_19" in result
    assert len(result.encode("utf-8")) <= 2000
