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


def send_message(chat_id, text):
    try:
        requests.post(
            f"{TELEGRAM_API}/sendMessage",
            json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
            timeout=10,
        )
    except requests.RequestException:
        log.exception("Failed to send message")


def find_coin_candidates(ticker: str):
    resp = requests.get(COINGECKO_SEARCH, params={"query": ticker}, timeout=10)
    resp.raise_for_status()
    coins = resp.json().get("coins", [])
    exact = [c for c in coins if c.get("symbol", "").lower() == ticker.lower()]
    return exact or coins[:5]


def get_addresses_for_coin(coin_id: str):
    resp = requests.get(COINGECKO_COIN.format(id=coin_id), timeout=10)
    resp.raise_for_status()
    data = resp.json()
    platforms = data.get("platforms", {}) or {}
    result = []
    for platform_id, address in platforms.items():
        if not address:
            continue
        gmgn_chain = PLATFORM_TO_GMGN.get(platform_id)
        if gmgn_chain:
            result.append((gmgn_chain, address))
    return result, data.get("name", coin_id), data.get("symbol", "").upper()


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

    try:
        candidates = find_coin_candidates(text)
    except requests.RequestException as e:
        send_message(chat_id, f"Ошибка запроса к CoinGecko: {e}")
        return "ok"

    if not candidates:
        send_message(chat_id, "Ничего не найдено по такому тикеру.")
        return "ok"

    any_sent = False
    for coin in candidates:
        try:
            addresses, name, symbol = get_addresses_for_coin(coin["id"])
        except requests.RequestException:
            continue
        if not addresses:
            continue
        lines = [f"🔎 {name} ({symbol})"]
        for chain, address in addresses:
            lines.append(f"{chain}: https://gmgn.ai/{chain}/token/{address}")
        send_message(chat_id, "\n".join(lines))
        any_sent = True

    if not any_sent:
        send_message(
            chat_id,
            "Токен найден, но у него нет адреса контракта в базе CoinGecko "
            "(например, это монета без смарт-контракта вроде BTC).",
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
