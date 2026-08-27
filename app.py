"""
Telegram-бот (webhook-версия для Render.com, бесплатный тариф).

Тикер -> поиск через DexScreener -> ссылка на gmgn.ai.
DexScreener выбран вместо CoinGecko: лимит намного выше (300 запросов/мин,
без ключа), и он индексирует те же DEX-пары, что показывает сам gmgn.ai —
поэтому находит даже свежие мемкоины.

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
"""
Telegram-бот (webhook-версия для Render.com, бесплатный тариф).

Тикер -> поиск через DexScreener -> ссылка на gmgn.ai.
DexScreener выбран вместо CoinGecko: лимит намного выше (300 запросов/мин,
без ключа), и он индексирует те же DEX-пары, что показывает сам gmgn.ai —
поэтому находит даже свежие мемкоины.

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

DEXSCREENER_SEARCH = "https://api.dexscreener.com/latest/dex/search"
BINANCE_FUTURES_EXCHANGE_INFO = "https://fapi.binance.com/fapi/v1/exchangeInfo"

# chainId в ответе DexScreener -> код сети в URL gmgn.ai
CHAIN_TO_GMGN = {
    "ethereum": "eth",
    "bsc": "bsc",
    "solana": "sol",
    "polygon": "polygon",
    "arbitrum": "arb",
    "optimism": "op",
    "base": "base",
    "avalanche": "avax",
    "fantom": "ftm",
    "tron": "tron",
}

MAX_RESULTS = 3               # сколько разных сетей/токенов максимум показываем
CACHE_TTL_SECONDS = 300        # 5 минут — заметно снижает число запросов при повторных проверках
BINANCE_CACHE_TTL_SECONDS = 6 * 3600  # список фьючерсов Binance меняется редко

_search_cache = {}  # query -> (timestamp, pairs)
_binance_futures_cache = {"ts": 0, "bases": set()}  # набор baseAsset всех бессрочных USDT-фьючей

# Множители в тикерах Binance Futures для дешёвых токенов
# (1 контракт 1000BONKUSDT = 1000 реальных BONK). Порядок — от длинных к коротким.
BINANCE_MULTIPLIER_PREFIXES = ["1000000", "100000", "10000", "1000"]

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

    for sep in ("/", "-", "_", " "):
        if sep in t:
            t = t.split(sep)[0]
            break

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


REQUEST_HEADERS = {
    # Без "браузерного" User-Agent DexScreener/Cloudflare нередко режет
    # запросы как бота — это чаще реальная причина 429/403, чем сам лимит.
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}


def _cached_get(url, params=None, timeout=10, retries=2):
    """GET с повторами при 429/403 (rate limit / анти-бот блок) и растущей паузой."""
    last_exc = None
    for attempt in range(retries + 1):
        resp = requests.get(url, params=params, headers=REQUEST_HEADERS, timeout=timeout)
        if resp.status_code in (429, 403):
            last_exc = requests.exceptions.HTTPError(f"{resp.status_code} blocked", response=resp)
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))  # 1.5s, 3s, ...
                continue
            raise last_exc
        resp.raise_for_status()
        return resp
    raise last_exc


def get_binance_futures_bases():
    """
    Множество всех baseAsset бессрочных USDT-фьючерсов на Binance
    (например {'BTC','ETH','BONK','1000BONK',...}). Кэшируется на 6 часов —
    список меняется редко, а сам эндпоинт публичный и без лимитов для нас.
    """
    now = time.time()
    if now - _binance_futures_cache["ts"] < BINANCE_CACHE_TTL_SECONDS and _binance_futures_cache["bases"]:
        return _binance_futures_cache["bases"]

    try:
        resp = _cached_get(BINANCE_FUTURES_EXCHANGE_INFO, timeout=10, retries=1)
        data = resp.json()
        bases = set()
        for s in data.get("symbols", []):
            if s.get("quoteAsset") == "USDT" and s.get("contractType") == "PERPETUAL":
                base = s.get("baseAsset")
                if base:
                    bases.add(base)
        if bases:
            _binance_futures_cache["ts"] = now
            _binance_futures_cache["bases"] = bases
        return bases
    except requests.RequestException:
        log.exception("Failed to fetch Binance Futures exchangeInfo")
        return _binance_futures_cache["bases"]  # что было в кэше (может быть пусто) — не валим ответ бота


