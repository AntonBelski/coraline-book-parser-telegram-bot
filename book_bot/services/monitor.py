from __future__ import annotations

import asyncio
import html
import io
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import BufferedInputFile

try:
    from PIL import Image
except ImportError:
    Image = None  # type: ignore[assignment]

from book_bot.config import settings
from book_bot.db import Database
from book_bot.models import (
    BookOffer,
    ScraperSiteReport,
    format_logged_url_with_web_link,
    format_source_label,
    sanitize_url_for_telegram,
)
from book_bot.scrapers.base import BaseBookScraper
from book_bot.scrapers.belarus import AyByScraper, KufarScraper, OnlinerBaraholkaScraper
from book_bot.scrapers.europe import (
    EU_GENERIC_BOARD_CONFIGS,
    AbeBooksGroupScraper,
    BooklookerScraper,
    EbayBooksScraper,
    GenericLinkBoardScraper,
    KleinanzeigenScraper,
    SsComRssScraper,
)
from book_bot.scrapers.olx_group import OlxBooksScraper
from book_bot.scrapers.poland import AllegroApiBooksScraper, AllegroLokalnieBooksScraper
from book_bot.scrapers.russia import (
    AlibRuScraper,
    AvitoScraper,
    FarpostScraper,
    KnizkinDomScraper,
    LiveLibBookswapScraper,
    MeshokScraper,
    RuslaniaScraper,
)
from book_bot.scrapers.vinted_group import VintedBooksScraper
from book_bot.services.currency import currency_converter
from book_bot.services.detail_fetcher import enrich_offer_with_detail
from book_bot.services.http_client import http_client

logger = logging.getLogger(__name__)


PROBABILITY_BADGES: dict[str, str] = {
    "VERY_HIGH": "🔴 ОЧЕНЬ ВЫСОКАЯ",
    "HIGH": "🟠 ВЫСОКАЯ",
    "MEDIUM": "🟡 СРЕДНЯЯ",
    "LOW": "⚪ НИЗКАЯ",
}

MATCH_BADGES: dict[str, str] = {
    "EXACT_ISBN": "🎯 ТОЧНЫЙ ISBN",
    "EDITION_HINT": "📘 СОВПАДЕНИЕ ИЗДАНИЯ (2009/Астрель/мягк.)",
    "CANDIDATE": "🔎 КАНДИДАТ (проверить обложку по фото)",
    "TYPO_CANDIDATE": "🔤 ОПЕЧАТКА «Каролина» (проверить фото)",
}


async def _download_offer_photo_jpeg(offer: BookOffer) -> Optional[bytes]:
    if not offer.image_url:
        return None
    is_ru_proxy = offer.source in ("avito.ru", "alib.ru", "meshok.net")
    is_eu_proxy = offer.source in ("knizkindom.pl", "aukro.cz", "sena.lt", "booklooker.de")
    status, raw, _ = await http_client.get_bytes(
        offer.image_url,
        headers={"Referer": offer.url},
        prefer_ru_proxy=is_ru_proxy,
        use_proxy=is_eu_proxy,
    )
    if status != 200 or not raw:
        return None
    if Image is not None:
        try:
            with Image.open(io.BytesIO(raw)) as img:
                if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                    rgba = img.convert("RGBA")
                    bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                    rgb = Image.alpha_composite(bg, rgba).convert("RGB")
                else:
                    rgb = img.convert("RGB")
                rgb.thumbnail((1600, 1600))
                out = io.BytesIO()
                rgb.save(out, format="JPEG", quality=88)
                return out.getvalue()
        except Exception as exc:
            logger.debug("Pillow failed decoding image for %s: %s", offer.url, exc)
            return None
    if raw.startswith(b"\xff\xd8\xff") or raw.startswith(b"\x89PNG"):
        return raw
    return None


def _format_cadence(minutes: int) -> str:
    if minutes >= 10080 and minutes % 1440 == 0:
        return f"{minutes // 1440}d"
    if minutes >= 1440 and minutes % 1440 == 0:
        return f"{minutes // 1440}d"
    if minutes >= 60 and minutes % 60 == 0:
        return f"{minutes // 60}h"
    return f"{minutes}m"


