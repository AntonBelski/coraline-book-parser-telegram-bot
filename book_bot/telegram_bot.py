from __future__ import annotations

import html
from aiogram import Dispatcher, Router
from aiogram.filters import Command
from aiogram.types import Message

from book_bot.db import Database
from book_bot.models import format_source_label, sanitize_url_for_telegram
from book_bot.services.monitor import CoralineMonitorService


def build_dispatcher(db: Database, monitor: CoralineMonitorService) -> Dispatcher:
    router = Router()

    @router.message(Command("start", "help"))
    async def cmd_start(message: Message) -> None:
        if message.chat:
            await db.ensure_subscriber(message.chat.id)
        await message.answer(
            "📚 <b>Coraline Book Tracker</b>\n"
            "Отслеживаю б/у объявления о книге <b>Нил Гейман «Коралина»</b> "
            "(ISBN <code>978-5-17-059627-0</code> / <code>978-5-271-24001-0</code>, АСТ/Астрель 2009–2010).\n\n"
            "Команды:\n"
            "• /scan — запустить внеочередную проверку всех сайтов\n"
            "• /found — показать последние найденные предложения\n"
            "• /sites — список площадок и интервалов опроса",
            parse_mode="HTML",
        )

    @router.message(Command("sites"))
    async def cmd_sites(message: Message) -> None:
        lines = ["<b>🌐 Подключённые площадки и частота опроса:</b>"]
        for sc in monitor.scrapers:
            lines.append(
                f"• <code>{html.escape(sc.source_name)}</code> [{html.escape(sc.region)}] — каждые {sc.interval_minutes} мин"
            )
        await message.answer("\n".join(lines[:50]), parse_mode="HTML")

    @router.message(Command("found"))
    async def cmd_found(message: Message) -> None:
        rows = await db.get_recent_seen_offers(limit=12)
        if not rows:
            await message.answer("Пока подходящих объявлений не найдено.")
            return
        lines = ["<b>📖 Последние найденные предложения:</b>"]
        for r in rows:
            src = html.escape(format_source_label(r["source"]))
            title = html.escape(str(r["title"])[:80])
            price = (
                f"{r['item_price_original']:.2f} {r['currency_original']}"
                if r["item_price_original"]
                else "цена не указана"
            )
            url = sanitize_url_for_telegram(r["url"])
            lines.append(f"• [{r['match_level']}] <b>{src}</b>: <a href=\"{url}\">{title}</a> ({price})")
        await message.answer("\n".join(lines), parse_mode="HTML", disable_web_page_preview=True)

    @router.message(Command("scan"))
    async def cmd_scan(message: Message) -> None:
        if message.chat:
            await db.ensure_subscriber(message.chat.id)
        await message.answer("🔍 Запускаю проверку всех площадок...")
        offers, reports, alerts = await monitor.run_scan_pass(force_all=True)
        active = [r for r in reports if not r.skipped]
        ok_cnt = sum(1 for r in active if r.success)
        await message.answer(
            f"✅ Проверка завершена: успешно <b>{ok_cnt}/{len(active)}</b> площадок, "
            f"найдено <b>{len(offers)}</b> объявлений, отправлено новых алертов: <b>{alerts}</b>.",
            parse_mode="HTML",
        )

    dp = Dispatcher()
    dp.include_router(router)
    return dp