def strip_binance_multiplier(symbol: str) -> str:
    """1000BONK -> BONK, 1000000MOG -> MOG и т.д."""
    for prefix in BINANCE_MULTIPLIER_PREFIXES:
        if symbol.startswith(prefix) and len(symbol) > len(prefix) + 1:
            return symbol[len(prefix):]
    return symbol


def find_pairs(query: str):
    """Ищем DEX-пары по запросу через DexScreener."""
    q = query.lower()
    cached = _search_cache.get(q)
    if cached and time.time() - cached[0] < CACHE_TTL_SECONDS:
        return cached[1]

    resp = _cached_get(DEXSCREENER_SEARCH, params={"q": query})
    pairs = resp.json().get("pairs") or []

    _search_cache[q] = (time.time(), pairs)
    return pairs


def best_token_matches(query: str, pairs: list):
    """
    Из всех найденных пар выбираем по одной (самой ликвидной) на каждый
    уникальный токен+сеть. Сначала пробуем точное совпадение по тикеру,
    если такого нет — берём всё, что нашлось.
    """
    q = query.lower()
    exact = [p for p in pairs if (p.get("baseToken") or {}).get("symbol", "").lower() == q]
    pool = exact if exact else pairs

    best = {}  # (chain, address) -> dict с деталями пары
    for p in pool:
        gmgn_chain = CHAIN_TO_GMGN.get(p.get("chainId"))
        if not gmgn_chain:
            continue
        base = p.get("baseToken") or {}
        address = base.get("address")
        if not address:
            continue
        liquidity = (p.get("liquidity") or {}).get("usd") or 0
        key = (gmgn_chain, address)
        if key not in best or liquidity > best[key]["liquidity"]:
            best[key] = {
                "liquidity": liquidity,
                "chain": gmgn_chain,
                "address": address,
                "symbol": (base.get("symbol") or "").upper(),
                "name": base.get("name") or "",
                "created_at": p.get("pairCreatedAt"),  # unix ms или None
            }

    ordered = sorted(best.values(), key=lambda x: x["liquidity"], reverse=True)
    return ordered[:MAX_RESULTS]


def format_liquidity(usd: float) -> str:
    if usd >= 1_000_000:
        return f"${usd / 1_000_000:.1f}M"
    if usd >= 1_000:
        return f"${usd / 1_000:.1f}K"
    return f"${usd:.0f}"


