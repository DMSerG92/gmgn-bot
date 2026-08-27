"""
Telegram-бот (webhook-версия для Render.com, бесплатный тариф).

Тикер -> поиск через DexScreener (основной источник) с автоматическим
переключением на CoinGecko, если DexScreener заблокирован/недоступен ->
ссылка на gmgn.ai. Плюс сверка с публичным списком бессрочных USDT-фьючерсов
Binance для дополнительного подтверждения тикера.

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
ASTER_TICKER_PRICE = "https://fapi.asterdex.com/fapi/v1/ticker/price"
COINGECKO_SEARCH = "https://api.coingecko.com/api/v3/search"
COINGECKO_COIN = "https://api.coingecko.com/api/v3/coins/{id}"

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

# platform id в ответе CoinGecko -> код сети в URL gmgn.ai (резервный источник)
CG_PLATFORM_TO_GMGN = {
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

MAX_RESULTS = 3               # сколько разных сетей/токенов максимум показываем
CACHE_TTL_SECONDS = 300        # 5 минут — заметно снижает число запросов при повторных проверках
BINANCE_CACHE_TTL_SECONDS = 6 * 3600  # список фьючерсов Binance меняется редко
LOW_LIQUIDITY_USD = 5000       # ниже этого — считаем рынок практически мёртвым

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


BINANCE_RETRY_AFTER_FAILURE_SECONDS = 3600  # если Binance недоступен (451/бан IP) — не долбим его каждое сообщение


def get_binance_futures_bases():
    """
    Множество всех baseAsset бессрочных USDT-фьючерсов на Binance
    (например {'BTC','ETH','BONK','1000BONK',...}). Кэшируется на 6 часов —
    список меняется редко, а сам эндпоинт публичный и без лимитов для нас.

    На части хостингов (например Render) Binance отдаёт 451 — geo-блок
    по IP датацентра, это ПОСТОЯННОЕ ограничение, а не временный лимит.
    В таком случае не пытаемся снова при каждом сообщении, а ждём час.
    """
    now = time.time()
    if now - _binance_futures_cache["ts"] < BINANCE_CACHE_TTL_SECONDS and _binance_futures_cache["bases"]:
        return _binance_futures_cache["bases"]

    if (
        not _binance_futures_cache["bases"]
        and now - _binance_futures_cache.get("last_attempt", 0) < BINANCE_RETRY_AFTER_FAILURE_SECONDS
    ):
        return _binance_futures_cache["bases"]  # недавно уже не получилось — не пробуем зря

    _binance_futures_cache["last_attempt"] = now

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
    except requests.exceptions.HTTPError as e:
        status = getattr(e.response, "status_code", None)
        if status == 451:
            log.warning("Binance Futures API недоступен из этого региона/IP (451) — повторим через час")
        else:
            log.warning("Binance Futures API вернул ошибку: %s", e)
        return _binance_futures_cache["bases"]
    except requests.RequestException as e:
        log.warning("Не удалось получить Binance Futures exchangeInfo: %s", e)
        return _binance_futures_cache["bases"]  # что было в кэше (может быть пусто) — не валим ответ бота


def strip_binance_multiplier(symbol: str) -> str:
    """1000BONK -> BONK, 1000000MOG -> MOG и т.д."""
    for prefix in BINANCE_MULTIPLIER_PREFIXES:
        if symbol.startswith(prefix) and len(symbol) > len(prefix) + 1:
            return symbol[len(prefix):]
    return symbol


def get_aster_price(binance_style_symbol: str):
    """
    Текущая цена бессрочного контракта <symbol>USDT на Aster DEX (тот же
    формат тикеров, что у Binance Futures, включая множители типа 1000BONK).
    Возвращает None, если такого контракта на Aster нет — это нормально,
    не все токены там торгуются.
    """
    try:
        resp = requests.get(
            ASTER_TICKER_PRICE,
            params={"symbol": f"{binance_style_symbol}USDT"},
            headers=REQUEST_HEADERS,
            timeout=8,
        )
        if resp.status_code != 200:
            return None
        price = resp.json().get("price")
        return float(price) if price is not None else None
    except (requests.RequestException, ValueError, TypeError):
        return None


def format_price(usd: float) -> str:
    if not usd:
        return "$0"
    if usd >= 1:
        formatted = f"{usd:,.4f}".rstrip("0")
        if formatted.endswith("."):
            formatted += "0"
        return f"${formatted}"
    formatted = f"{usd:.10f}".rstrip("0")
    if formatted.endswith("."):
        formatted += "0"
    return f"${formatted}"


def find_pairs(query: str):
    """Ищем DEX-пары по запросу через DexScreener (может кинуть HTTPError 429/403)."""
    q = query.lower()
    cache_key = f"dex:{q}"
    cached = _search_cache.get(cache_key)
    if cached and time.time() - cached[0] < CACHE_TTL_SECONDS:
        return cached[1]

    resp = _cached_get(DEXSCREENER_SEARCH, params={"q": query})
    pairs = resp.json().get("pairs") or []

    _search_cache[cache_key] = (time.time(), pairs)
    return pairs


def coingecko_matches(query: str):
    """
    Резервный источник на случай, если DexScreener заблокирован/недоступен.
    Возвращает список в том же формате, что и best_token_matches (liquidity
    и created_at у CoinGecko недоступны — ставим 0/None, помечаем source).
    """
    q = query.lower()
    cache_key = f"cg:{q}"
    cached = _search_cache.get(cache_key)
    if cached and time.time() - cached[0] < CACHE_TTL_SECONDS:
        return cached[1]

    resp = _cached_get(COINGECKO_SEARCH, params={"query": query})
    coins = resp.json().get("coins", [])
    exact_symbol = [c for c in coins if (c.get("symbol") or "").lower() == q]
    exact_name = [c for c in coins if (c.get("name") or "").lower() == q]
    partial = [
        c for c in coins
        if q in (c.get("symbol") or "").lower() or q in (c.get("name") or "").lower()
    ]
    pool = (exact_symbol or exact_name or partial)[:3]  # НЕ "or coins" — иначе мусор; максимум 3 — экономим запросы

    result = []
    for c in pool:
        try:
            r2 = _cached_get(
                COINGECKO_COIN.format(id=c["id"]),
                params={
                    "localization": "false", "tickers": "false", "market_data": "false",
                    "community_data": "false", "developer_data": "false",
                },
            )
        except requests.RequestException:
            continue
        platforms = r2.json().get("platforms", {}) or {}
        for platform_id, address in platforms.items():
            if not address:
                continue
            gmgn_chain = CG_PLATFORM_TO_GMGN.get(platform_id)
            if not gmgn_chain:
                continue
            result.append({
                "liquidity": 0,
                "chain": gmgn_chain,
                "address": address,
                "symbol": (c.get("symbol") or "").upper(),
                "name": c.get("name") or "",
                "created_at": None,
                "source": "coingecko",
            })
        if len(result) >= MAX_RESULTS:
            break

    result = result[:MAX_RESULTS]
    _search_cache[cache_key] = (time.time(), result)
    return result


def get_matches(query: str):
    """
    Единая точка входа: сперва DexScreener, при блокировке/ошибке или
    пустом результате — автоматический переход на CoinGecko.
    Возвращает (matches, source_name).
    """
    try:
        pairs = find_pairs(query)
        matches = best_token_matches(query, pairs)
        for m in matches:
            m["source"] = "dexscreener"
        if matches:
            return matches, "dexscreener"
    except requests.RequestException:
        log.warning("DexScreener недоступен, пробуем CoinGecko")

    try:
        matches = coingecko_matches(query)
        return matches, "coingecko"
    except requests.RequestException as e:
        raise e


def best_token_matches(query: str, pairs: list):
    """
    Из всех найденных пар выбираем по одной (самой ликвидной) на каждый
    уникальный токен+сеть. Порядок фильтров — от строгого к мягкому:
    1) точное совпадение по тикеру
    2) точное совпадение по названию
    3) тикер/название СОДЕРЖИТ запрос как часть
    Если совпадений нет вообще ни на одном уровне — возвращаем пусто,
    а НЕ первый попавшийся ликвидный токен (иначе бот подсунет
    случайный несвязанный токен, как было с AKE вместо ASTER).
    """
    q = query.lower()

    def _base(p):
        return p.get("baseToken") or {}

    exact_symbol = [p for p in pairs if _base(p).get("symbol", "").lower() == q]
    exact_name = [p for p in pairs if _base(p).get("name", "").lower() == q]
    partial = [
        p for p in pairs
        if q in _base(p).get("symbol", "").lower() or q in _base(p).get("name", "").lower()
    ]

    pool = exact_symbol or exact_name or partial  # НЕ "or pairs" — иначе мусор

    best = {}  # (chain, address) -> dict с деталями пары
    for p in pool:
        gmgn_chain = CHAIN_TO_GMGN.get(p.get("chainId"))
        if not gmgn_chain:
            continue
        base = _base(p)
        address = base.get("address")
        if not address:
            continue
        liquidity = (p.get("liquidity") or {}).get("usd") or 0
        try:
            price_usd = float(p.get("priceUsd")) if p.get("priceUsd") is not None else 0
        except (ValueError, TypeError):
            price_usd = 0
        key = (gmgn_chain, address)
        if key not in best or liquidity > best[key]["liquidity"]:
            best[key] = {
                "liquidity": liquidity,
                "price_usd": price_usd,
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
    binance_check_failed = not binance_bases  # запрос к Binance не удался — не значит "нет такого тикера"
    is_on_binance_futures = ticker in binance_bases
    dex_query = strip_binance_multiplier(ticker) if is_on_binance_futures else ticker

    try:
        matches, source = get_matches(dex_query)
        if not matches and dex_query != text.strip().upper():
            matches, source = get_matches(text.strip())
    except requests.exceptions.HTTPError as e:
        if getattr(e.response, "status_code", None) in (429, 403):
            send_message(chat_id, "И DexScreener, и CoinGecko сейчас недоступны/ограничены. Подожди немного и попробуй снова.")
        else:
            send_message(chat_id, f"Ошибка запроса: {e}")
        return "ok"
    except requests.RequestException as e:
        send_message(chat_id, f"Ошибка запроса: {e}")
        return "ok"

    if not matches:
        send_message(chat_id, "Ничего не найдено по такому тикеру.")
        return "ok"

    top = matches[0]
    if binance_check_failed:
        binance_badge = "❔ не удалось проверить Binance Futures"
    elif is_on_binance_futures:
        binance_badge = "✅ Binance Futures"
    else:
        binance_badge = "⚠️ нет на Binance Futures — сверь вручную"
    source_note = "" if source == "dexscreener" else " · через CoinGecko (без данных о ликвидности, сверь вручную)"

    low_liq_warning = ""
    if source == "dexscreener" and top["liquidity"] < LOW_LIQUIDITY_USD:
        low_liq_warning = (
            f"\n⚠️ Очень низкая ликвидность (${top['liquidity']:.0f}) — рынок практически "
            "мёртв, графика/котировок нормальных не будет. Похоже, это не тот токен, "
            "либо он уже не торгуется."
        )

    aster_line = ""
    if source == "dexscreener" and top.get("price_usd"):
        aster_price = get_aster_price(ticker)
        if aster_price:
            gmgn_price = top["price_usd"]
            diff_pct = (aster_price - gmgn_price) / gmgn_price * 100
            aster_line = (
                f"\n\nAster: {format_price(aster_price)} · gmgn/DEX: {format_price(gmgn_price)}"
                f"\nРасхождение: {diff_pct:+.2f}%"
            )

    # "Настоящая" неоднозначность — когда у второго варианта ликвидность
    # хотя бы 15% от лидера (для CoinGecko-фолбэка, где ликвидности нет,
    # несколько найденных совпадений тоже считаем неоднозначностью).
    if source == "dexscreener":
        is_ambiguous = len(matches) > 1 and matches[1]["liquidity"] >= 0.15 * top["liquidity"]
    else:
        is_ambiguous = len(matches) > 1

    if not is_ambiguous:
        send_message(
            chat_id,
            f"{top['symbol']} [{top['chain']}] · {binance_badge}{source_note}\n"
            f"https://gmgn.ai/{top['chain']}/token/{top['address']}{aster_line}{low_liq_warning}",
        )
        return "ok"

    lines = []
    for i, m in enumerate(matches[:3], start=1):
        if m.get("source") == "coingecko":
            lines.append(
                f"{i}. {m['name']} ({m['symbol']}) [{m['chain']}]\n"
                f"   https://gmgn.ai/{m['chain']}/token/{m['address']}"
            )
        else:
            liq = format_liquidity(m["liquidity"])
            age = format_age(m["created_at"])
            lines.append(
                f"{i}. {m['name']} ({m['symbol']}) [{m['chain']}]\n"
                f"   Ликвидность: {liq} · Возраст пары: {age}\n"
                f"   https://gmgn.ai/{m['chain']}/token/{m['address']}"
            )
    send_message(
        chat_id,
        f"{binance_badge}{source_note}\n\n"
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