def build_offer_alert_text(offer: BookOffer, *, max_len: int = 1024) -> str:
    prob_badge = PROBABILITY_BADGES.get(offer.probability_level, "⚪ НИЗКАЯ")
    first_line = (
        f"{prob_badge} — <b>Вероятность: {html.escape(offer.probability_label_ru)} "
        f"({offer.probability_score}/100)</b>"
    )
    safe_url = sanitize_url_for_telegram(offer.url)
    site_line = f"🌐 <a href=\"{safe_url}\"><b>{html.escape(offer.source)}</b></a> ({html.escape(offer.region)})"
    badge = MATCH_BADGES.get(offer.match_level, "📖 НАХОДКА")
    price_drop_note = ""
    if (
        offer.previous_price_pln is not None
        and offer.item_price_pln is not None
        and offer.item_price_pln < offer.previous_price_pln
    ):
        price_drop_note = (
            f"\n📉 <b>Цена снижена:</b> {offer.previous_price_pln:.2f} → {offer.item_price_pln:.2f} PLN"
        )

    def _render(snippet_limit: int, include_signals: bool) -> str:
        signals_lines: list[str] = []
        if include_signals:
            if offer.positive_signals:
                signals_lines.append(f"✅ Совпадения: {html.escape(', '.join(offer.positive_signals[:5]))}")
            if offer.negative_signals:
                signals_lines.append(f"⚠️ Риски: {html.escape(', '.join(offer.negative_signals[:4]))}")
        if offer.detail_snippet and snippet_limit > 0:
            raw_snip = offer.detail_snippet[:snippet_limit].strip()
            if len(offer.detail_snippet) > snippet_limit:
                raw_snip += "…"
            signals_lines.append(f"📝 Детали: <i>{html.escape(raw_snip)}</i>")
        elif offer.detail_fetch_failed:
            signals_lines.append(
                "⚠️ <i>Страница объявления не загрузилась — показаны базовые данные выдачи.</i>"
            )
        extra_block = ("\n" + "\n".join(signals_lines)) if signals_lines else ""
        return (
            f"{first_line}\n"
            f"{site_line}\n\n"
            f"<b>{badge}</b>\n"
            f"📚 <b>{html.escape(offer.title)}</b>\n"
            f"💰 Цена: <b>{html.escape(offer.formatted_price)}</b>{price_drop_note}\n"
            f"📍 Локация: {html.escape(offer.location or offer.region)}\n"
            f"🔍 По запросу: <code>{html.escape(offer.query_used or '-')}</code>\n"
            f"🧩 Оценка: {html.escape(offer.match_reason[:140])}"
            f"{extra_block}"
        )

    for s_lim, inc_sig in ((220, True), (110, True), (0, True), (0, False)):
        candidate = _render(s_lim, inc_sig)
        if len(candidate) <= max_len:
            return candidate
    return _render(0, False)[:max_len]