def format_age(created_at_ms):
    if not created_at_ms:
        return "возраст неизвестен"
    days = (time.time() - created_at_ms / 1000) / 86400
    if days < 1:
        return "< 1 дня"
    if days < 30:
        return f"{int(days)} дн."
    if days < 365:
        return f"{int(days / 30)} мес."
    return f"{days / 365:.1f} г."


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

    # Проверяем, есть ли такой тикер среди бессрочных USDT-фьючерсов Binance —
    # если да, заодно понимаем, нужно ли снять множитель (1000BONK -> BONK)
    # перед поиском на DexScreener/gmgn.
    binance_bases = get_binance_futures_bases()
    is_on_binance_futures = ticker in binance_bases
    dex_query = strip_binance_multiplier(ticker) if is_on_binance_futures else ticker

    try:
        pairs = find_pairs(dex_query)
        if not pairs and dex_query != text.strip().upper():
            pairs = find_pairs(text.strip())
    except requests.exceptions.HTTPError as e:
        if getattr(e.response, "status_code", None) in (429, 403):
            send_message(chat_id, "DexScreener временно ограничил запросы. Подожди немного и попробуй снова.")
        else:
            send_message(chat_id, f"Ошибка запроса к DexScreener: {e}")
        return "ok"
    except requests.RequestException as e:
        send_message(chat_id, f"Ошибка запроса к DexScreener: {e}")
        return "ok"

    matches = best_token_matches(dex_query, pairs)

    if not matches:
        send_message(chat_id, "Ничего не найдено по такому тикеру.")
        return "ok"

    top = matches[0]
    binance_badge = "✅ Binance Futures" if is_on_binance_futures else "⚠️ нет на Binance Futures — сверь вручную"

    # "Настоящая" неоднозначность — когда у второго варианта ликвидность
    # хотя бы 15% от лидера. Если разрыв огромный — не грузим деталями,
    # просто отдаём лучший вариант максимально быстро.
    is_ambiguous = len(matches) > 1 and matches[1]["liquidity"] >= 0.15 * top["liquidity"]

    if not is_ambiguous:
        send_message(
            chat_id,
            f"{top['symbol']} [{top['chain']}] · {binance_badge}\n"
            f"https://gmgn.ai/{top['chain']}/token/{top['address']}",
        )
        return "ok"

    lines = []
    for i, m in enumerate(matches[:3], start=1):
        liq = format_liquidity(m["liquidity"])
        age = format_age(m["created_at"])
        lines.append(
            f"{i}. {m['name']} ({m['symbol']}) [{m['chain']}]\n"
            f"   Ликвидность: {liq} · Возраст пары: {age}\n"
            f"   https://gmgn.ai/{m['chain']}/token/{m['address']}"
        )
    send_message(
        chat_id,
        f"{binance_badge}\n\n"
        "Нашлось несколько похожих токенов, уточни какой нужен:\n\n" + "\n\n".join(lines),
    )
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
BOT_TOKEN = os.environ["BOT_TOKEN"]
TELEGRAM_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
WEBHOOK_PATH = f"/webhook/{BOT_TOKEN}"

DEXSCREENER_SEARCH = "https://api.dexscreener.com/latest/dex/search"

# chainId в ответе DexScreener -> код сети в URL gmgn.ai
CHAIN_TO_GMGN = {
    "ethereum": "eth",
    "bsc": "bsc",
    "solana": "sol",
    "polygon": "polygon",
    "arbitrum": "arb",
    "optimism": "op",
    "base": "base",
    "avalanche": "avax",
    "fantom": "ftm",
    "tron": "tron",
}

MAX_RESULTS = 3               # сколько разных сетей/токенов максимум показываем
CACHE_TTL_SECONDS = 300        # 5 минут — заметно снижает число запросов при повторных проверках

_search_cache = {}  # query -> (timestamp, pairs)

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

    for sep in ("/", "-", "_", " "):
        if sep in t:
            t = t.split(sep)[0]
            break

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


REQUEST_HEADERS = {
    # Без "браузерного" User-Agent DexScreener/Cloudflare нередко режет
    # запросы как бота — это чаще реальная причина 429/403, чем сам лимит.
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}


def _cached_get(url, params=None, timeout=10, retries=2):
    """GET с повторами при 429/403 (rate limit / анти-бот блок) и растущей паузой."""
    last_exc = None
    for attempt in range(retries + 1):
        resp = requests.get(url, params=params, headers=REQUEST_HEADERS, timeout=timeout)
        if resp.status_code in (429, 403):
            last_exc = requests.exceptions.HTTPError(f"{resp.status_code} blocked", response=resp)
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))  # 1.5s, 3s, ...
                continue
            raise last_exc
        resp.raise_for_status()
        return resp
    raise last_exc


def find_pairs(query: str):
    """Ищем DEX-пары по запросу через DexScreener."""
    q = query.lower()
    cached = _search_cache.get(q)
    if cached and time.time() - cached[0] < CACHE_TTL_SECONDS:
        return cached[1]

    resp = _cached_get(DEXSCREENER_SEARCH, params={"q": query})
    pairs = resp.json().get("pairs") or []

    _search_cache[q] = (time.time(), pairs)
    return pairs


