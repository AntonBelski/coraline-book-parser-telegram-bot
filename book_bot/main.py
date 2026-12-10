from __future__ import annotations

import argparse
import asyncio
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Optional

from aiogram import Bot
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from book_bot.config import settings
from book_bot.db import Database
from book_bot.services.http_client import http_client
from book_bot.services.monitor import CoralineMonitorService, WorkflowSessionStats, rotate_run_log
from book_bot.telegram_bot import build_dispatcher

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
)
logger = logging.getLogger("book_bot.main")


async def drain_pending_telegram_updates(bot: Bot, dp) -> int:
    processed = 0
    offset: int | None = None
    try:
        while True:
            updates = await bot.get_updates(offset=offset, timeout=1, limit=50)
            if not updates:
                break
            for upd in updates:
                offset = upd.update_id + 1
                try:
                    await dp.feed_update(bot, upd)
                    processed += 1
                except Exception as exc:
                    logger.warning("Failed processing update %s: %s", upd.update_id, exc)
        if offset is not None:
            await bot.get_updates(offset=offset, timeout=1, limit=1)
    except Exception as exc:
        logger.warning("Error draining Telegram updates: %s", exc)
    return processed


async def sync_db_state_to_git(db: Optional[Database] = None) -> None:
    """Prune/compact SQLite & logs (30d retention) and atomically push to `origin/db-state`."""
    db_file = Path(settings.database_path)
    if not db_file.exists():
        return
    log_file = db_file.parent / "scraper_runs.log"

    try:
        active_db = db or Database(db_file)
        stats = await active_db.prune_and_compact(
            retention_days=settings.log_retention_days,
            max_db_bytes=settings.max_db_bytes,
        )
        rotate_run_log(
            log_file,
            retention_days=settings.log_retention_days,
            max_bytes=settings.max_run_log_bytes,
        )
        if stats["deleted_runs"] or stats["deleted_site_logs"] or stats["vacuumed"]:
            logger.info(
                "Compacted DB before sync: deleted_runs=%d, deleted_site_logs=%d, vacuumed=%d, db_bytes=%d",
                stats["deleted_runs"],
                stats["deleted_site_logs"],
                stats["vacuumed"],
                stats["db_bytes"],
            )
    except Exception as exc:
        logger.warning("Pre-sync DB/log compaction failed: %s", exc)

    def _push() -> None:
        idx_path = "/tmp/coraline_db_state_git_index"
        if os.path.exists(idx_path):
            try:
                os.remove(idx_path)
            except OSError:
                pass
        env = os.environ.copy()
        env["GIT_INDEX_FILE"] = idx_path
        env.setdefault("GIT_AUTHOR_NAME", "github-actions[bot]")
        env.setdefault("GIT_AUTHOR_EMAIL", "github-actions[bot]@users.noreply.github.com")
        env.setdefault("GIT_COMMITTER_NAME", "github-actions[bot]")
        env.setdefault("GIT_COMMITTER_EMAIL", "github-actions[bot]@users.noreply.github.com")

        files = [str(db_file)]
        log_file = db_file.parent / "scraper_runs.log"
        if log_file.exists():
            files.append(str(log_file))

        subprocess.run(["git", "add", "-f", *files], env=env, check=True, capture_output=True)
        tree_sha = subprocess.check_output(["git", "write-tree"], env=env, text=True).strip()
        commit_sha = subprocess.check_output(
            ["git", "commit-tree", tree_sha, "-m", "Update Coraline book tracker SQLite state and logs"],
            env=env,
            text=True,
        ).strip()
        subprocess.run(
            ["git", "push", "-f", "origin", f"{commit_sha}:refs/heads/db-state"],
            env=env,
            check=True,
            capture_output=True,
        )

    try:
        await asyncio.to_thread(_push)
        logger.info("Synced SQLite state and run logs to origin/db-state.")
    except Exception as exc:
        logger.warning("Git db-state sync skipped/failed: %s", exc)


