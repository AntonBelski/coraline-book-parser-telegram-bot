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
    tick3 = {s.source_name for s in svc.select_due_scrapers(tick_index=3, base_interval_minutes=5)}
    tick9 = {s.source_name for s in svc.select_due_scrapers(tick_index=9, base_interval_minutes=5)}
    tick12 = {s.source_name for s in svc.select_due_scrapers(tick_index=12, base_interval_minutes=5)}

    assert {"kufar.by", "olx.pl", "vinted.pl", "abebooks.com", "ruslania.com", "willhaben.at"}.issubset(tick1)
    assert "sena.lt" not in tick1
    assert "sena.lt" in tick3
    assert "booklooker.de" not in tick3
    assert "booklooker.de" in tick9
    assert "knizkindom.pl" not in tick9
    assert "knizkindom.pl" in tick12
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
    assert "3/4 attempts succeeded (75.0%)" in txt
    assert "kufar.by" in txt and "2/2" in txt
    assert "ay.by" in txt and "1/2" in txt
    assert "alib.ru" not in txt  # skipped sites excluded from attempt count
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