def best_token_matches(query: str, pairs: list):
    """
    Из всех найденных пар выбираем по одной (самой ликвидной) на каждый
    уникальный токен+сеть. Сначала пробуем точное совпадение по тикеру,
    если такого нет — берём всё, что нашлось.
    """
    q = query.lower()
    exact = [p for p in pairs if (p.get("baseToken") or {}).get("symbol", "").lower() == q]
    pool = exact if exact else pairs

    best = {}  # (chain, address) -> dict с деталями пары
    for p in pool:
        gmgn_chain = CHAIN_TO_GMGN.get(p.get("chainId"))
        if not gmgn_chain:
            continue
        base = p.get("baseToken") or {}
        address = base.get("address")
        if not address:
            continue
        liquidity = (p.get("liquidity") or {}).get("usd") or 0
        key = (gmgn_chain, address)
        if key not in best or liquidity > best[key]["liquidity"]:
            best[key] = {
                "liquidity": liquidity,
                "chain": gmgn_chain,
                "address": address,
                "symbol": (base.get("symbol") or "").upper(),
                "name": base.get("name") or "",
                "created_at": p.get("pairCreatedAt"),  # unix ms или None
            }

    ordered = sorted(best.values(), key=lambda x: x["liquidity"], reverse=True)
    return ordered[:MAX_RESULTS]


def format_liquidity(usd: float) -> str:
    if usd >= 1_000_000:
        return f"${usd / 1_000_000:.1f}M"
    if usd >= 1_000:
        return f"${usd / 1_000:.1f}K"
    return f"${usd:.0f}"


def format_age(created_at_ms):
    if not created_at_ms:
        return "возраст неизвестен"
    days = (time.time() - created_at_ms / 1000) / 86400
    if days < 1:
        return "< 1 дня"
    if days < 30:
        return f"{int(days)} дн."
    if days < 365:
        return f"{int(days / 30)} мес."
    return f"{days / 365:.1f} г."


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
        pairs = find_pairs(ticker)
        if not pairs and ticker != text.strip().upper():
            pairs = find_pairs(text.strip())
    except requests.exceptions.HTTPError as e:
        if getattr(e.response, "status_code", None) == 429:
            send_message(chat_id, "DexScreener временно ограничил запросы. Подожди немного и попробуй снова.")
        else:
            send_message(chat_id, f"Ошибка запроса к DexScreener: {e}")
        return "ok"
    except requests.RequestException as e:
        send_message(chat_id, f"Ошибка запроса к DexScreener: {e}")
        return "ok"

    matches = best_token_matches(ticker, pairs)

    if not matches:
        send_message(chat_id, "Ничего не найдено по такому тикеру.")
        return "ok"

    top = matches[0]
    # "Настоящая" неоднозначность — когда у второго варианта ликвидность
    # хотя бы 15% от лидера. Если разрыв огромный — не грузим деталями,
    # просто отдаём лучший вариант максимально быстро.
    is_ambiguous = len(matches) > 1 and matches[1]["liquidity"] >= 0.15 * top["liquidity"]

    if not is_ambiguous:
        send_message(
            chat_id,
            f"{top['symbol']} [{top['chain']}]: https://gmgn.ai/{top['chain']}/token/{top['address']}",
        )
        return "ok"

    lines = []
    for i, m in enumerate(matches[:3], start=1):
        liq = format_liquidity(m["liquidity"])
        age = format_age(m["created_at"])
        lines.append(
            f"{i}. {m['name']} ({m['symbol']}) [{m['chain']}]\n"
            f"   Ликвидность: {liq} · Возраст пары: {age}\n"
            f"   https://gmgn.ai/{m['chain']}/token/{m['address']}"
        )
    send_message(
        chat_id,
        "Нашлось несколько похожих токенов, уточни какой нужен:\n\n" + "\n\n".join(lines),
    )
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