async def run_once(sync_git_db: bool = False) -> None:
    db = Database(settings.database_path)
    await db.init()
    if settings.telegram_chat_id:
        await db.ensure_subscriber(settings.telegram_chat_id)

    bot: Bot | None = None
    if settings.telegram_bot_token and settings.telegram_bot_token != "your_telegram_bot_token_here":
        bot = Bot(token=settings.telegram_bot_token)

    monitor = CoralineMonitorService(db=db, bot=bot)
    try:
        if bot:
            dp = build_dispatcher(db, monitor)
            await drain_pending_telegram_updates(bot, dp)
        await monitor.run_scan_pass(tick_index=0, force_all=True)
        if sync_git_db:
            await sync_db_state_to_git(db)
    finally:
        print(http_client.format_api_calls_summary(), flush=True)
        if bot:
            await bot.session.close()

    if monitor.last_run_failed_sites_count > 0:
        logger.error(
            "Exiting with code 1 because %d website(s) failed during the run.",
            monitor.last_run_failed_sites_count,
        )
        sys.exit(1)


async def run_daemon(
    duration_minutes: Optional[int] = None,
    base_interval_minutes: Optional[int] = None,
    sync_git_db: bool = False,
) -> None:
    if not settings.telegram_bot_token or settings.telegram_bot_token == "your_telegram_bot_token_here":
        logger.error("TELEGRAM_BOT_TOKEN is not set!")
        sys.exit(1)

    db = Database(settings.database_path)
    await db.init()
    if settings.telegram_chat_id:
        await db.ensure_subscriber(settings.telegram_chat_id)

    bot = Bot(token=settings.telegram_bot_token)
    monitor = CoralineMonitorService(db=db, bot=bot)
    dp = build_dispatcher(db, monitor)

    effective_base = (
        base_interval_minutes
        if (base_interval_minutes and base_interval_minutes > 0)
        else settings.base_scan_interval_minutes
    )
    session_stats = WorkflowSessionStats(
        base_interval_minutes=effective_base,
        window_minutes=duration_minutes,
    )
    scan_lock = asyncio.Lock()
    git_sync_lock = asyncio.Lock()
    any_scan_failed = False
    tick_counter = 0

    loop = asyncio.get_running_loop()
    deadline_mono: Optional[float] = (
        loop.time() + duration_minutes * 60
        if (duration_minutes and duration_minutes > 0)
        else None
    )

    async def _sync_db_locked() -> None:
        if sync_git_db:
            async with git_sync_lock:
                await sync_db_state_to_git(db)

    async def _scheduled_pass(is_initial: bool = False) -> None:
        nonlocal any_scan_failed, tick_counter
        if not is_initial and deadline_mono is not None:
            remaining_sec = deadline_mono - loop.time()
            # Ensure enough margin so a pass never runs past the workflow deadline
            if remaining_sec < 90:
                logger.info(
                    "Skipping pass because only %.0fs remain before clean shutdown.",
                    max(0.0, remaining_sec),
                )
                return
        try:
            async with scan_lock:
                current_tick = tick_counter
                tick_counter += 1
                _, reports, _ = await monitor.run_scan_pass(
                    tick_index=current_tick,
                    base_interval_minutes=effective_base,
                    force_all=False,
                )
                session_stats.record_pass(reports)
                if monitor.last_run_failed_sites_count > 0:
                    any_scan_failed = True
                await _sync_db_locked()
        except asyncio.CancelledError:
            logger.info("Scheduled scan pass cancelled cleanly during shutdown.")
        except Exception as exc:
            logger.exception("Scheduled scan pass crashed unexpectedly: %s", exc)
            any_scan_failed = True

    scheduler = AsyncIOScheduler()
    scheduler.add_job(
        _scheduled_pass,
        trigger="interval",
        minutes=effective_base,
        id="book_scan_tick",
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()
    logger.info(
        "Scheduler started (window=%s min, base tick=%d min).",
        duration_minutes or "24/7",
        effective_base,
    )

    async def _initial_pass() -> None:
        await asyncio.sleep(2.0)
        await _scheduled_pass(is_initial=True)

    init_task = asyncio.create_task(_initial_pass())

    stop_requested = False
    stop_timer_task: Optional[asyncio.Task] = None
    if duration_minutes and duration_minutes > 0:
        async def _stop_after_duration() -> None:
            nonlocal stop_requested
            await asyncio.sleep(max(30, duration_minutes * 60 - 20))
            stop_requested = True
            logger.info("Reached --daemon-minutes=%d window; shutting down cleanly...", duration_minutes)
            try:
                if scheduler.running:
                    scheduler.shutdown(wait=False)
            except Exception:
                pass
            try:
                await asyncio.wait_for(asyncio.shield(scan_lock.acquire()), timeout=25.0)
                if scan_lock.locked():
                    scan_lock.release()
            except Exception:
                pass
            try:
                await dp.stop_polling()
            except Exception:
                pass

        stop_timer_task = asyncio.create_task(_stop_after_duration())

    try:
        polling_backoff = 5.0
        while not stop_requested:
            remaining: Optional[float] = None
            if deadline_mono is not None:
                remaining = deadline_mono - loop.time()
                if remaining <= 1.0:
                    break
            attempt_started = loop.time()
            try:
                coro = dp.start_polling(bot, handle_signals=duration_minutes is None)
                if remaining is not None:
                    await asyncio.wait_for(coro, timeout=remaining)
                else:
                    await coro
                break
            except asyncio.TimeoutError:
                break
            except TelegramRetryAfter as exc:
                if stop_requested:
                    break
                wait_sec = float(exc.retry_after) + 1.0
                if deadline_mono is not None:
                    rem = deadline_mono - loop.time()
                    if rem <= 2.0:
                        break
                    wait_sec = min(wait_sec, rem - 1.0)
                await asyncio.sleep(max(1.0, wait_sec))
            except (TelegramServerError, TelegramNetworkError) as exc:
                if stop_requested:
                    break
                if (loop.time() - attempt_started) > 60.0:
                    polling_backoff = 5.0
                wait_sec = polling_backoff
                if deadline_mono is not None:
                    rem = deadline_mono - loop.time()
                    if rem <= 2.0:
                        break
                    wait_sec = min(wait_sec, rem - 1.0)
                logger.warning("Transient Telegram API error (%s); retrying in %.0fs", exc, wait_sec)
                await asyncio.sleep(max(1.0, wait_sec))
                polling_backoff = min(polling_backoff * 2.0, 60.0)
    finally:
        if stop_timer_task and not stop_timer_task.done():
            stop_timer_task.cancel()
        if not init_task.done():
            try:
                await asyncio.wait_for(init_task, timeout=60.0)
            except Exception:
                pass
        try:
            if scheduler.running:
                scheduler.shutdown(wait=False)
        except Exception:
            pass

        session_summary_text = (
            session_stats.format_text_summary() if session_stats.total_passes > 0 else ""
        )
        if session_summary_text:
            try:
                log_file = Path(settings.database_path).parent / "scraper_runs.log"
                log_file.parent.mkdir(parents=True, exist_ok=True)
                with log_file.open("a", encoding="utf-8") as fh:
                    fh.write(session_summary_text + "\n\n")
                rotate_run_log(
                    log_file,
                    retention_days=settings.log_retention_days,
                    max_bytes=settings.max_run_log_bytes,
                )
            except Exception:
                pass

            gh_summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
            if gh_summary_path:
                try:
                    with open(gh_summary_path, "a", encoding="utf-8") as fh:
                        fh.write(session_stats.format_markdown_summary())
                except Exception:
                    pass

        await _sync_db_locked()
        print(http_client.format_api_calls_summary(), flush=True)
        if session_summary_text:
            print(session_summary_text, flush=True)
        await bot.session.close()

    if any_scan_failed:
        logger.error(
            "Exiting with code 1 because %d/%d pass(es) had at least one failed site.",
            session_stats.failed_passes,
            session_stats.total_passes,
        )
        sys.exit(1)


def main() -> None:
    parser = argparse.ArgumentParser(description="Coraline Book Tracker & Telegram Bot")
    parser.add_argument("--once", action="store_true", help="Run a single full scan pass and exit")
    parser.add_argument(
        "--daemon-minutes",
        type=int,
        default=None,
        help="Run Telegram polling + periodic scans for N minutes (e.g. 177 for 3h window)",
    )
    parser.add_argument(
        "--base-interval-minutes",
        type=int,
        default=None,
        help="Base tick interval in minutes (default: 5)",
    )
    parser.add_argument(
        "--sync-git-db",
        action="store_true",
        help="Sync SQLite DB and run logs to origin/db-state",
    )
    args = parser.parse_args()

    if args.once:
        asyncio.run(run_once(sync_git_db=args.sync_git_db))
    else:
        asyncio.run(
            run_daemon(
                duration_minutes=args.daemon_minutes,
                base_interval_minutes=args.base_interval_minutes,
                sync_git_db=args.sync_git_db,
            )
        )


if __name__ == "__main__":
    main()
