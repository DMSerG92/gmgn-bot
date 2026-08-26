"""
Telegram-бот (webhook-версия для Render.com, бесплатный тариф).

Логика та же: тикер -> поиск через CoinGecko -> ссылка на gmgn.ai.
Отличие от обычной версии — бот не "опрашивает" Telegram сам (polling),
а Telegram сам стучится к нему по HTTP (webhook), когда приходит сообщение.
Это позволяет работать на бесплатном веб-сервисе Render.

Переменные окружения:
    BOT_TOKEN            - токен от @BotFather (обязательно)
    RENDER_EXTERNAL_URL  - подставляется Render автоматически
"""

import os
import time
import logging
import requests
from flask import Flask, request

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)

app = Flask(__name__)

BOT_TOKEN = os.environ["BOT_TOKEN"]
TELEGRAM_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
WEBHOOK_PATH = f"/webhook/{BOT_TOKEN}"

COINGECKO_SEARCH = "https://api.coingecko.com/api/v3/search"
COINGECKO_COIN = "https://api.coingecko.com/api/v3/coins/{id}"

PLATFORM_TO_GMGN = {
    "ethereum": "eth",
    "binance-smart-chain": "bsc",
    "solana": "sol",
    "polygon-pos": "polygon",
    "arbitrum-one": "arb",
    "optimistic-ethereum": "op",
    "base": "base",
    "avalanche": "avax",
    "tron": "tron",
    "fantom": "ftm",
}


MAX_CANDIDATES = 3          # сколько кандидатов максимум проверяем
CACHE_TTL_SECONDS = 600      # 10 минут — снижает число повторных запросов к CoinGecko

_search_cache = {}   # ticker -> (timestamp, candidates)
_platform_cache = {}  # coin_id -> (timestamp, addresses)


def _cached_get(url, params=None, timeout=10, retries=1):
    """GET с одним повтором при 429 (rate limit) и небольшой паузой."""
    last_exc = None
    for attempt in range(retries + 1):
        resp = requests.get(url, params=params, timeout=timeout)
        if resp.status_code == 429:
            last_exc = requests.exceptions.HTTPError("429 Too Many Requests", response=resp)
            if attempt < retries:
                time.sleep(1.5)
                continue
            raise last_exc
        resp.raise_for_status()
        return resp
    raise last_exc

# Суффиксы валют/пар, которые скринеры часто приклеивают к тикеру
# (например HEIUSDT, BTCUSD, ETHBUSD). Порядок важен — сначала длинные.
QUOTE_SUFFIXES = [
    "USDT", "USDC", "BUSD", "FDUSD", "TUSD", "DAI",
    "USD", "EUR", "GBP", "TRY", "RUB", "UAH",
    "BTC", "ETH", "BNB",
]


def normalize_ticker(raw: str) -> str:
    """Приводим тикер из скринера (HEIUSDT, BTC/USDT, eth-usd) к чистому виду (HEI, BTC, ETH)."""
    t = raw.strip().upper()

    # если есть разделитель пары — берём часть до него
    for sep in ("/", "-", "_", " "):
        if sep in t:
            t = t.split(sep)[0]
            break

    # иначе пробуем отрезать приклеенную котируемую валюту в конце
    for suf in QUOTE_SUFFIXES:
        if t.endswith(suf) and len(t) > len(suf) + 1:  # оставляем минимум 2 символа тикера
            t = t[: -len(suf)]
            break

    return t


def send_message(chat_id, text):
    try:
        requests.post(
            f"{TELEGRAM_API}/sendMessage",
            json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
            timeout=10,
        )
    except requests.RequestException:
        log.exception("Failed to send message")


def send_photo(chat_id, photo_url, caption):
    try:
        resp = requests.post(
            f"{TELEGRAM_API}/sendPhoto",
            json={"chat_id": chat_id, "photo": photo_url, "caption": caption},
            timeout=15,
        )
        if not resp.ok:
            # у некоторых монет битые/недоступные иконки — просто шлём текстом
            send_message(chat_id, caption)
    except requests.RequestException:
        log.exception("Failed to send photo")
        send_message(chat_id, caption)


