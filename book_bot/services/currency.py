from __future__ import annotations

import logging
import time
import httpx

logger = logging.getLogger(__name__)

FALLBACK_RATES_TO_PLN: dict[str, float] = {
    "PLN": 1.0,
    "ZŁ": 1.0,
    "ZL": 1.0,
    "EUR": 4.32,
    "€": 4.32,
    "USD": 4.02,
    "$": 4.02,
    "GBP": 5.15,
    "£": 5.15,
    "CZK": 0.171,
    "KČ": 0.171,
    "SEK": 0.376,
    "CHF": 4.58,
    "RUB": 0.041,
    "BYN": 1.23,
    "BYR": 1.23,
    "UAH": 0.097,
    "KZT": 0.0080,
}


class CurrencyConverter:
    """Converts RUB, BYN, UAH, KZT, EUR, USD, GBP, CZK, CHF, SEK to PLN via open.er-api.com + NBP fallback."""

    def __init__(self, ttl_seconds: int = 21600):
        self.ttl_seconds = ttl_seconds
        self._rates_to_pln: dict[str, float] = dict(FALLBACK_RATES_TO_PLN)
        self._last_updated: float = 0.0

    async def refresh_if_needed(self) -> None:
        now = time.time()
        if (now - self._last_updated) < self.ttl_seconds and self._last_updated > 0:
            return

        # Primary: open.er-api.com (includes RUB, BYN, UAH, KZT, EUR, PLN, etc.)
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get("https://open.er-api.com/v6/latest/PLN")
                if resp.status_code == 200:
                    data = resp.json()
                    rates = data.get("rates", {})
                    for code, pln_to_curr in rates.items():
                        if pln_to_curr and float(pln_to_curr) > 0:
                            self._rates_to_pln[code.upper()] = round(1.0 / float(pln_to_curr), 6)
                    self._rates_to_pln["PLN"] = 1.0
                    self._rates_to_pln["BYR"] = self._rates_to_pln.get("BYN", 1.23)
                    self._last_updated = now
                    logger.info("Updated FX rates from open.er-api.com")
                    return
        except Exception as exc:
            logger.warning("open.er-api.com FX fetch failed: %s", exc)

        # Secondary: NBP API
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get("https://api.nbp.pl/api/exchangerates/tables/A/?format=json")
                if resp.status_code == 200:
                    data = resp.json()
                    if data and isinstance(data, list) and "rates" in data[0]:
                        for item in data[0]["rates"]:
                            code = str(item.get("code", "")).upper()
                            mid = float(item.get("mid", 0.0))
                            if code and mid > 0:
                                self._rates_to_pln[code] = mid
                        self._rates_to_pln["PLN"] = 1.0
                        self._last_updated = now
        except Exception as exc:
            logger.warning("NBP FX fetch failed, using fallback rates: %s", exc)

    def to_pln_sync(self, amount: float, currency: str) -> float:
        if amount <= 0:
            return 0.0
        norm = (currency or "PLN").strip().upper()
        if norm in ("PLN", "ZŁ", "ZL"):
            return round(float(amount), 2)
        rate = self._rates_to_pln.get(norm, FALLBACK_RATES_TO_PLN.get(norm, 1.0))
        return round(float(amount) * rate, 2)


currency_converter = CurrencyConverter()