class WorkflowSessionStats:
    """Tracks per-site and overall attempt success statistics across a 3-hour workflow."""

    def __init__(self, base_interval_minutes: int = 5, window_minutes: Optional[int] = None) -> None:
        self.base_interval_minutes = base_interval_minutes
        self.window_minutes = window_minutes
        self.total_passes: int = 0
        self.failed_passes: int = 0
        self.total_site_attempts: int = 0
        self.total_site_succeeded: int = 0
        self._site_stats: dict[str, dict[str, object]] = {}

    @property
    def passed_passes(self) -> int:
        return self.total_passes - self.failed_passes

    def record_pass(self, reports: list[ScraperSiteReport]) -> None:
        self.total_passes += 1
        if any(not (r.success and not r.skipped) for r in reports):
            self.failed_passes += 1

        for rep in reports:
            is_ok = rep.success and not rep.skipped
            self.total_site_attempts += 1
            if is_ok:
                self.total_site_succeeded += 1

            entry = self._site_stats.setdefault(
                rep.source,
                {
                    "region": rep.region,
                    "interval": rep.interval_minutes,
                    "attempts": 0,
                    "succeeded": 0,
                    "failed": 0,
                    "offers_found": 0,
                    "new_books_found": 0,
                    "last_error": "",
                },
            )
            entry["attempts"] = int(entry["attempts"]) + 1
            if is_ok:
                entry["succeeded"] = int(entry["succeeded"]) + 1
            else:
                entry["failed"] = int(entry["failed"]) + 1
                if rep.skipped:
                    entry["last_error"] = f"SKIPPED: {rep.skip_reason or 'disabled'}"
                elif rep.error_message:
                    entry["last_error"] = rep.error_message
            entry["offers_found"] = int(entry["offers_found"]) + (len(rep.offers) if not rep.skipped else 0)
            entry["new_books_found"] = int(entry["new_books_found"]) + (int(rep.new_offers_count) if not rep.skipped else 0)

    def get_site_rows(self) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        for site, s in self._site_stats.items():
            att = int(s["attempts"])
            suc = int(s["succeeded"])
            rate = (suc / att * 100.0) if att else 0.0
            rows.append(
                {
                    "site": site,
                    "region": s["region"],
                    "interval": s["interval"],
                    "attempts": att,
                    "succeeded": suc,
                    "failed": int(s["failed"]),
                    "success_rate": rate,
                    "offers_found": int(s["offers_found"]),
                    "new_books_found": int(s["new_books_found"]),
                    "last_error": str(s["last_error"]),
                }
            )
        rows.sort(key=lambda r: (str(r["site"]).lower(), -float(r["success_rate"]), -int(r["attempts"])))
        return rows

    def format_text_summary(self) -> str:
        window_lbl = f"{self.window_minutes}m window" if self.window_minutes else "workflow session"
        pass_rate = (self.passed_passes / self.total_passes * 100.0) if self.total_passes else 0.0
        attempt_rate = (
            (self.total_site_succeeded / self.total_site_attempts * 100.0)
            if self.total_site_attempts
            else 0.0
        )
        rows = self.get_site_rows()
        ok_sites = [f"{r['site']} (books={r['offers_found']}, new={r['new_books_found']})" for r in rows if int(r["succeeded"]) > 0]
        err_sites = [f"{r['site']} ({r['failed']}/{r['attempts']} err: {r['last_error'] or 'failed'})" for r in rows if int(r["failed"]) > 0]
        lines: list[str] = [
            "=" * 92,
            f"📊 WORKFLOW SESSION SUMMARY ({window_lbl}, base tick {self.base_interval_minutes} min)",
            "=" * 92,
            f"OVERALL PASSES        : {self.passed_passes}/{self.total_passes} passed ({pass_rate:.1f}%)",
            f"ALL SITES COMBINED    : {self.total_site_succeeded}/{self.total_site_attempts} attempts succeeded ({attempt_rate:.1f}%)",
            f"READABLE SITES        : {len(ok_sites)}/{len(rows)} ({', '.join(str(r['site']) for r in rows if int(r['succeeded']) > 0) or 'нет'})",
            f"SITES WITH ERRORS     : {len(err_sites)} ({', '.join(str(r['site']) for r in rows if int(r['failed']) > 0) or 'нет'})",
            "",
            "PER-SITE ATTEMPTS SUMMARY:",
        ]
        for idx, r in enumerate(rows, start=1):
            cad = _format_cadence(int(r["interval"]))
            lines.append(
                f"  {idx:2d}) {str(r['site']):<22} [{str(r['region']):<12} | {cad:>3s}] : "
                f"{int(r['succeeded']):2d}/{int(r['attempts']):<2d} succeeded ({float(r['success_rate']):5.1f}%) "
                f"| offers={int(r['offers_found'])} | new={int(r['new_books_found'])}"
            )
        lines.append("=" * 92)
        return "\n".join(lines)

    def format_markdown_summary(self) -> str:
        pass_rate = (self.passed_passes / self.total_passes * 100.0) if self.total_passes else 0.0
        attempt_rate = (
            (self.total_site_succeeded / self.total_site_attempts * 100.0)
            if self.total_site_attempts
            else 0.0
        )
        lines: list[str] = [
            f"## 📊 Coraline Book Tracker — Session Summary (base {self.base_interval_minutes}m)",
            "",
            f"- **Passes without errors:** {self.passed_passes}/{self.total_passes} ({pass_rate:.1f}%)",
            f"- **All site attempts combined:** {self.total_site_succeeded}/{self.total_site_attempts} ({attempt_rate:.1f}%)",
            "",
            "| Site | Region | Cadence | Succeeded / Attempts | Success Rate | Offers Seen | New Books |",
            "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
        ]
        for r in self.get_site_rows():
            cad = _format_cadence(int(r["interval"]))
            lines.append(
                f"| `{r['site']}` | {r['region']} | {cad} | "
                f"{r['succeeded']}/{r['attempts']} | {float(r['success_rate']):.1f}% | {r['offers_found']} | {r['new_books_found']} |"
            )
        return "\n".join(lines) + "\n"


