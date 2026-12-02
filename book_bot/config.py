from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()


def _parse_bool(val: str, default: bool = False) -> bool:
    raw = (val or "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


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

    # Feature flags for sites that may require RU proxies / WAF solving on datacenter IPs
    enable_avito_scraper: bool = field(
        default_factory=lambda: _parse_bool(os.getenv("ENABLE_AVITO_SCRAPER", "true"), True)
    )
    enable_strict_waf_sites: bool = field(
        default_factory=lambda: _parse_bool(os.getenv("ENABLE_STRICT_WAF_SITES", "false"), False)
    )


settings = Settings()
