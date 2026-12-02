# Настройка прокси и API-ключей для 100% зелёного прогона в GitHub Actions

В строгом режиме (`ENABLE_AVITO_SCRAPER=true`, `ENABLE_STRICT_WAF_SITES=true`) **любой `SKIP` считается за `FAILURE`**.
Часть площадок уже переведена на официальные открытые каналы (`knizkindom.pl` -> WooCommerce Store API, `ss.com` -> RSS книг), а для оставшихся защищённых площадок ниже собраны точные секреты для `AntonBelski/coraline-book-parser-telegram-bot`.

---

## 1. Российский резидентный прокси — для `avito.ru`, `alib.ru`, `meshok.net`

Avito защищён QRator Labs и блокирует Azure IP (`HTTP 429`). Наш `AntiBlockHttpClient` автоматически держит **один sticky-прокси на весь 5-минутный проход** (`_choose_proxy`), чтобы IP не прыгал между запросами.

- **Где взять:** любой провайдер с оплатой за трафик (~$0.5–1.5 / 1 ГБ, пул **Russia Residential**, желательно **Sticky session** на 5–10 минут, HTTP или SOCKS5).
- **Формат:** `http://user:pass@host:port` (можно несколько через запятую).
- **Добавление в GitHub Secrets:**
```bash
gh secret set RU_PROXY_URLS -R AntonBelski/coraline-book-parser-telegram-bot --body "http://USER:PASS@HOST:PORT"
```

---

## 2. Бесплатный eBay Browse API — для `ebay.de` и `ebay.pl`

Официальный eBay Browse API (`sort=newlyListed`) полностью обходит IP-блокировки Azure и даёт **5 000 бесплатных запросов в день**.

1. Зарегистрируйтесь на https://developer.ebay.com и создайте **Production Keyset** (`App ID` и `Cert ID`).
2. Добавьте секреты:
```bash
gh secret set EBAY_CLIENT_ID -R AntonBelski/coraline-book-parser-telegram-bot --body "YOUR_EBAY_APP_ID"
gh secret set EBAY_CLIENT_SECRET -R AntonBelski/coraline-book-parser-telegram-bot --body "YOUR_EBAY_CERT_ID"
```

---

## 3. Бесплатный Allegro REST API — для `allegro.pl`

*(Частные объявления `allegrolokalnie.pl` уже работают без ключей; ключи нужны только для основного `allegro.pl`.)*

1. Создайте приложение на https://developer.allegro.pl (Client Credentials).
2. Добавьте секреты:
```bash
gh secret set ALLEGRO_CLIENT_ID -R AntonBelski/coraline-book-parser-telegram-bot --body "YOUR_ALLEGRO_CLIENT_ID"
gh secret set ALLEGRO_CLIENT_SECRET -R AntonBelski/coraline-book-parser-telegram-bot --body "YOUR_ALLEGRO_CLIENT_SECRET"
```

---

## 4. Cloudflare Worker и/или EU-прокси — для `sena.lt`, `skelbiu.lt`, `aukro.cz`, `medimops.de`, `booklooker.de`

Скрипт уже готов в файле [`cloudflare_worker_proxy.js`](../cloudflare_worker_proxy.js) (бесплатный тариф Cloudflare Workers — 100 000 запросов/день).

1. Создайте Worker в https://dash.cloudflare.com, вставьте содержимое `cloudflare_worker_proxy.js`.
2. (Рекомендуется) В настройках Worker добавьте Secret/Variable `PROXY_SECRET`.
3. Добавьте секреты в GitHub:
```bash
gh secret set CF_WORKER_PROXY_URL -R AntonBelski/coraline-book-parser-telegram-bot --body "https://your-worker.your-subdomain.workers.dev"
gh secret set CF_WORKER_SECRET -R AntonBelski/coraline-book-parser-telegram-bot --body "YOUR_PROXY_SECRET"
```
Если какая-то из строгих Cloudflare/MyraCloud площадок (`skelbiu.lt`, `booklooker.de`) режет и Cloudflare Worker, дополнительно задайте недорогие EU-резидентные прокси (или ротатор):
```bash
gh secret set PROXY_URLS -R AntonBelski/coraline-book-parser-telegram-bot --body "http://USER:PASS@EU_HOST:PORT"
```