def build_default_scrapers() -> list[BaseBookScraper]:
    scrapers: list[BaseBookScraper] = [
        # Belarus
        KufarScraper(),
        AyByScraper(),
        OnlinerBaraholkaScraper(),
        # Poland
        OlxBooksScraper(
            domain="olx.pl",
            region="PL",
            queries=("Коралина", "Koralina Gaiman", "Coraline", "9785170596270"),
            default_currency="PLN",
            category_id=751,
        ),
        VintedBooksScraper(
            domain="vinted.pl",
            region="PL / CEE",
            default_currency="PLN",
            queries=("Коралина", "Koralina Gaiman", "9785170596270"),
        ),
        AllegroLokalnieBooksScraper(),
        AllegroApiBooksScraper(),
        KnizkinDomScraper(),
        # Russia (fast + medium + optional WAF-gated)
        AvitoScraper(),
        FarpostScraper(),
        LiveLibBookswapScraper(),
        AlibRuScraper(),
        MeshokScraper(),
        # CIS
        OlxBooksScraper(
            domain="olx.kz",
            region="CIS (KZ)",
            queries=("Коралина", "9785170596270"),
            default_currency="KZT",
        ),
        OlxBooksScraper(
            domain="olx.ua",
            region="CIS (UA)",
            queries=("Коралина", "9785170596270"),
            default_currency="UAH",
        ),
        # Europe & Global
        VintedBooksScraper(
            domain="vinted.de",
            region="EU (West)",
            default_currency="EUR",
            queries=("Коралина", "Koralina Gaiman"),
        ),
        VintedBooksScraper(
            domain="vinted.co.uk",
            region="UK",
            default_currency="GBP",
            queries=("Коралина", "Coraline Russian"),
        ),
        KleinanzeigenScraper(),
        EbayBooksScraper(domain="ebay.de", region="EU (DE)", default_currency="EUR"),
        EbayBooksScraper(domain="ebay.pl", region="EU (PL)", default_currency="PLN"),
        AbeBooksGroupScraper(domain="abebooks.com", region="GLOBAL", default_currency="USD"),
        AbeBooksGroupScraper(domain="zvab.com", region="EU (DACH)", default_currency="EUR"),
        BooklookerScraper(),
        RuslaniaScraper(),
        SsComRssScraper(),
    ]
    for cfg in EU_GENERIC_BOARD_CONFIGS:
        scrapers.append(GenericLinkBoardScraper(cfg))
    return scrapers


