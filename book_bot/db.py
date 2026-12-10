from __future__ import annotations

import json
import os
import aiosqlite
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from book_bot.models import BookOffer, ScraperSiteReport


def _compact_summary_log(summary_log: str, max_len: int = 600) -> str:
    """Keep concise pass header/status/error lines in SQLite while stdout keeps full logs."""
    if not summary_log:
        return ""
    keep_prefixes = (
        "SCAN PASS",
        "STATUS",
        "SUMMARY",
        "ИТОГО ЗА ПРОГОН — ОШИБКИ",
    )
    picked = [
        line.strip()
        for line in summary_log.splitlines()
        if line.strip().startswith(keep_prefixes)
    ]
    joined = "\n".join(picked) if picked else " ".join(summary_log.split())
    return joined[:max_len]


class Database:
    """Async SQLite storage for seen/notified Coraline listings and scan run statistics."""

    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    async def init(self) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("PRAGMA journal_mode=WAL;")
            await db.execute("PRAGMA synchronous=NORMAL;")

            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS subscribers (
                    chat_id INTEGER PRIMARY KEY,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                """
            )

            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS seen_offers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    title TEXT NOT NULL,
                    url TEXT NOT NULL,
                    match_level TEXT NOT NULL,
                    item_price_original REAL NULL,
                    currency_original TEXT NOT NULL,
                    item_price_pln REAL NULL,
                    location TEXT NULL,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    UNIQUE(source, external_id)
                );
                """
            )

            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS notified_offers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    source TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    notified_price_pln REAL NULL,
                    url TEXT NOT NULL,
                    notified_at TEXT NOT NULL,
                    UNIQUE(chat_id, source, external_id)
                );
                """
            )

            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS scan_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL,
                    overall_status TEXT NOT NULL,
                    sites_checked INTEGER NOT NULL,
                    sites_succeeded INTEGER NOT NULL,
                    sites_failed INTEGER NOT NULL,
                    total_offers_found INTEGER NOT NULL,
                    new_offers_notified INTEGER NOT NULL,
                    summary_log TEXT NOT NULL
                );
                """
            )

            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS scan_run_site_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER NOT NULL,
                    source TEXT NOT NULL,
                    region TEXT NOT NULL,
                    success INTEGER NOT NULL,
                    offers_count INTEGER NOT NULL,
                    urls_json TEXT NOT NULL,
                    error_message TEXT NULL,
                    logged_at TEXT NOT NULL
                );
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS site_schedule (
                    source TEXT PRIMARY KEY,
                    last_attempt_at TEXT NOT NULL
                );
                """
            )
            await db.commit()

    async def ensure_subscriber(self, chat_id: int) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "INSERT OR IGNORE INTO subscribers(chat_id) VALUES (?);",
                (chat_id,),
            )
            await db.commit()

    async def list_subscribers(self) -> list[int]:
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute("SELECT chat_id FROM subscribers ORDER BY chat_id;") as cur:
                rows = await cur.fetchall()
                return [int(r[0]) for r in rows]

    async def get_seen_keys(self) -> set[tuple[str, str]]:
        """Return all `(source, external_id)` pairs already processed in previous runs."""
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute("SELECT source, external_id FROM seen_offers;") as cur:
                rows = await cur.fetchall()
                return {(str(r[0]), str(r[1])) for r in rows}

    async def get_rejected_keys(self) -> set[tuple[str, str]]:
        """Return `(source, external_id)` pairs permanently rejected after detail inspection."""
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT source, external_id FROM seen_offers WHERE match_level = 'REJECTED';"
            ) as cur:
                rows = await cur.fetchall()
                return {(str(r[0]), str(r[1])) for r in rows}

    @staticmethod
    def _parse_utc_timestamp(raw: str) -> Optional[datetime]:
        s = (raw or "").strip()
        if not s:
            return None
        try:
            if s.endswith(" UTC"):
                return datetime.strptime(s, "%Y-%m-%d %H:%M:%S UTC").replace(tzinfo=timezone.utc)
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except Exception:
            return None

    async def get_last_attempt_map(self) -> dict[str, datetime]:
        """Return persisted UTC timestamp of the last scan attempt for every site."""
        result: dict[str, datetime] = {}
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute("SELECT source, last_attempt_at FROM site_schedule;") as cur:
                for src, ts in await cur.fetchall():
                    dt = self._parse_utc_timestamp(str(ts))
                    if dt is not None:
                        result[str(src)] = dt
            async with db.execute(
                "SELECT source, MAX(logged_at) FROM scan_run_site_logs GROUP BY source;"
            ) as cur:
                for src, ts in await cur.fetchall():
                    if str(src) not in result and ts:
                        dt = self._parse_utc_timestamp(str(ts))
                        if dt is not None:
                            result[str(src)] = dt
        return result

    async def mark_sites_attempted(
        self, sources: list[str], attempted_at: Optional[datetime] = None
    ) -> None:
        """Persist the latest scan attempt timestamp per site so cadences survive restarts."""
        if not sources:
            return
        ts_iso = (attempted_at or datetime.now(timezone.utc)).isoformat()
        unique_sources = list(dict.fromkeys(sources))
        async with aiosqlite.connect(self.db_path) as db:
            await db.executemany(
                """
                INSERT INTO site_schedule (source, last_attempt_at)
                VALUES (?, ?)
                ON CONFLICT(source) DO UPDATE SET last_attempt_at = excluded.last_attempt_at;
                """,
                [(src, ts_iso) for src in unique_sources],
            )
            await db.commit()

    async def mark_rejected_seen(self, offer: BookOffer, reject_reason: str) -> None:
        """Cache a detail-rejected listing ID so it is never fetched or alerted again."""
        now_iso = datetime.now(timezone.utc).isoformat()
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO seen_offers (
                    source, external_id, fingerprint, title, url, match_level,
                    item_price_original, currency_original, item_price_pln,
                    location, first_seen_at, last_seen_at
                )
                VALUES (?, ?, ?, ?, ?, 'REJECTED', ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source, external_id) DO UPDATE SET
                    match_level='REJECTED',
                    last_seen_at=excluded.last_seen_at;
                """,
                (
                    offer.source,
                    offer.external_id,
                    offer.fingerprint,
                    f"{offer.title} [{reject_reason}]"[:140],
                    offer.url,
                    offer.item_price_original,
                    offer.currency_original,
                    offer.item_price_pln,
                    offer.location,
                    now_iso,
                    now_iso,
                ),
            )
            await db.commit()

    async def upsert_offer(self, offer: BookOffer) -> Optional[float]:
        """Record listing in `seen_offers` and return previous PLN price if price dropped."""
        now_iso = datetime.now(timezone.utc).isoformat()
        prev_price: Optional[float] = None
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT item_price_pln FROM seen_offers WHERE source=? AND external_id=?;",
                (offer.source, offer.external_id),
            ) as cur:
                row = await cur.fetchone()
                if row and row[0] is not None:
                    prev_price = float(row[0])

            await db.execute(
                """
                INSERT INTO seen_offers (
                    source, external_id, fingerprint, title, url, match_level,
                    item_price_original, currency_original, item_price_pln,
                    location, first_seen_at, last_seen_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source, external_id) DO UPDATE SET
                    title=excluded.title,
                    url=excluded.url,
                    match_level=CASE WHEN seen_offers.match_level = 'REJECTED' THEN 'REJECTED' ELSE excluded.match_level END,
                    item_price_original=excluded.item_price_original,
                    currency_original=excluded.currency_original,
                    item_price_pln=excluded.item_price_pln,
                    location=excluded.location,
                    last_seen_at=excluded.last_seen_at;
                """,
                (
                    offer.source,
                    offer.external_id,
                    offer.fingerprint,
                    offer.title,
                    offer.url,
                    offer.match_level,
                    offer.item_price_original,
                    offer.currency_original,
                    offer.item_price_pln,
                    offer.location,
                    now_iso,
                    now_iso,
                ),
            )
            await db.commit()
        return prev_price

    async def should_notify_offer(self, chat_id: int, offer: BookOffer) -> bool:
        """
        Strict per-site ID deduplication: return True only if `(source, external_id)`
        was not rejected AND `(chat_id, source, external_id)` has never been notified before.
        """
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT match_level FROM seen_offers WHERE source=? AND external_id=?;",
                (offer.source, offer.external_id),
            ) as cur:
                seen_row = await cur.fetchone()
            if seen_row and seen_row[0] == "REJECTED":
                return False
            async with db.execute(
                "SELECT 1 FROM notified_offers WHERE chat_id=? AND source=? AND external_id=?;",
                (chat_id, offer.source, offer.external_id),
            ) as cur:
                row = await cur.fetchone()
        return row is None

    async def mark_offer_notified(self, chat_id: int, offer: BookOffer) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO notified_offers (
                    chat_id, source, external_id, fingerprint, notified_price_pln, url, notified_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id, source, external_id) DO UPDATE SET
                    fingerprint=excluded.fingerprint,
                    notified_price_pln=excluded.notified_price_pln,
                    url=excluded.url,
                    notified_at=excluded.notified_at;
                """,
                (
                    chat_id,
                    offer.source,
                    offer.external_id,
                    offer.fingerprint,
                    offer.item_price_pln,
                    offer.url,
                    now_iso,
                ),
            )
            await db.commit()

    async def get_recent_seen_offers(self, limit: int = 20) -> list[dict]:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """
                SELECT source, title, url, match_level, item_price_original, currency_original, item_price_pln, last_seen_at
                FROM seen_offers
                WHERE match_level != 'REJECTED'
                ORDER BY
                    CASE match_level
                        WHEN 'EXACT_ISBN' THEN 1
                        WHEN 'EDITION_HINT' THEN 2
                        WHEN 'CANDIDATE' THEN 3
                        ELSE 4
                    END,
                    id DESC
                LIMIT ?;
                """,
                (limit,),
            ) as cur:
                rows = await cur.fetchall()
                return [dict(r) for r in rows]

    async def record_scan_run(
        self,
        started_at: str,
        finished_at: str,
        overall_status: str,
        reports: list[ScraperSiteReport],
        total_offers_found: int,
        new_offers_notified: int,
        summary_log: str,
    ) -> None:
        active = [r for r in reports if not r.skipped]
        succeeded = sum(1 for r in active if r.success)
        failed = sum(1 for r in active if not r.success)
        now_iso = datetime.now(timezone.utc).isoformat()

        compact_summary = _compact_summary_log(summary_log)

        async with aiosqlite.connect(self.db_path) as db:
            cur = await db.execute(
                """
                INSERT INTO scan_runs (
                    started_at, finished_at, overall_status,
                    sites_checked, sites_succeeded, sites_failed,
                    total_offers_found, new_offers_notified, summary_log
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    started_at,
                    finished_at,
                    overall_status,
                    len(active),
                    succeeded,
                    failed,
                    total_offers_found,
                    new_offers_notified,
                    compact_summary,
                ),
            )
            run_id = cur.lastrowid
            for rep in active:
                err_msg = rep.error_message[:200] if rep.error_message else None
                await db.execute(
                    """
                    INSERT INTO scan_run_site_logs (
                        run_id, source, region, success, offers_count, urls_json, error_message, logged_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        run_id,
                        rep.source,
                        rep.region,
                        1 if rep.success else 0,
                        len(rep.offers),
                        "[]",
                        err_msg,
                        now_iso,
                    ),
                )
            await db.commit()

    async def checkpoint_wal(self) -> None:
        """Flush WAL pages into the main SQLite file before snapshots or pushes."""
        if not self.db_path.exists():
            return
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            await db.commit()

    async def prune_and_compact(
        self,
        retention_days: int = 30,
        max_db_bytes: int = 45 * 1024 * 1024,
        force_vacuum: bool = False,
    ) -> dict[str, int]:
        """
        Prune scan_runs and scan_run_site_logs older than `retention_days` and VACUUM when
        needed, never touching deduplication tables (seen_offers, notified_offers,
        subscribers, site_schedule). Enforces `max_db_bytes` as a safety valve.
        """
        if not self.db_path.exists():
            return {"deleted_runs": 0, "deleted_site_logs": 0, "vacuumed": 0, "db_bytes": 0}

        cutoff_str = (
            datetime.now(timezone.utc) - timedelta(days=max(1, retention_days))
        ).strftime("%Y-%m-%d %H:%M:%S")

        deleted_runs = 0
        deleted_site_logs = 0
        vacuumed = 0

        async with aiosqlite.connect(self.db_path) as db:
            cur1 = await db.execute(
                "DELETE FROM scan_runs WHERE REPLACE(SUBSTR(finished_at, 1, 19), 'T', ' ') < ?;",
                (cutoff_str,),
            )
            deleted_runs = cur1.rowcount if cur1.rowcount and cur1.rowcount > 0 else 0

            cur2 = await db.execute(
                """
                DELETE FROM scan_run_site_logs
                WHERE REPLACE(SUBSTR(logged_at, 1, 19), 'T', ' ') < ?
                   OR run_id NOT IN (SELECT id FROM scan_runs);
                """,
                (cutoff_str,),
            )
            deleted_site_logs = cur2.rowcount if cur2.rowcount and cur2.rowcount > 0 else 0
            await db.commit()

            await db.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            page_count = int(
                (await (await db.execute("PRAGMA page_count;")).fetchone() or (0,))[0]
            )
            freelist_count = int(
                (await (await db.execute("PRAGMA freelist_count;")).fetchone() or (0,))[0]
            )
            file_bytes = self.db_path.stat().st_size if self.db_path.exists() else 0

            need_vacuum = (
                force_vacuum
                or deleted_runs > 0
                or deleted_site_logs > 0
                or freelist_count > max(256, int(page_count * 0.1))
                or file_bytes > max_db_bytes
            )
            if need_vacuum:
                await db.execute("VACUUM;")
                await db.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                vacuumed = 1

            # Safety valve: trim oldest 25% of remaining run logs if still above max_db_bytes
            for _ in range(3):
                file_bytes = self.db_path.stat().st_size if self.db_path.exists() else 0
                if file_bytes <= max_db_bytes:
                    break
                row = await (await db.execute("SELECT COUNT(*) FROM scan_runs;")).fetchone()
                total_runs = int(row[0]) if row else 0
                if total_runs <= 10:
                    break
                batch = max(1, total_runs // 4)
                c_trim = await db.execute(
                    "DELETE FROM scan_runs WHERE id IN (SELECT id FROM scan_runs ORDER BY id ASC LIMIT ?);",
                    (batch,),
                )
                c_trim_logs = await db.execute(
                    "DELETE FROM scan_run_site_logs WHERE run_id NOT IN (SELECT id FROM scan_runs);"
                )
                deleted_runs += c_trim.rowcount if c_trim.rowcount and c_trim.rowcount > 0 else 0
                deleted_site_logs += (
                    c_trim_logs.rowcount if c_trim_logs.rowcount and c_trim_logs.rowcount > 0 else 0
                )
                await db.commit()
                await db.execute("VACUUM;")
                await db.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                vacuumed = 1

        final_bytes = self.db_path.stat().st_size if self.db_path.exists() else 0
        return {
            "deleted_runs": deleted_runs,
            "deleted_site_logs": deleted_site_logs,
            "vacuumed": vacuumed,
            "db_bytes": final_bytes,
        }
