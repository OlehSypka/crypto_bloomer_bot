"""
Крипто-сводка в Telegram: BTC, ETH, SOXL, лидеры роста, индекс страха и жадности,
новости за последние 24 часа. Запускается по расписанию (cron на Render) и
отправляет сообщение в 15:00 и 18:00 по Будапешту.

Это информационная сводка, а не торговые сигналы: скрипт специально не даёт
рекомендаций «покупать/продавать».

Переменные окружения:
  TELEGRAM_BOT_TOKEN  — токен бота от @BotFather (обязательно)
  TELEGRAM_CHAT_ID    — куда слать; если пусто, берётся чат последнего, кто написал боту
  ANTHROPIC_API_KEY   — необязательно; если есть, новости пересказывает Claude
  ANTHROPIC_MODEL     — необязательно, по умолчанию claude-sonnet-5-5
  SEND_HOURS          — часы отправки по местному времени, по умолчанию "15,18"
  TIMEZONE            — по умолчанию Europe/Budapest
  FORCE_RUN=1         — отправить сразу, не проверяя время (для теста)
"""

import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

UA = {"User-Agent": "Mozilla/5.0 (crypto-svodka-bot)"}
TZ = ZoneInfo(os.getenv("TIMEZONE", "Europe/Budapest"))

NEWS_FEEDS = [
    ("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
    ("Cointelegraph", "https://cointelegraph.com/rss"),
    ("Decrypt", "https://decrypt.co/feed"),
    ("The Block", "https://www.theblock.co/rss.xml"),
    ("Yahoo Finance: SOXL", "https://feeds.finance.yahoo.com/rss/2.0/headline?s=SOXL&region=US&lang=en-US"),
]


# ---------- сеть ----------

def http_get(url, timeout=20, retries=3):
    """GET с повтором при 429 (слишком много запросов): у бесплатных API общие лимиты на IP сервера."""
    import time
    import urllib.error
    headers = dict(UA)
    cg_key = os.getenv("COINGECKO_API_KEY")
    if cg_key and "api.coingecko.com" in url:
        headers["x-cg-demo-api-key"] = cg_key
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == retries:
                raise
            wait = 20 * (attempt + 1)
            try:
                wait = max(wait, min(int(e.headers.get("Retry-After", 0)), 90))
            except (TypeError, ValueError):
                pass
            print(f"[429] {url.split('?')[0]} — жду {wait} с и пробую снова", file=sys.stderr)
            time.sleep(wait)


def get_json(url):
    return json.loads(http_get(url))


def post_json(url, payload, headers=None, timeout=120):
    data = json.dumps(payload).encode()
    h = {"Content-Type": "application/json", **UA, **(headers or {})}
    req = urllib.request.Request(url, data=data, headers=h, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


# ---------- данные рынка ----------

def fmt_usd(x):
    if x is None:
        return "—"
    if x >= 1e12:
        return f"${x / 1e12:.2f} трлн"
    if x >= 1e9:
        return f"${x / 1e9:.1f} млрд"
    if x >= 1e6:
        return f"${x / 1e6:.0f} млн"
    if x >= 1:
        return f"${x:,.2f}".replace(",", " ")
    return f"${x:.6f}"


def fmt_pct(x):
    return "—" if x is None else f"{x:+.1f}%"


def crypto_market(pages=4):
    """Топ-1000 монет по капитализации (4 страницы по 250) с CoinGecko."""
    import time
    coins = []
    for page in range(1, pages + 1):
        url = (
            "https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd"
            f"&order=market_cap_desc&per_page=250&page={page}"
            "&price_change_percentage=24h,7d"
        )
        try:
            coins += get_json(url)
        except Exception as e:
            if page == 1:
                raise
            print(f"[coingecko] страница {page}: {e}", file=sys.stderr)
        time.sleep(6)  # бесплатный API CoinGecko ограничивает частоту запросов
    return coins


# Фильтр «малая капитализация + сильный рост» (можно поменять через переменные окружения)
PUMP_MIN_GAIN = float(os.getenv("PUMP_MIN_GAIN", "20"))          # рост за 24ч, %
PUMP_MAX_CAP = float(os.getenv("PUMP_MAX_CAP", "300000000"))      # капитализация до $300 млн
PUMP_MIN_CAP = float(os.getenv("PUMP_MIN_CAP", "5000000"))        # и от $5 млн
PUMP_MIN_VOLUME = float(os.getenv("PUMP_MIN_VOLUME", "1000000"))  # объём от $1 млн
PUMP_COUNT = int(os.getenv("PUMP_COUNT", "7"))


def global_market():
    return get_json("https://api.coingecko.com/api/v3/global")["data"]


def fear_greed():
    d = get_json("https://api.alternative.me/fng/?limit=2")["data"]
    return d[0], (d[1] if len(d) > 1 else None)


def soxl_quote():
    url = "https://query1.finance.yahoo.com/v8/finance/chart/SOXL?range=7d&interval=1d"
    res = get_json(url)["chart"]["result"][0]
    meta = res["meta"]
    closes = [c for c in res["indicators"]["quote"][0]["close"] if c is not None]
    price = meta.get("regularMarketPrice")
    prev = meta.get("chartPreviousClose") or meta.get("previousClose")
    # Изменение за день: текущая цена против предыдущего закрытия
    day_prev = closes[-2] if len(closes) >= 2 else prev
    d1 = (price / day_prev - 1) * 100 if price and day_prev else None
    d7 = (price / closes[0] - 1) * 100 if price and closes else None
    return {"price": price, "d1": d1, "d7": d7, "state": meta.get("marketState")}


# ---------- новости ----------

def strip_html(s):
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def news_last_24h(max_per_feed=12):
    since = datetime.now(timezone.utc) - timedelta(hours=24)
    items = []
    for source, url in NEWS_FEEDS:
        try:
            root = ElementTree.fromstring(http_get(url, retries=0))
        except Exception as e:  # один источник не должен ронять всю сводку
            print(f"[news] {source}: {e}", file=sys.stderr)
            continue
        n = 0
        for it in root.iter("item"):
            title = strip_html(it.findtext("title"))
            link = (it.findtext("link") or "").strip()
            desc = strip_html(it.findtext("description"))[:400]
            pub = it.findtext("pubDate")
            try:
                dt = parsedate_to_datetime(pub) if pub else None
            except Exception:
                dt = None
            if dt and dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if dt and dt < since:
                continue
            items.append({"source": source, "title": title, "link": link, "desc": desc,
                          "time": dt.isoformat() if dt else ""})
            n += 1
            if n >= max_per_feed:
                break
    return items


# ---------- пересказ новостей через Claude (необязательно) ----------

SYSTEM_PROMPT = """Ты готовишь короткую информационную сводку по крипторынку для Telegram на русском языке.
Правила:
- Никаких торговых рекомендаций, сигналов «покупать/продавать», целевых цен и прогнозов от своего имени.
- Мнения аналитиков и компаний пересказывай только с указанием, кто это сказал (по данным из новостей). Ничего не выдумывай.
- Пиши простым языком, без жаргона. Обычный текст без Markdown, можно эмодзи для пунктов.
- Структура: «Главное за сутки» (3–6 пунктов), «Что говорят аналитики» (если в новостях есть мнения), «На что обратить внимание» (события и риски ближайших дней).
- Объём не больше 1800 символов."""


def summarize_with_claude(news, market_text):
    key = os.getenv("ANTHROPIC_API_KEY")
    if not key or not news:
        return None
    lines = [f"- [{n['source']}] {n['title']} — {n['desc']}" for n in news[:60]]
    user = (
        "Данные рынка на сейчас:\n" + market_text +
        "\n\nНовости за последние 24 часа:\n" + "\n".join(lines)
    )
    try:
        resp = post_json(
            "https://api.anthropic.com/v1/messages",
            {
                "model": os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5-5"),
                "max_tokens": 1500,
                "system": SYSTEM_PROMPT,
                "messages": [{"role": "user", "content": user}],
            },
            headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
        )
        return "".join(b.get("text", "") for b in resp.get("content", [])).strip()
    except Exception as e:
        print(f"[claude] {e}", file=sys.stderr)
        return None


# ---------- сборка сообщения ----------

def build_message():
    now = datetime.now(TZ)
    parts = [f"📊 Крипто-сводка · {now:%d.%m.%Y %H:%M}"]
    market_lines = []

    # Крипта
    try:
        coins = crypto_market()
        by_id = {c["id"]: c for c in coins}
        lines = []
        for cid, label in (("bitcoin", "BTC"), ("ethereum", "ETH")):
            c = by_id.get(cid)
            if c:
                lines.append(
                    f"{label}: {fmt_usd(c['current_price'])} | 24ч {fmt_pct(c.get('price_change_percentage_24h_in_currency'))}"
                    f" | 7д {fmt_pct(c.get('price_change_percentage_7d_in_currency'))} | кап. {fmt_usd(c.get('market_cap'))}"
                )
        parts.append("\n".join(lines))
        market_lines += lines

        # Лидеры роста среди топ-250 по капитализации (отсекаем совсем мелкие монеты,
        # где «рост» часто бывает накачкой без ликвидности)
        stable = {"usdt", "usdc", "dai", "fdusd", "tusd", "usde", "pyusd", "usds"}
        pumps = [
            c for c in coins
            if (c.get("price_change_percentage_24h_in_currency") or 0) >= PUMP_MIN_GAIN
            and c["symbol"].lower() not in stable
            and PUMP_MIN_CAP <= (c.get("market_cap") or 0) <= PUMP_MAX_CAP
            and (c.get("total_volume") or 0) >= PUMP_MIN_VOLUME
        ]
        pumps.sort(key=lambda c: c["price_change_percentage_24h_in_currency"], reverse=True)
        pumps = pumps[:PUMP_COUNT]

        title = (f"🚀 Малая капитализация, сильный рост за 24ч"
                 f" (от +{PUMP_MIN_GAIN:.0f}%, кап. до {fmt_usd(PUMP_MAX_CAP)}, объём от {fmt_usd(PUMP_MIN_VOLUME)}):")
        if pumps:
            g = [title]
            for c in pumps:
                cap = c.get("market_cap") or 0
                vol = c.get("total_volume") or 0
                ratio = vol / cap * 100 if cap else None
                g.append(
                    f"• {c['symbol'].upper()} ({c['name']}): 24ч {fmt_pct(c['price_change_percentage_24h_in_currency'])},"
                    f" 7д {fmt_pct(c.get('price_change_percentage_7d_in_currency'))},"
                    f" цена {fmt_usd(c['current_price'])}, кап. {fmt_usd(cap)},"
                    f" объём {fmt_usd(vol)}" + (f" ({ratio:.0f}% от кап.)" if ratio is not None else "")
                )
            g.append("Объём больше половины капитализации — признак ажиотажной торговли. "
                     "После таких взлётов цена часто откатывает, но когда и насколько — заранее не знает никто.")
            parts.append("\n".join(g))
            market_lines += g[:-1]
        else:
            parts.append(title + "\nСегодня таких монет нет.")
    except Exception as e:
        print(f"[coingecko] {e}", file=sys.stderr)
        parts.append("Крипта: данные CoinGecko сейчас недоступны.")

    # Общий рынок
    try:
        gm = global_market()
        cap = gm["total_market_cap"]["usd"]
        line = (
            f"🌐 Весь рынок: {fmt_usd(cap)} ({fmt_pct(gm.get('market_cap_change_percentage_24h_usd'))} за 24ч),"
            f" доля BTC {gm['market_cap_percentage']['btc']:.1f}%"
        )
        parts.append(line)
        market_lines.append(line)
    except Exception as e:
        print(f"[global] {e}", file=sys.stderr)

    # Страх и жадность
    try:
        cur, prev = fear_greed()
        line = f"😨 Индекс страха и жадности: {cur['value']} ({cur['value_classification']})"
        if prev:
            line += f", вчера {prev['value']}"
        parts.append(line)
        market_lines.append(line)
    except Exception as e:
        print(f"[fng] {e}", file=sys.stderr)

    # SOXL
    try:
        q = soxl_quote()
        state = {"REGULAR": "биржа открыта", "PRE": "премаркет", "POST": "постмаркет"}.get(
            q["state"], "биржа закрыта, цена последнего закрытия"
        )
        line = (
            f"📈 SOXL (ETF на полупроводники с плечом 3x, не крипта): {fmt_usd(q['price'])}"
            f" | день {fmt_pct(q['d1'])} | 7д {fmt_pct(q['d7'])} | {state}"
        )
        parts.append(line)
        market_lines.append(line)
    except Exception as e:
        print(f"[soxl] {e}", file=sys.stderr)
        parts.append("📈 SOXL: котировка сейчас недоступна.")

    # Новости
    news = news_last_24h()
    summary = summarize_with_claude(news, "\n".join(market_lines))
    if summary:
        parts.append("📰 " + summary)
    elif news:
        h = ["📰 Заголовки за 24 часа:"]
        for n in news[:8]:
            h.append(f"• [{n['source']}] {n['title']}\n  {n['link']}")
        parts.append("\n".join(h))
    else:
        parts.append("📰 Новости сейчас не загрузились.")

    parts.append("ℹ️ Это сводка фактов, а не инвестиционный совет. Решения принимаете вы.")
    return "\n\n".join(parts)


# ---------- Telegram ----------

def tg(method, payload):
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        sys.exit("Не задан TELEGRAM_BOT_TOKEN: добавьте токен бота в Render → Environment.")
    return post_json(f"https://api.telegram.org/bot{token}/{method}", payload, timeout=30)


def resolve_chat_id():
    cid = os.getenv("TELEGRAM_CHAT_ID")
    if cid:
        return cid
    upd = tg("getUpdates", {"limit": 100}).get("result", [])
    for u in reversed(upd):
        msg = u.get("message") or u.get("edited_message")
        if msg:
            print(f"[telegram] chat id = {msg['chat']['id']} (добавьте его в TELEGRAM_CHAT_ID)")
            return msg["chat"]["id"]
    sys.exit("Не знаю, куда отправлять: напишите боту любое сообщение или задайте TELEGRAM_CHAT_ID.")


def send(text):
    chat_id = resolve_chat_id()
    # Ограничение Telegram — 4096 символов на сообщение
    chunks, buf = [], ""
    for block in text.split("\n\n"):
        if len(buf) + len(block) + 2 > 4000:
            chunks.append(buf)
            buf = ""
        buf = f"{buf}\n\n{block}" if buf else block
    if buf:
        chunks.append(buf)
    for c in chunks:
        tg("sendMessage", {"chat_id": chat_id, "text": c[:4096], "disable_web_page_preview": True})


def should_run():
    if os.getenv("FORCE_RUN") == "1":
        return True
    hours = {int(h) for h in os.getenv("SEND_HOURS", "15,18").split(",") if h.strip()}
    return datetime.now(TZ).hour in hours


if __name__ == "__main__":
    if "--dry-run" in sys.argv:
        print(build_message())
    elif should_run():
        if not os.getenv("TELEGRAM_BOT_TOKEN", "").strip():
            sys.exit("Не задан TELEGRAM_BOT_TOKEN: добавьте токен бота в Render → Environment.")
        send(build_message())
        print("Отправлено.")
    else:
        print(f"Сейчас {datetime.now(TZ):%H:%M} по {TZ.key} — не время отправки, выхожу.")