class CoralineMonitorService:
    """Coordinates multi-site scheduled scraping, logging, deduplication, and Telegram alerts."""

    def __init__(self, db: Database, bot: Optional[Bot] = None) -> None:
        self.db = db
        self.bot = bot
        self.scrapers: list[BaseBookScraper] = build_default_scrapers()
        self.last_run_reports: list[ScraperSiteReport] = []
        self.last_run_failed_sites_count: int = 0
        self.last_run_summary: str = ""

    def select_due_scrapers(
        self,
        tick_index: int = 0,
        base_interval_minutes: int = 5,
        force_all: bool = False,
    ) -> list[BaseBookScraper]:
        if force_all or tick_index <= 0:
            return list(self.scrapers)
        elapsed_min = tick_index * max(1, base_interval_minutes)
        return [
            sc for sc in self.scrapers if (elapsed_min % max(1, sc.interval_minutes)) == 0
        ]

    async def select_due_scrapers_persistent(
        self,
        *,
        base_interval_minutes: int = 5,
        force_all: bool = False,
        now_utc: Optional[datetime] = None,
    ) -> list[BaseBookScraper]:
        """Select due scrapers using persisted per-site timestamps so 30m/1d/7d cadences survive restarts."""
        if force_all:
            return list(self.scrapers)
        now = now_utc or datetime.now(timezone.utc)
        last_map = await self.db.get_last_attempt_map()
        base_min = max(1, base_interval_minutes)
        due: list[BaseBookScraper] = []
        for sc in self.scrapers:
            interval = max(1, sc.interval_minutes)
            if interval <= base_min:
                due.append(sc)
                continue
            last_dt = last_map.get(sc.source_name)
            if last_dt is None:
                due.append(sc)
                continue
            elapsed_sec = (now - last_dt).total_seconds()
            if elapsed_sec >= (interval - 1) * 60:
                due.append(sc)
        return due

    async def run_scan_pass(
        self,
        *,
        tick_index: int = 0,
        base_interval_minutes: int = 5,
        force_all: bool = False,
    ) -> tuple[list[BookOffer], list[ScraperSiteReport], int]:
        started_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        http_client.clear_cache()
        await currency_converter.refresh_if_needed()

        due = await self.select_due_scrapers_persistent(
            base_interval_minutes=base_interval_minutes,
            force_all=force_all,
        )
        reports = list(await asyncio.gather(*(sc.scrape_with_report() for sc in due)))
        await self.db.mark_sites_attempted([r.source for r in reports])

        seen_keys = await self.db.get_seen_keys()
        rejected_keys = await self.db.get_rejected_keys()
        detail_sem = asyncio.Semaphore(4)

        async def _enrich_bounded(off: BookOffer) -> tuple[BookOffer, bool]:
            async with detail_sem:
                return await enrich_offer_with_detail(off)

        # Enrich only newly spotted listing IDs (cached IDs skip detail fetches)
        new_tasks: list[tuple[ScraperSiteReport, list[BookOffer], asyncio.Task[list[tuple[BookOffer, bool]]]]] = []
        for rep in reports:
            if rep.skipped or not rep.offers:
                continue
            cached_list: list[BookOffer] = []
            fresh_list: list[BookOffer] = []
            for off in rep.offers:
                key = (off.source, off.external_id)
                if key in rejected_keys:
                    continue
                if key in seen_keys:
                    cached_list.append(off)
                else:
                    fresh_list.append(off)
            rep.cached_offers_count = len(cached_list)
            if fresh_list:
                async def _run_batch(items: list[BookOffer]) -> list[tuple[BookOffer, bool]]:
                    return list(await asyncio.gather(*(_enrich_bounded(it) for it in items)))

                new_tasks.append((rep, cached_list, asyncio.create_task(_run_batch(fresh_list))))
            else:
                rep.new_offers_count = 0
                rep.offers = cached_list

        for rep, cached_list, task in new_tasks:
            results = await task
            kept_new: list[BookOffer] = []
            for enriched_off, accepted in results:
                if accepted:
                    kept_new.append(enriched_off)
                else:
                    await self.db.mark_rejected_seen(enriched_off, enriched_off.match_reason)
            rep.new_offers_count = len(kept_new)
            rep.offers = cached_list + kept_new

        all_offers: list[BookOffer] = []
        for rep in reports:
            if not rep.skipped:
                all_offers.extend(rep.offers)

        new_alerts_total = 0
        subscribers = await self.db.list_subscribers()

        for offer in all_offers:
            prev_pln = await self.db.upsert_offer(offer)
            offer.previous_price_pln = prev_pln
            if self.bot and subscribers:
                for chat_id in subscribers:
                    if await self.db.should_notify_offer(chat_id, offer):
                        sent = await self._send_offer_alert(chat_id, offer)
                        if sent:
                            await self.db.mark_offer_notified(chat_id, offer)
                            new_alerts_total += 1
                            await asyncio.sleep(0.35)

        finished_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        summary_text = await self._finalize_pass_logs(
            started_at=started_at,
            finished_at=finished_at,
            tick_index=tick_index,
            reports=reports,
            total_offers=len(all_offers),
            new_alerts=new_alerts_total,
        )
        self.last_run_summary = summary_text
        return all_offers, reports, new_alerts_total

    async def _send_offer_alert(self, chat_id: int, offer: BookOffer) -> bool:
        if not self.bot:
            return False

        if offer.image_url:
            caption = build_offer_alert_text(offer, max_len=1024)
            img_bytes = await _download_offer_photo_jpeg(offer)
            photo_candidates: list[object] = []
            if img_bytes:
                photo_candidates.append(BufferedInputFile(img_bytes, filename="coraline_offer.jpg"))
            safe_img_url = sanitize_url_for_telegram(offer.image_url)
            if safe_img_url.startswith(("http://", "https://")):
                photo_candidates.append(safe_img_url)

            for photo_payload in photo_candidates:
                for attempt in range(2):
                    try:
                        await self.bot.send_photo(
                            chat_id=chat_id,
                            photo=photo_payload,
                            caption=caption,
                            parse_mode="HTML",
                            has_spoiler=True,
                        )
                        return True
                    except TelegramRetryAfter as exc:
                        await asyncio.sleep(float(exc.retry_after) + 1.0)
                    except Exception as exc:
                        logger.warning(
                            "Failed sending Telegram photo for %s (%s, attempt %d): %s",
                            offer.source,
                            offer.external_id,
                            attempt + 1,
                            exc,
                        )
                        break

        msg = build_offer_alert_text(offer, max_len=4000)
        for attempt in range(3):
            try:
                await self.bot.send_message(
                    chat_id=chat_id,
                    text=msg,
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                )
                return True
            except TelegramRetryAfter as exc:
                await asyncio.sleep(float(exc.retry_after) + 1.0)
            except Exception as exc:
                logger.warning("Failed sending Telegram alert (attempt %d): %s", attempt + 1, exc)
                await asyncio.sleep(1.5)
        return False

    async def _finalize_pass_logs(
        self,
        *,
        started_at: str,
        finished_at: str,
        tick_index: int,
        reports: list[ScraperSiteReport],
        total_offers: int,
        new_alerts: int,
    ) -> str:
        succeeded = [r for r in reports if r.success and not r.skipped]
        failed = [r for r in reports if (not r.success) or r.skipped]
        skipped_as_fail = [r for r in reports if r.skipped]

        self.last_run_reports = list(reports)
        self.last_run_failed_sites_count = len(failed)

        overall_status = (
            "SUCCESS"
            if not failed
            else f"FAILED ({len(failed)}/{len(reports)} sites failed)"
        )
        lines: list[str] = [
            "=" * 92,
            f"SCAN PASS #{tick_index + 1} | {started_at} -> {finished_at}",
            f"STATUS   : {overall_status}",
            f"SUMMARY  : OK={len(succeeded)}/{len(reports)} | FAILED={len(failed)} (skipped_as_fail={len(skipped_as_fail)}) | OFFERS={total_offers} | ALERTS={new_alerts}",
            "=" * 92,
        ]

        if succeeded:
            lines.append("SUCCEEDED SITES & SCRAPED QUERY URLS:")
            for r in succeeded:
                lines.append(
                    f"  [OK]          {r.source:<22} ({r.region:<12}, {_format_cadence(r.interval_minutes):>3s}) "
                    f"| found={len(r.offers):<3} (new={r.new_offers_count}, cached={r.cached_offers_count}) "
                    f"| {r.duration_sec:.1f}s"
                )
                for u in r.urls_scraped:
                    lines.append(f"                  ↳ {format_logged_url_with_web_link(u)}")
                for off in r.offers:
                    lines.append(f"                  • {off.format_log_item_line()}")

        if failed:
            lines.append("")
            lines.append("FAILED SITES & SCRAPED QUERY URLS:")
            for r in failed:
                tag = "[FAILED/SKIP]" if r.skipped else "[FAILED]     "
                err_txt = f"SKIPPED: {r.skip_reason or 'disabled'}" if r.skipped else (r.error_message or "unknown")
                lines.append(
                    f"  {tag} {r.source:<22} ({r.region:<12}, {_format_cadence(r.interval_minutes):>3s}) "
                    f"| err={err_txt} | {r.duration_sec:.1f}s"
                )
                for u in r.urls_scraped:
                    lines.append(f"                  ↳ {format_logged_url_with_web_link(u)}")

        lines.append("")
        lines.append(
            "ИТОГО ЗА ПРОГОН — ПРОЧИТАНЫ ({}): {}".format(
                len(succeeded),
                ", ".join(f"{r.source} ({len(r.offers)})" for r in succeeded) or "нет",
            )
        )
        lines.append(
            "ИТОГО ЗА ПРОГОН — ОШИБКИ ({}): {}".format(
                len(failed),
                ", ".join(
                    f"{r.source} [SKIPPED: {r.skip_reason}]" if r.skipped else f"{r.source} [{r.error_message or 'err'}]"
                    for r in failed
                )
                or "нет",
            )
        )
        lines.append("=" * 92)
        summary_text = "\n".join(lines)
        print(summary_text, flush=True)

        compact_log_entry = _build_compact_pass_log(
            started_at=started_at,
            finished_at=finished_at,
            tick_index=tick_index,
            overall_status=overall_status,
            succeeded=succeeded,
            failed=failed,
            skipped_as_fail=skipped_as_fail,
            total_offers=total_offers,
            new_alerts=new_alerts,
        )
        try:
            log_file = Path(self.db.db_path).parent / "scraper_runs.log"
            log_file.parent.mkdir(parents=True, exist_ok=True)
            with log_file.open("a", encoding="utf-8") as fh:
                fh.write(compact_log_entry + "\n\n")
            rotate_run_log(
                log_file,
                retention_days=settings.log_retention_days,
                max_bytes=settings.max_run_log_bytes,
            )
        except Exception as exc:
            logger.debug("Failed writing scraper_runs.log: %s", exc)

        await self.db.record_scan_run(
            started_at=started_at,
            finished_at=finished_at,
            overall_status=overall_status,
            reports=reports,
            total_offers_found=total_offers,
            new_offers_notified=new_alerts,
            summary_log=summary_text,
        )
        return summary_text