def find_coin_candidates(ticker: str):
    """Ищем совпадения по тикеру ИЛИ по названию, сортируем по релевантности и капитализации."""
    query = ticker.lower()

    cached = _search_cache.get(query)
    if cached and time.time() - cached[0] < CACHE_TTL_SECONDS:
        return cached[1]

    resp = _cached_get(COINGECKO_SEARCH, params={"query": ticker})
    coins = resp.json().get("coins", [])

    scored = []
    for c in coins:
        symbol = (c.get("symbol") or "").lower()
        name = (c.get("name") or "").lower()
        if symbol == query:
            relevance = 0  # точное совпадение по тикеру — приоритет
        elif name == query:
            relevance = 1  # точное совпадение по названию
        elif query in symbol or query in name:
            relevance = 2  # частичное совпадение
        else:
            relevance = 3
        rank = c.get("market_cap_rank") or 10**9  # без ранга — в конец списка
        scored.append((relevance, rank, c))

    scored.sort(key=lambda x: (x[0], x[1]))
    result = [c for _, _, c in scored[:MAX_CANDIDATES]]

    _search_cache[query] = (time.time(), result)
    return result


def get_platforms(coin_id: str):
    """Адреса контрактов токена по всем сетям (без лишних деталей — экономим запрос)."""
    cached = _platform_cache.get(coin_id)
    if cached and time.time() - cached[0] < CACHE_TTL_SECONDS:
        return cached[1]

    resp = _cached_get(
        COINGECKO_COIN.format(id=coin_id),
        params={
            "localization": "false",
            "tickers": "false",
            "market_data": "false",
            "community_data": "false",
            "developer_data": "false",
        },
    )
    platforms = resp.json().get("platforms", {}) or {}
    result = []
    for platform_id, address in platforms.items():
        if not address:
            continue
        gmgn_chain = PLATFORM_TO_GMGN.get(platform_id)
        if gmgn_chain:
            result.append((gmgn_chain, address))

    _platform_cache[coin_id] = (time.time(), result)
    return result


@app.route(WEBHOOK_PATH, methods=["POST"])
def webhook():
    update = request.get_json(force=True, silent=True) or {}
    message = update.get("message") or update.get("edited_message")
    if not message:
        return "ok"

    chat_id = message["chat"]["id"]
    text = (message.get("text") or "").strip()

    if text.startswith("/start"):
        send_message(
            chat_id,
            "Привет! Отправь мне тикер токена (например: BONK, WIF, PEPE), "
            "а я пришлю ссылку на его страницу в gmgn.ai.",
        )
        return "ok"

    if not text:
        return "ok"

    ticker = normalize_ticker(text)

    try:
        candidates = find_coin_candidates(ticker)
        if not candidates and ticker != text.strip().upper():
            # на случай, если отсечение суффикса случайно испортило реальный тикер
            candidates = find_coin_candidates(text.strip())
    except requests.exceptions.HTTPError as e:
        if getattr(e.response, "status_code", None) == 429:
            send_message(chat_id, "CoinGecko временно ограничил запросы. Подожди 30-60 секунд и попробуй снова.")
        else:
            send_message(chat_id, f"Ошибка запроса к CoinGecko: {e}")
        return "ok"
    except requests.RequestException as e:
        send_message(chat_id, f"Ошибка запроса к CoinGecko: {e}")
        return "ok"

    if not candidates:
        send_message(chat_id, "Ничего не найдено по такому тикеру.")
        return "ok"

    # Идём по кандидатам по релевантности и останавливаемся на первом, у кого есть адрес
    lines = []
    rate_limited = False
    for coin in candidates:
        try:
            addresses = get_platforms(coin["id"])
        except requests.exceptions.HTTPError as e:
            if getattr(e.response, "status_code", None) == 429:
                rate_limited = True
                break
            addresses = []
        except requests.RequestException:
            addresses = []

        if not addresses:
            continue

        symbol = (coin.get("symbol") or "").upper()
        for chain, address in addresses:
            lines.append(f"{symbol} [{chain}]: https://gmgn.ai/{chain}/token/{address}")
        break  # нашли адрес — дальше не проверяем, чтобы не тратить лишние запросы

    if not lines:
        if rate_limited:
            send_message(chat_id, "CoinGecko временно ограничил запросы. Подожди 30-60 секунд и попробуй снова.")
        else:
            send_message(chat_id, "Адрес контракта не найден.")
        return "ok"

    send_message(chat_id, "\n".join(lines))
    return "ok"


@app.route("/", methods=["GET"])
def index():
    return "Bot is running"


def set_webhook():
    external_url = os.environ.get("RENDER_EXTERNAL_URL")
    if not external_url:
        log.warning("RENDER_EXTERNAL_URL не задан — пропускаю автонастройку webhook")
        return
    url = f"{external_url}{WEBHOOK_PATH}"
    resp = requests.post(f"{TELEGRAM_API}/setWebhook", json={"url": url}, timeout=10)
    log.info("setWebhook: %s", resp.text)


set_webhook()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
