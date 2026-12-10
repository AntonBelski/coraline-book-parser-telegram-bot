from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()


def _parse_tri_state(val: str, default: str = "auto") -> str:
    raw = (val or "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return "true"
    if raw in ("0", "false", "no", "off"):
        return "false"
    if raw == "auto":
        return "auto"
    return default


@dataclass
class Settings:
    telegram_bot_token: str = field(
        default_factory=lambda: os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    )
    telegram_chat_id: int | None = field(
        default_factory=lambda: (
            int(os.getenv("TELEGRAM_CHAT_ID", "").strip())
            if os.getenv("TELEGRAM_CHAT_ID", "").strip().lstrip("-").isdigit()
            and os.getenv("TELEGRAM_CHAT_ID", "").strip() != "123456789"
            else None
        )
    )
    database_path: Path = field(
        default_factory=lambda: Path(os.getenv("DATABASE_PATH", "data/coraline_tracker.db"))
    )
    base_scan_interval_minutes: int = field(
        default_factory=lambda: int(os.getenv("BASE_SCAN_INTERVAL_MINUTES", "5"))
    )
    log_retention_days: int = field(
        default_factory=lambda: max(1, int(os.getenv("LOG_RETENTION_DAYS", "30")))
    )
    max_run_log_bytes: int = field(
        default_factory=lambda: max(100_000, int(os.getenv("MAX_RUN_LOG_BYTES", str(10 * 1024 * 1024))))
    )
    max_db_bytes: int = field(
        default_factory=lambda: max(5_000_000, int(os.getenv("MAX_DB_BYTES", str(45 * 1024 * 1024))))
    )

    # Anti-blocking / Proxy configuration
    proxy_urls: list[str] = field(
        default_factory=lambda: [
            p.strip() for p in os.getenv("PROXY_URLS", "").split(",") if p.strip()
        ]
    )
    ru_proxy_urls: list[str] = field(
        default_factory=lambda: [
            p.strip() for p in os.getenv("RU_PROXY_URLS", "").split(",") if p.strip()
        ]
    )
    cf_worker_proxy_url: str = field(
        default_factory=lambda: os.getenv("CF_WORKER_PROXY_URL", "").strip()
    )
    cf_worker_secret: str = field(
        default_factory=lambda: os.getenv("CF_WORKER_SECRET", "").strip()
    )
    jina_api_key: str = field(
        default_factory=lambda: os.getenv("JINA_API_KEY", "").strip()
    )
    min_domain_delay_sec: float = field(
        default_factory=lambda: float(os.getenv("MIN_DOMAIN_DELAY_SEC", "1.0"))
    )
    max_domain_delay_sec: float = field(
        default_factory=lambda: float(os.getenv("MAX_DOMAIN_DELAY_SEC", "2.4"))
    )

    # Optional official API keys
    allegro_client_id: str = field(
        default_factory=lambda: os.getenv("ALLEGRO_CLIENT_ID", "").strip()
    )
    allegro_client_secret: str = field(
        default_factory=lambda: os.getenv("ALLEGRO_CLIENT_SECRET", "").strip()
    )
    ebay_client_id: str = field(
        default_factory=lambda: os.getenv("EBAY_CLIENT_ID", "").strip()
    )
    ebay_client_secret: str = field(
        default_factory=lambda: os.getenv("EBAY_CLIENT_SECRET", "").strip()
    )

    # Feature flags ("true" = always attempt every site; SKIP is treated as FAILURE)
    enable_avito_scraper: str = field(
        default_factory=lambda: _parse_tri_state(os.getenv("ENABLE_AVITO_SCRAPER", "true"), "true")
    )
    enable_strict_waf_sites: str = field(
        default_factory=lambda: _parse_tri_state(os.getenv("ENABLE_STRICT_WAF_SITES", "true"), "true")
    )

    def should_run_avito(self) -> tuple[bool, str]:
        if self.enable_avito_scraper == "false":
            return False, "ENABLE_AVITO_SCRAPER=false"
        if self.enable_avito_scraper == "true":
            return True, ""
        if os.getenv("GITHUB_ACTIONS", "").lower() == "true" and not (self.ru_proxy_urls or self.proxy_urls):
            return False, "GitHub Actions Azure IP without RU_PROXY_URLS (set RU_PROXY_URLS or ENABLE_AVITO_SCRAPER=true)"
        return True, ""

    def should_run_strict_waf(self) -> tuple[bool, str]:
        if self.enable_strict_waf_sites == "false":
            return False, "ENABLE_STRICT_WAF_SITES=false"
        if self.enable_strict_waf_sites == "true":
            return True, ""
        if os.getenv("GITHUB_ACTIONS", "").lower() == "true" and not (
            self.proxy_urls or self.ru_proxy_urls or self.cf_worker_proxy_url
        ):
            return False, "GitHub Actions Azure IP without proxy/CF worker (set PROXY_URLS or ENABLE_STRICT_WAF_SITES=true)"
        return True, ""


settings = Settings()
