# 📚 Coraline Book Tracker (978-5-17-059627-0 / 978-5-271-24001-0) + Telegram Bot

Automated multi-region used-book monitor for **Neil Gaiman — «Коралина» / «Коралина в Стране Кошмаров»** (AST / Astrel 2009–2010 softcover, Elena Kononenko translation, 224 pp., ISBN `978-5-17-059627-0` / `978-5-271-24001-0`).

## 🌐 Monitored Sites & Adaptive Cadence

Runs inside a **3-hour GitHub Actions window** (`timeout-minutes: 179`, daemon `--daemon-minutes 177`) triggered every 3 hours via `cron-job.org` (`cancel-in-progress: false` so a new run never kills the finishing one), with a 5-minute base tick and per-site polling frequencies:

- **Every 5 min (Fast JSON APIs & high-velocity private classifieds):**
  `kufar.by` (JSON API v2), `ay.by`, `olx.pl` (`category_id=751`), `olx.kz`, `olx.ua` (JSON API v1), `vinted.pl` (PL+CEE+LT+CZ+SK+SE), `vinted.de` (West/South EU), `vinted.co.uk` (UK), `allegrolokalnie.pl`, `kleinanzeigen.de`, `ebay.de`, `ebay.pl`, `farpost.ru`, `avito.ru` (`Коралина` + `Каролина` typo + both ISBNs, `&s=104`).
- **Every 15 min (Medium-velocity boards, swaps & global antiquarians):**
  `baraholka.onliner.by`, `livelib.ru` (`/bookswap`), `sena.lt`, `skelbiu.lt`, `ss.com`, `aukro.cz`, `trhknih.cz`, `bazos.cz`, `willhaben.at`, `ricardo.ch`, `marktplaats.nl`, `tradera.com`, `abebooks.com`, `zvab.com`, `allegro.pl` (when OAuth2 API keys set).
- **Every 30–60 min (Rate-sensitive / slow-updating stores):**
  `medimops.de` (30m), `ruslania.com` (60m).
- **Proxy / Residential-IP gated sites (`auto` mode — run locally or when `PROXY_URLS` / `RU_PROXY_URLS` / `CF_WORKER_PROXY_URL` is configured; skipped cleanly on bare GitHub Actions Azure IP):**
  `avito.ru` (`Коралина` + `Каролина` typo + both ISBNs, `&s=104`), `alib.ru`, `meshok.net`, `booklooker.de`, `sena.lt`, `aukro.cz`, `knizkindom.pl`.

## 📊 Per-Pass & 3-Hour Session Logging

- **Every pass:** logs succeeded vs failed sites, scraped URLs, matched listings, and saves to SQLite (`data/coraline_tracker.db`) + `data/scraper_runs.log` (persisted to the orphan `db-state` branch).
- **End of 3-hour workflow:** prints and writes to `GITHUB_STEP_SUMMARY` the per-site attempt success counts (`succeeded/attempts` + `%`) and combined overall success rate across all sites.
- **Strict mode:** exits with code `1` if any active site failed at least once during the 3-hour window (after persisting DB & logs).