def _build_compact_pass_log(
    *,
    started_at: str,
    finished_at: str,
    tick_index: int,
    overall_status: str,
    succeeded: list[ScraperSiteReport],
    failed: list[ScraperSiteReport],
    skipped_as_fail: list[ScraperSiteReport],
    total_offers: int,
    new_alerts: int,
) -> str:
    """Build a concise per-pass entry for `scraper_runs.log` without repeating cached listings."""
    lines = [
        "=" * 92,
        f"SCAN PASS #{tick_index + 1} | {started_at} -> {finished_at}",
        f"STATUS   : {overall_status}",
        f"SUMMARY  : OK={len(succeeded)}/{len(succeeded) + len(failed)} | FAILED={len(failed)} (skipped_as_fail={len(skipped_as_fail)}) | OFFERS={total_offers} | ALERTS={new_alerts}",
    ]
    if failed:
        for r in failed:
            tag = "[FAILED/SKIP]" if r.skipped else "[FAILED]     "
            err_txt = f"SKIPPED: {r.skip_reason or 'disabled'}" if r.skipped else (r.error_message or "unknown")
            lines.append(f"  {tag} {r.source:<22} | err={err_txt[:180]}")
    lines.append(
        "ИТОГО ЗА ПРОГОН — ПРОЧИТАНЫ ({}): {}".format(
            len(succeeded),
            ", ".join(f"{r.source} ({len(r.offers)})" for r in succeeded) or "нет",
        )
    )
    lines.append(
        "ИТОГО ЗА ПРОГОН — ОШИБКИ ({}): {}".format(
            len(failed),
            ", ".join(
                f"{r.source} [SKIPPED: {r.skip_reason}]" if r.skipped else f"{r.source} [{(r.error_message or 'err')[:120]}]"
                for r in failed
            )
            or "нет",
        )
    )
    lines.append("=" * 92)
    return "\n".join(lines)


