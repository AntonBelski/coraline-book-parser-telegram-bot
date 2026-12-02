from __future__ import annotations

import json
import pytest

from book_bot.book_spec import classify_book_listing, has_target_isbn
from book_bot.db import Database
from book_bot.models import BookOffer, ScraperSiteReport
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

    assert "kufar.by" in tick1 and "olx.pl" in tick1 and "vinted.pl" in tick1
    assert "abebooks.com" not in tick1
    assert "abebooks.com" in tick3 and "sena.lt" in tick3
    assert "booklooker.de" not in tick3
    assert "booklooker.de" in tick9
    assert "ruslania.com" not in tick9
    assert "ruslania.com" in tick12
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

    # Price drop >= 1 PLN triggers re-notification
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
    assert await db.should_notify_offer(111, cheaper) is True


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
