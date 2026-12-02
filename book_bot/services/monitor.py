from __future__ import annotations

import asyncio
import html
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter

from book_bot.db import Database
from book_bot.models import BookOffer, ScraperSiteReport, format_source_label, sanitize_url_for_telegram
from book_bot.scrapers.base import BaseBookScraper
from book_bot.scrapers.belarus import AyByScraper, KufarScraper, OnlinerBaraholkaScraper
from book_bot.scrapers.europe import (
    EU_GENERIC_BOARD_CONFIGS,
    AbeBooksGroupScraper,
    BooklookerScraper,
    EbayBooksScraper,
    GenericLinkBoardScraper,
    KleinanzeigenScraper,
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
from book_bot.services.http_client import http_client

logger = logging.getLogger(__name__)


MATCH_BADGES: dict[str, str] = {
    "EXACT_ISBN": "🎯 ТОЧНЫЙ ISBN",
    "EDITION_HINT": "📘 СОВПАДЕНИЕ ИЗДАНИЯ (2009/Астрель/мягк.)",
    "CANDIDATE": "🔎 КАНДИДАТ (проверить обложку по фото)",
    "TYPO_CANDIDATE": "🔤 ОПЕЧАТКА «Каролина» (проверить фото)",
}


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
        active = [r for r in reports if not r.skipped]
        if any(not r.success for r in active):
            self.failed_passes += 1

        for rep in active:
            self.total_site_attempts += 1
            if rep.success:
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
                },
            )
            entry["attempts"] = int(entry["attempts"]) + 1
            if rep.success:
                entry["succeeded"] = int(entry["succeeded"]) + 1
            else:
                entry["failed"] = int(entry["failed"]) + 1
            entry["offers_found"] = int(entry["offers_found"]) + len(rep.offers)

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
                }
            )
        rows.sort(key=lambda r: (-float(r["success_rate"]), -int(r["attempts"]), str(r["site"])))
        return rows

    def format_text_summary(self) -> str:
        window_lbl = f"{self.window_minutes}m window" if self.window_minutes else "workflow session"
        pass_rate = (self.passed_passes / self.total_passes * 100.0) if self.total_passes else 0.0
        attempt_rate = (
            (self.total_site_succeeded / self.total_site_attempts * 100.0)
            if self.total_site_attempts
            else 0.0
        )
        lines: list[str] = [
            "=" * 92,
            f"📊 3-HOUR WORKFLOW SUMMARY ({window_lbl}, base tick {self.base_interval_minutes} min)",
            "=" * 92,
            f"OVERALL PASSES        : {self.passed_passes}/{self.total_passes} passed ({pass_rate:.1f}%)",
            f"ALL SITES COMBINED    : {self.total_site_succeeded}/{self.total_site_attempts} attempts succeeded ({attempt_rate:.1f}%)",
            "",
            "PER-SITE ATTEMPTS SUMMARY:",
        ]
        for idx, r in enumerate(self.get_site_rows(), start=1):
            lines.append(
                f"  {idx:2d}) {str(r['site']):<22} [{str(r['region']):<12} | {int(r['interval']):>2d}m] : "
                f"{int(r['succeeded']):2d}/{int(r['attempts']):<2d} succeeded ({float(r['success_rate']):5.1f}%) "
                f"| offers={int(r['offers_found'])}"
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
            "| Site | Region | Cadence | Succeeded / Attempts | Success Rate | Offers Seen |",
            "| --- | --- | ---: | ---: | ---: | ---: |",
        ]
        for r in self.get_site_rows():
            lines.append(
                f"| `{r['site']}` | {r['region']} | {r['interval']}m | "
                f"{r['succeeded']}/{r['attempts']} | {float(r['success_rate']):.1f}% | {r['offers_found']} |"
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

        due = self.select_due_scrapers(
            tick_index=tick_index,
            base_interval_minutes=base_interval_minutes,
            force_all=force_all,
        )
        reports = list(await asyncio.gather(*(sc.scrape_with_report() for sc in due)))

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
        badge = MATCH_BADGES.get(offer.match_level, "📖 НАХОДКА")
        src_lbl = html.escape(format_source_label(offer.source))
        safe_url = sanitize_url_for_telegram(offer.url)
        price_drop_note = ""
        if (
            offer.previous_price_pln is not None
            and offer.item_price_pln is not None
            and offer.item_price_pln < offer.previous_price_pln
        ):
            price_drop_note = (
                f"\n📉 <b>Цена снижена:</b> {offer.previous_price_pln:.2f} → {offer.item_price_pln:.2f} PLN"
            )

        msg = (
            f"<b>{badge}</b>\n\n"
            f"📚 <b>{html.escape(offer.title)}</b>\n"
            f"🌐 Площадка: <b>{src_lbl}</b> ({html.escape(offer.region)})\n"
            f"💰 Цена: <b>{html.escape(offer.formatted_price)}</b>{price_drop_note}\n"
            f"📍 Локация: {html.escape(offer.location or offer.region)}\n"
            f"🔍 По запросу: <code>{html.escape(offer.query_used or '-')}</code>\n"
            f"🧩 Причина: {html.escape(offer.match_reason)}\n"
            f"🔗 <a href=\"{safe_url}\">Открыть объявление</a>"
        )
        for attempt in range(3):
            try:
                await self.bot.send_message(
                    chat_id=chat_id,
                    text=msg,
                    parse_mode="HTML",
                    disable_web_page_preview=False,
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
        active = [r for r in reports if not r.skipped]
        succeeded = [r for r in active if r.success]
        failed = [r for r in active if not r.success]
        skipped = [r for r in reports if r.skipped]

        self.last_run_reports = list(reports)
        self.last_run_failed_sites_count = len(failed)

        overall_status = (
            "SUCCESS"
            if not failed
            else f"FAILED ({len(failed)}/{len(active)} sites failed)"
        )
        lines: list[str] = [
            "=" * 92,
            f"SCAN PASS #{tick_index + 1} | {started_at} -> {finished_at}",
            f"STATUS   : {overall_status}",
            f"SUMMARY  : OK={len(succeeded)}/{len(active)} | FAILED={len(failed)} | SKIPPED={len(skipped)} | OFFERS={total_offers} | ALERTS={new_alerts}",
            "=" * 92,
        ]

        if succeeded:
            lines.append("SUCCEEDED SITES:")
            for r in succeeded:
                lines.append(
                    f"  [OK]     {r.source:<22} ({r.region:<12}, {r.interval_minutes:>2d}m) "
                    f"| offers={len(r.offers):<3} | {r.duration_sec:.1f}s"
                )
                for off in r.offers:
                    lines.append(f"             • {off.format_log_item_line()}")

        if failed:
            lines.append("")
            lines.append("FAILED SITES:")
            for r in failed:
                lines.append(
                    f"  [FAILED] {r.source:<22} ({r.region:<12}, {r.interval_minutes:>2d}m) "
                    f"| err={r.error_message or 'unknown'} | {r.duration_sec:.1f}s"
                )
                for u in r.urls_scraped:
                    lines.append(f"             ↳ {u}")

        if skipped:
            lines.append("")
            lines.append("SKIPPED SITES (config-gated):")
            for r in skipped:
                lines.append(f"  [SKIP]   {r.source:<22} | {r.skip_reason}")

        lines.append("=" * 92)
        summary_text = "\n".join(lines)
        print(summary_text, flush=True)

        try:
            log_file = Path(self.db.db_path).parent / "scraper_runs.log"
            log_file.parent.mkdir(parents=True, exist_ok=True)
            with log_file.open("a", encoding="utf-8") as fh:
                fh.write(summary_text + "\n\n")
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