def rotate_run_log(
    log_file: Path,
    retention_days: int = 30,
    max_bytes: int = 10 * 1024 * 1024,
) -> None:
    """Drop log blocks older than `retention_days` and cap `scraper_runs.log` at `max_bytes`."""
    if not log_file.exists():
        return
    try:
        raw = log_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    if not raw.strip():
        return

    cutoff_date = (datetime.now(timezone.utc) - timedelta(days=max(1, retention_days))).date()
    block_split_re = re.compile(r"(?=^(?:={20,}|📊 WORKFLOW SESSION SUMMARY))", re.MULTILINE)
    blocks = [b for b in block_split_re.split(raw) if b.strip()]
    if not blocks:
        blocks = [raw]

    date_re = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
    kept: list[str] = []
    for block in blocks:
        m = date_re.search(block[:400])
        if m:
            try:
                block_date = datetime.strptime(m.group(1), "%Y-%m-%d").date()
                if block_date < cutoff_date:
                    continue
            except ValueError:
                pass
        kept.append(block.rstrip())

    content = ("\n\n".join(kept) + "\n\n") if kept else ""
    encoded = content.encode("utf-8")
    if len(encoded) > max_bytes:
        target_bytes = int(max_bytes * 0.8)
        tail_str = encoded[-target_bytes:].decode("utf-8", errors="ignore")
        idx = tail_str.find("\n" + "=" * 20)
        if idx != -1:
            tail_str = tail_str[idx + 1 :]
        else:
            nl = tail_str.find("\n")
            if nl != -1:
                tail_str = tail_str[nl + 1 :]
        content = tail_str.lstrip("\n")

    if content == raw:
        return

    tmp_path = log_file.with_name(f"{log_file.name}.tmp")
    tmp_path.write_text(content, encoding="utf-8")
    os.replace(tmp_path, log_file)
