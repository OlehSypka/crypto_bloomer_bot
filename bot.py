"""
Крипто-сводка в Telegram: BTC, ETH, золото, серебро, SOXL, перегретые монеты, индекс страха и жадности,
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
import math
import statistics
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
    ("Yahoo Finance: золото", "https://feeds.finance.yahoo.com/rss/2.0/headline?s=GC=F&region=US&lang=en-US"),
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


def daily_closes(coin_id, days=30):
    """Дневные цены монеты за последние N дней (последняя точка — текущая цена)."""
    import time
    url = (f"https://api.coingecko.com/api/v3/coins/{urllib.parse.quote(coin_id)}/market_chart"
           f"?vs_currency=usd&days={days}&interval=daily")
    try:
        prices = [p[1] for p in get_json(url).get("prices", []) if p and p[1] is not None]
    except Exception as e:
        print(f"[history] {coin_id}: {e}", file=sys.stderr)
        prices = []
    time.sleep(2.5)  # бережём лимит запросов CoinGecko
    return prices


def rsi(closes, n=14):
    """RSI по Уайлдеру: 0–100, выше 70 — перекупленность, ниже 30 — перепроданность."""
    if len(closes) < n + 1:
        return None
    diffs = [b - a for a, b in zip(closes, closes[1:])]
    gains = [max(d, 0) for d in diffs]
    losses = [max(-d, 0) for d in diffs]
    avg_g = sum(gains[:n]) / n
    avg_l = sum(losses[:n]) / n
    for g, l in zip(gains[n:], losses[n:]):
        avg_g = (avg_g * (n - 1) + g) / n
        avg_l = (avg_l * (n - 1) + l) / n
    if avg_l == 0:
        return 100.0
    return 100 - 100 / (1 + avg_g / avg_l)


def indicators(coin):
    """RSI(14), отрыв цены от средней за 7 дней (%), тренд относительно средней за 30 дней."""
    closes = daily_closes(coin["id"])
    price = coin.get("current_price") or (closes[-1] if closes else None)
    r = rsi(closes)
    sma7 = sum(closes[-7:]) / 7 if len(closes) >= 7 else None
    sma30 = sum(closes[-30:]) / len(closes[-30:]) if len(closes) >= 20 else None
    gap7 = (price / sma7 - 1) * 100 if price and sma7 else None
    gap30 = (price / sma30 - 1) * 100 if price and sma30 else None
    return {"rsi": r, "gap7": gap7, "gap30": gap30}


# Признаки перегрева (пороги можно поменять через переменные окружения)
HOT_GAIN_24H = float(os.getenv("HOT_GAIN_24H", "50"))    # рост за сутки, %
HOT_GAIN_7D = float(os.getenv("HOT_GAIN_7D", "100"))     # или рост за неделю, %
HOT_RSI = float(os.getenv("HOT_RSI", "80"))
HOT_GAP7 = float(os.getenv("HOT_GAP7", "50"))            # цена выше средней за 7д на, %
HOT_VOL_CAP = float(os.getenv("HOT_VOL_CAP", "100"))     # объём от капитализации, %
HOT_SMALL_CAP = PUMP_MAX_CAP


def heat_score(c, ind):
    d24 = c.get("price_change_percentage_24h_in_currency") or 0
    d7 = c.get("price_change_percentage_7d_in_currency") or 0
    cap = c.get("market_cap") or 0
    vol = c.get("total_volume") or 0
    checks = [
        ("рост", d24 >= HOT_GAIN_24H or d7 >= HOT_GAIN_7D),
        ("RSI", ind["rsi"] is not None and ind["rsi"] >= HOT_RSI),
        ("отрыв от средней", ind["gap7"] is not None and ind["gap7"] >= HOT_GAP7),
        ("объём", cap > 0 and vol / cap * 100 >= HOT_VOL_CAP),
        ("малая кап.", 0 < cap <= HOT_SMALL_CAP),
    ]
    return sum(ok for _, ok in checks), checks


def heat_label(score):
    return {5: "сильный перегрев", 4: "сильный перегрев", 3: "заметный перегрев",
            2: "слабый перегрев"}.get(score, "перегрева почти нет")


def rsi_note(r):
    if r is None:
        return "RSI — (мало истории)"
    if r >= 80:
        return f"RSI {r:.0f} (сильная перекупленность)"
    if r >= 70:
        return f"RSI {r:.0f} (перекупленность)"
    if r <= 30:
        return f"RSI {r:.0f} (перепроданность)"
    return f"RSI {r:.0f}"


def trending_ids():
    """Монеты, которые сейчас чаще всего ищут на CoinGecko (признак растущего внимания)."""
    try:
        return {c["item"]["id"] for c in get_json("https://api.coingecko.com/api/v3/search/trending").get("coins", [])}
    except Exception as e:
        print(f"[trending] {e}", file=sys.stderr)
        return set()


def momentum_note(c, trending):
    """Идёт ли ещё импульс: где цена относительно максимума суток и растёт ли внимание."""
    notes = []
    price, high = c.get("current_price"), c.get("high_24h")
    if price and high:
        off = (price / high - 1) * 100
        if off >= -5:
            notes.append("цена у максимума суток, импульс пока не сломан")
        elif off <= -15:
            notes.append(f"уже откатила на {abs(off):.0f}% от максимума суток")
        else:
            notes.append(f"на {abs(off):.0f}% ниже максимума суток")
    if c.get("id") in trending:
        notes.append("🔥 в трендах поиска CoinGecko, внимание к монете растёт")
    return "   Импульс: " + "; ".join(notes) if notes else ""


def global_market():
    return get_json("https://api.coingecko.com/api/v3/global")["data"]


def fear_greed():
    d = get_json("https://api.alternative.me/fng/?limit=2")["data"]
    return d[0], (d[1] if len(d) > 1 else None)


def soxl_quote(symbol="SOXL"):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?range=7d&interval=1d"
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


# ---------- Bybit: фандинг, открытый интерес, листинги ----------

BYBIT = "https://api.bybit.com"


class Bybit:
    """Публичные данные Bybit (без ключа). Любая ошибка — просто пропускаем блок."""

    def __init__(self):
        self.linear, self.spot = {}, {}
        try:
            for t in get_json(f"{BYBIT}/v5/market/tickers?category=linear")["result"]["list"]:
                self.linear[t["symbol"]] = t
        except Exception as e:
            print(f"[bybit] фьючерсы: {e}", file=sys.stderr)
        try:
            self.spot = {t["symbol"]: t for t in get_json(f"{BYBIT}/v5/market/tickers?category=spot")["result"]["list"]}
        except Exception as e:
            print(f"[bybit] спот: {e}", file=sys.stderr)

    @property
    def ok(self):
        return bool(self.linear or self.spot)

    def perp_symbol(self, sym):
        sym = sym.upper()
        for prefix in ("", "1000", "10000", "1000000"):
            if f"{prefix}{sym}USDT" in self.linear:
                return f"{prefix}{sym}USDT"
        return None

    def oi_change_24h(self, perp):
        try:
            rows = get_json(f"{BYBIT}/v5/market/open-interest?category=linear&symbol={perp}"
                            f"&intervalTime=1h&limit=25")["result"]["list"]  # новые сначала
            now, before = float(rows[0]["openInterest"]), float(rows[-1]["openInterest"])
            return (now / before - 1) * 100 if before else None
        except Exception as e:
            print(f"[bybit] OI {perp}: {e}", file=sys.stderr)
            return None

    def describe(self, sym, with_oi=True):
        """Строка про монету на Bybit: есть ли спот/фьючерс, фандинг, изменение открытого интереса."""
        if not self.ok:
            return ""
        spot = f"{sym.upper()}USDT" in self.spot
        perp = self.perp_symbol(sym)
        if not spot and not perp:
            return "Bybit: монеты нет ни на споте, ни во фьючерсах"
        parts = [f"Bybit: спот {'✅' if spot else '—'}, фьючерс {'✅' if perp else '— (шорт недоступен)'}"]
        if perp:
            t = self.linear[perp]
            try:
                fr = float(t.get("fundingRate") or 0) * 100
                if fr >= 0.05:
                    label = "высокий: почти все в лонг, рынок перекошен в рост"
                elif fr >= 0.02:
                    label = "повышенный: больше лонгов"
                elif fr <= -0.05:
                    label = "сильно отрицательный: почти все в шорт, возможен шорт-сквиз"
                elif fr < 0:
                    label = "отрицательный: больше шортов"
                else:
                    label = "обычный"
                parts.append(f"фандинг {fr:+.3f}% ({label})")
            except (TypeError, ValueError):
                pass
            try:
                oi_usd = float(t.get("openInterestValue") or 0)
                if oi_usd:
                    oi = f"открытый интерес {fmt_usd(oi_usd)}"
                    ch = self.oi_change_24h(perp) if with_oi else None
                    if ch is not None:
                        oi += f" ({fmt_pct(ch)} за 24ч"
                        oi += ", ставки с плечом быстро растут)" if ch >= 30 else ")"
                    parts.append(oi)
            except (TypeError, ValueError):
                pass
        return " · ".join(parts)


def bybit_listings(days=3, limit=20):
    """Анонсы Bybit о новых листингах и делистингах за последние N дней."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).timestamp() * 1000
    out = []
    for kind, label in (("new_crypto", "листинг"), ("delistings", "делистинг")):
        try:
            rows = get_json(f"{BYBIT}/v5/announcements/index?locale=en-US&type={kind}&limit={limit}")["result"]["list"]
        except Exception as e:
            print(f"[bybit] анонсы {kind}: {e}", file=sys.stderr)
            continue
        for a in rows:
            ts = float(a.get("dateTimestamp") or a.get("publishTime") or 0)
            if ts >= since:
                out.append({"kind": label, "title": a.get("title", "").strip(), "url": a.get("url", "")})
    return out


def mentioned_in(sym, announcements):
    pat = re.compile(rf"(?<![A-Z0-9]){re.escape(sym.upper())}(?![A-Z0-9])")
    return [a for a in announcements if pat.search(a["title"].upper())]


# ---------- тревоги: сильный перегрев + начало отката (проверка каждые 15 минут) ----------

ALERT_PREFILTER = float(os.getenv("ALERT_PREFILTER", "30"))     # рост за 24ч, % — кого вообще проверять
ALERT_MIN_SCORE = int(os.getenv("ALERT_MIN_SCORE", "4"))        # минимум признаков перегрева из 5
ALERT_OFF_HIGH = float(os.getenv("ALERT_OFF_HIGH", "10"))       # откат от максимума суток, %
ALERT_DROP_1H = float(os.getenv("ALERT_DROP_1H", "5"))          # падение за последний час, %
ALERT_REPEAT_HOURS = int(os.getenv("ALERT_REPEAT_HOURS", "12"))  # не чаще раза в N часов на монету
# Расчёт позиции по правилам пользователя (только расчёт, бот ничего не торгует)
TRADE_LEVERAGE = float(os.getenv("TRADE_LEVERAGE", "5"))
TRADE_TP_PCT = float(os.getenv("TRADE_TP_PCT", "20"))      # тейк-профит, % движения цены от входа
TRADE_SL_PCT = float(os.getenv("TRADE_SL_PCT", "10"))      # стоп-лосс, % движения цены от входа
TRADE_MMR_PCT = float(os.getenv("TRADE_MMR_PCT", "0.5"))   # поддерживающая маржа, % (примерно)
TRADE_BALANCE = float(os.getenv("TRADE_BALANCE", "0"))     # баланс, $ (0 — считать на $100 маржи)
TRADE_MARGIN_PCT = float(os.getenv("TRADE_MARGIN_PCT", "0"))  # % баланса на сделку
STABLES = {"USDT", "USDC", "DAI", "FDUSD", "TUSD", "USDE", "PYUSD", "USDS", "USD1", "RLUSD"}


def storage():
    """Хранилище Render Key Value (Redis) — чтобы помнить, о каких монетах уже писали."""
    url = os.getenv("REDIS_URL")
    if not url:
        return None
    try:
        import redis
        r = redis.from_url(url, socket_timeout=5)
        r.ping()
        return r
    except Exception as e:
        print(f"[storage] {e}", file=sys.stderr)
        return None


def base_symbol(sym):
    if not sym.endswith("USDT"):
        return None
    base = sym[:-4]
    for prefix in ("1000000", "10000", "1000"):
        if base.startswith(prefix) and len(base) > len(prefix):
            base = base[len(prefix):]
            break
    if base in STABLES or re.search(r"\d[LS]$", base):  # стейблы и токены с плечом вроде BTC3L
        return None
    return base


def bybit_klines(category, symbol, interval, limit):
    rows = get_json(f"{BYBIT}/v5/market/kline?category={category}&symbol={symbol}"
                    f"&interval={interval}&limit={limit}")["result"]["list"]
    return [float(r[4]) for r in reversed(rows)]  # цены закрытия, от старых к новым


def coingecko_by_symbols(symbols):
    """Капитализация и объём по тикерам (один запрос). При одинаковых тикерах берём монету с большим объёмом."""
    if not symbols:
        return {}
    url = ("https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd&per_page=250"
           "&symbols=" + ",".join(s.lower() for s in symbols))
    out = {}
    try:
        for c in get_json(url):
            k = c["symbol"].upper()
            if k not in out or (c.get("total_volume") or 0) > (out[k].get("total_volume") or 0):
                out[k] = c
    except Exception as e:
        print(f"[alerts] coingecko: {e}", file=sys.stderr)
    return out


def find_alerts(bybit, scan=False, prefilter=None):
    """Монеты Bybit с сильным перегревом, у которых импульс начал ломаться."""
    rows = {}
    for cat, tickers in (("linear", bybit.linear), ("spot", bybit.spot)):
        for sym, t in tickers.items():
            base = base_symbol(sym)
            if not base:
                continue
            try:
                d24 = float(t.get("price24hPcnt") or 0) * 100
            except ValueError:
                continue
            if d24 >= (prefilter or ALERT_PREFILTER) and (base not in rows or cat == "linear"):
                rows[base] = {"cat": cat, "sym": sym, "t": t, "d24": d24}
    if not rows:
        return []

    cg = coingecko_by_symbols(list(rows))
    alerts = []
    for base, r in rows.items():
        t = r["t"]
        try:
            price = float(t["lastPrice"])
            high = float(t.get("highPrice24h") or 0)
            daily = bybit_klines(r["cat"], r["sym"], "D", 31)
            five = bybit_klines(r["cat"], r["sym"], "5", 13)
        except Exception as e:
            print(f"[alerts] {r['sym']}: {e}", file=sys.stderr)
            continue
        off_high = (price / high - 1) * 100 if high else 0
        ch1h = (price / five[0] - 1) * 100 if len(five) >= 13 and five[0] else 0
        d7 = (price / daily[-8] - 1) * 100 if len(daily) >= 8 and daily[-8] else None
        r_ = rsi(daily)
        sma7 = sum(daily[-7:]) / 7 if len(daily) >= 7 else None
        gap7 = (price / sma7 - 1) * 100 if sma7 else None
        c = cg.get(base, {})
        cap, vol = c.get("market_cap") or 0, c.get("total_volume") or 0
        checks = [
            ("рост", r["d24"] >= HOT_GAIN_24H or (d7 or 0) >= HOT_GAIN_7D),
            ("RSI", r_ is not None and r_ >= HOT_RSI),
            ("отрыв от средней", gap7 is not None and gap7 >= HOT_GAP7),
            ("объём", cap > 0 and vol / cap * 100 >= HOT_VOL_CAP),
            ("малая кап.", 0 < cap <= HOT_SMALL_CAP),
        ]
        score = sum(ok for _, ok in checks)
        turning = off_high <= -ALERT_OFF_HIGH or ch1h <= -ALERT_DROP_1H
        a = {"base": base, "price": price, "d24": r["d24"], "d7": d7, "rsi": r_, "gap7": gap7,
             "off_high": off_high, "ch1h": ch1h, "cap": cap, "vol": vol, "score": score, "checks": checks,
             "reason": None, "long_text": None}
        if score >= ALERT_MIN_SCORE and turning:
            a["reason"] = "heat"
        if r["cat"] == "linear" and os.getenv("ALERT_ON_LONGS", "1") != "0":
            try:
                text, sig = long_analysis(base)
            except Exception as e:
                print(f"[alerts] лонгисты {base}: {e}", file=sys.stderr)
                text, sig = "", False
            a["long_text"] = text
            if sig and not a["reason"]:
                a["reason"] = "longs"
        if a["reason"] or scan:
            a["long_signal"] = bool(a["long_text"] and a["long_text"].startswith("⚠️"))
            a["n_peaks"] = (a["long_text"] or "").count("   • ")
            alerts.append(a)
    if scan:
        alerts.sort(key=lambda a: (a["long_signal"], a["score"] + (a["off_high"] <= -ALERT_OFF_HIGH),
                                   a["n_peaks"], a["d24"]), reverse=True)
        return alerts
    alerts.sort(key=lambda a: (a["score"], a["d24"]), reverse=True)
    return alerts


def format_alert(a, bybit):
    """Тревога/подборка по одной монете: каждый раздел отдельным абзацем со своим значком."""
    header = (
        f"🔎 {a['base']} — +{a['d24']:.0f}% за сутки · перегрев {a['score']} из 5 ({heat_label(a['score'])})"
        + (" · ⚠️ перегрета лонгами" if a.get("long_signal") else "")
        if a.get("reason") == "scan" else
        f"🚨 {a['base']} — {heat_label(a['score'])} ({a['score']} из 5), импульс начал ломаться"
        if a.get("reason") == "heat" else
        f"🚨 {a['base']} — перегрета лонгами после пампа +{a['d24']:.0f}%, возможен разворот (перегрев {a['score']} из 5)"
    )
    sec = [f"{SEP}\n{header}\n{SEP}"]

    price = [f"Цена {fmt_usd(a['price'])}", f"За сутки {fmt_pct(a['d24'])}"]
    if a["d7"] is not None:
        price.append(f"За 7 дней {fmt_pct(a['d7'])}")
    sec.append("📈 Цена и рост\n" + "\n".join(price))

    ind = [rsi_note(a["rsi"])]
    if a["gap7"] is not None:
        ind.append(f"Цена выше средней за 7 дней на {a['gap7']:.0f}%")
    if a["cap"]:
        ind.append(f"Капитализация {fmt_usd(a['cap'])} · объём {a['vol'] / a['cap'] * 100:.0f}% от капитализации")
    sec.append("📊 Индикаторы\n" + "\n".join(ind))

    marks = "\n".join(("✅ " if ok else "▫️ ") + n for n, ok in a["checks"])
    sec.append(f"🌡 Перегрев: {a['score']} из 5 — {heat_label(a['score'])}\n{marks}")

    turn = []
    if a["off_high"] <= -ALERT_OFF_HIGH:
        turn.append(f"Откат {abs(a['off_high']):.0f}% от максимума суток")
    if a["ch1h"] <= -ALERT_DROP_1H:
        turn.append(f"{fmt_pct(a['ch1h'])} за последний час")
    sec.append("📉 Разворот\n" + ("\n".join(turn) if turn else
                                  f"Пока нет: цена в {abs(a['off_high']):.0f}% от максимума суток, за час {fmt_pct(a['ch1h'])}"))

    bl = bybit.describe(a["base"])
    if bl:
        sec.append("🏦 Bybit\n" + "\n".join(x.strip() for x in bl.replace("Bybit: ", "").split(" · ")))

    ln = a.get("long_text")
    if ln is None:
        ln = long_note(a["base"])
    if ln:
        main, _, peaks = ln.partition("\n📍")
        sec.append("👥 Лонгисты\n" + main)
        if peaks:
            sec.append("📍" + peaks)

    if bybit.perp_symbol(a["base"]):
        sec.append(trade_plan(a["price"]))
    sec.append("🧾 Итог простыми словами\n" + verdict(a, bybit))
    return "\n\n".join(sec)


def verdict(a, bybit):
    """Короткий вывод по монете вместо расшифровки всех терминов."""
    out = []
    lvl = {5: "сильно", 4: "сильно", 3: "заметно", 2: "слабо"}.get(a["score"])
    out.append(f"Монета {lvl} перегрета ({a['score']} из 5 признаков)." if lvl
               else f"Перегрева почти нет ({a['score']} из 5 признаков).")
    turning = a["off_high"] <= -ALERT_OFF_HIGH or a["ch1h"] <= -ALERT_DROP_1H
    out.append("Цена уже начала откатывать от вершины." if turning
               else "Отката пока нет — рост может продолжиться.")
    if a.get("long_signal") or (a.get("long_text") or "").startswith("⚠️"):
        out.append("Лонгистов сейчас столько же, сколько бывало у неё перед прошлыми падениями.")
    perp = bybit.perp_symbol(a["base"])
    try:
        fr = float(bybit.linear[perp].get("fundingRate") or 0) * 100 if perp else 0
    except (TypeError, ValueError, KeyError):
        fr = 0
    if fr >= 0.05:
        out.append("Почти все стоят в лонг с плечом — при развороте их начнёт выбивать, и падение может ускориться.")
    elif fr <= -0.05:
        out.append("Почти все стоят в шорт — возможен резкий скачок вверх (шорт-сквиз).")
    hot = a["score"] >= ALERT_MIN_SCORE or a.get("long_signal")
    if hot and turning:
        out.append("➡️ Риск отката вниз повышенный.")
    elif hot:
        out.append("➡️ Монета горячая, но разворот ещё не начался — шорт сейчас рискован.")
    else:
        out.append("➡️ Явного сигнала на разворот нет.")
    out.append("Это не прогноз, решение за вами.")
    return "\n".join(out)


def trade_plan(entry):
    """Расчёт шорта по правилам пользователя: стоп, тейк, ликвидация, деньги. Только арифметика."""
    lev, tp, sl = TRADE_LEVERAGE, TRADE_TP_PCT, TRADE_SL_PCT
    stop = entry * (1 + sl / 100)
    take = entry * (1 - tp / 100)
    liq_move = (1 / lev - TRADE_MMR_PCT / 100) * 100   # изолированная маржа, без учёта комиссий
    liq = entry * (1 + liq_move / 100)
    if TRADE_BALANCE > 0 and TRADE_MARGIN_PCT > 0:
        margin = TRADE_BALANCE * TRADE_MARGIN_PCT / 100
        money = [f"Баланс ${TRADE_BALANCE:,.0f}, на сделку {TRADE_MARGIN_PCT:g}%: маржа ${margin:,.2f}, позиция ${margin * lev:,.2f}"]
    else:
        margin = 100.0
        money = [f"На каждые $100 маржи: позиция ${margin * lev:,.0f}"]
    loss, gain = margin * lev * sl / 100, margin * lev * tp / 100
    money.append(f"Риск до стопа ≈ −${loss:,.2f} · цель ≈ +${gain:,.2f}")
    lines = [
        f"📐 Расчёт по вашим правилам (шорт, плечо x{lev:g})",
        f"▪️ Вход ≈ {fmt_usd(entry)}",
        f"🛑 Стоп {fmt_usd(stop)} (+{sl:g}% цены = −{sl * lev:g}% маржи)",
        f"🎯 Тейк {fmt_usd(take)} (−{tp:g}% цены = +{tp * lev:g}% маржи)",
        f"💥 Ликвидация ≈ {fmt_usd(liq)} (+{liq_move:.1f}% цены)"
        + (" ⚠️ стоп дальше ликвидации!" if sl >= liq_move else " — стоп сработает раньше"),
        *money,
        "Комиссии и проскальзывание не учтены; на резком движении стоп может исполниться хуже.",
    ]
    return "\n".join(lines)


def run_scan(n=3, prefilter=15.0):
    """Подборка «прямо сейчас»: монеты Bybit после роста, ближе всего к перегреву, с прошлыми пиками."""
    bybit = Bybit()
    if not bybit.ok:
        return 0
    found = [a for a in find_alerts(bybit, scan=True, prefilter=prefilter)
             if a["score"] >= SUMMARY_MIN_SCORE or a["long_signal"]][:n]
    if not found:
        print("[scan] перегретых монет нет — подборку не отправляю")
        return 0
    send(f"🔎 Подборка прямо сейчас: перегретые монеты Bybit ({len(found)}). "
         "Это не тревога, а срез рынка на этот момент — пороги тревог они могут и не проходить.")
    for a in found:
        a["reason"] = "scan"
        send(format_alert(a, bybit))
    return len(found)


def run_alerts(dry=False):
    store = storage()
    if store is None and not dry:
        print("[alerts] нет хранилища (REDIS_URL) — тревоги выключены, чтобы не было повторов.")
        return 0
    bybit = Bybit()
    if not bybit.ok:
        print("[alerts] Bybit недоступен.")
        return 0
    sent = 0
    for a in find_alerts(bybit):
        text = format_alert(a, bybit)
        if dry:
            print(text + "\n")
            continue
        key = f"alert:{a['base']}"
        if not store.set(key, "1", nx=True, ex=ALERT_REPEAT_HOURS * 3600):
            continue  # уже писали об этой монете недавно
        send(text)
        sent += 1
    print(f"[alerts] отправлено тревог: {sent}")
    return sent


# ---------- пояснения терминов (внизу сводок и тревог) ----------

GLOSSARY = """📖 Что означают термины

RSI (0–100) — насколько резко цена шла вверх или вниз за последние 14 дней.
• выше 80 — сильная перекупленность: монету очень быстро скупали;
• 70–80 — перекупленность;
• 30–70 — обычное состояние;
• ниже 30 — перепроданность: монету очень быстро продавали.

Перегрев (0–5) — сколько из пяти признаков «перегретой» монеты совпало:
✅ рост — за сутки +{g24}% и больше или за неделю +{g7}% и больше;
✅ RSI — {rsi} и выше;
✅ отрыв от средней — цена выше своей средней цены за 7 дней на {gap}% и больше;
✅ объём — за сутки наторговали на сумму больше всей капитализации монеты (ажиотаж);
✅ малая кап. — капитализация до $300 млн: такую монету легко разогнать и легко уронить.
0–1 — перегрева почти нет · 2 — слабый · 3 — заметный · 4–5 — сильный.
Чем больше ✅, тем выше риск резкого отката, но когда он начнётся — не знает никто.

Капитализация (кап.) — цена монеты × количество монет в обращении, «сколько стоит весь проект».
Объём — на сколько долларов монету купили и продали за сутки.
Импульс — продолжается ли рост: «у максимума суток» — покупатели ещё давят; «откатила от максимума» — рост, возможно, выдыхается. «В трендах CoinGecko» — монету сейчас массово ищут.

Фандинг — плата между теми, кто ставит на рост (лонг) и на падение (шорт) во фьючерсах:
• выше +0.05% — почти все в лонг, перекос в рост (часто бывает перед резким сбросом);
• около +0.01% — обычный;
• ниже 0 — больше шортов; ниже −0.05% — возможен «шорт-сквиз», резкий скачок вверх.
Лонгисты — какая доля аккаунтов на Bybit сейчас ставит на рост этой монеты (считаются люди, а не деньги). Для каждой монеты бот смотрит её собственную историю за ~83 дня: делит её на три части — мало, обычно и много лонгистов — и считает, как часто после этого цена через сутки была ниже. «Обычно 48–61%» — средняя треть для этой монеты. «⚠️ Перегрета лонгами, возможен разворот» появляется, только если при такой доле лонгистов эта монета разворачивалась вниз заметно чаще своего среднего (минимум на 10 п.п. и не случайно); иначе доля показывается для информации.
📍 Пики — моменты, когда монета выросла на 15%+ за двое суток, была на вершине и потом упала на 15%+. Бот показывает, сколько лонгистов было на таких вершинах у этой монеты. Если на пиках лонгистов обычно заметно больше, чем в остальное время, и сейчас их столько же — это тоже повод для «⚠️ возможен разворот». Пики видны только задним числом, поэтому это подсказка, а не гарантия.
Открытый интерес — сколько денег сейчас стоит во фьючерсах на монету. Быстрый рост (+30% за сутки и больше) — рост держится на ставках с плечом.

Индекс страха и жадности (0–100) — «температура» всего рынка: 0–25 крайний страх (паника), 75–100 крайняя жадность (эйфория).
Доля BTC — какая часть всех денег в крипте приходится на биткоин.
Золото и серебро — цена фьючерсов за тройскую унцию (биржа COMEX); «день» — изменение к прошлому закрытию.
SOXL — не крипта: биржевой фонд на акции производителей чипов с плечом x3 (американская биржа, открыта с 15:30 до 22:00 по Берлину).

Это сводка фактов, а не инвестиционный совет."""

ALERT_GLOSSARY = """📖 Расшифровка
Перегрев N из 5 — сколько признаков совпало (рост, RSI, отрыв от средней, объём, малая кап.); 4–5 — сильный.
RSI (0–100): выше 80 — сильная перекупленность. Импульс начал ломаться — цена уже откатила от максимума суток или падает последний час.
Фандинг выше +0.05% — почти все в лонг. Ликвидация — цена, при которой биржа закроет позицию и заберёт всю маржу; стоп должен стоять раньше неё.
Маржа — ваши деньги в сделке; позиция = маржа × плечо.
Лонгисты — доля аккаунтов Bybit, ставящих на рост; «⚠️ возможен разворот» — при такой доле после пампов цена чаще шла вниз (по истории ~2,5 мес.)."""


def glossary():
    return GLOSSARY.format(g24=f"{HOT_GAIN_24H:g}", g7=f"{HOT_GAIN_7D:g}", rsi=f"{HOT_RSI:g}", gap=f"{HOT_GAP7:g}")


# ---------- пересказ новостей через Claude (необязательно) ----------

SYSTEM_PROMPT = """Ты готовишь короткую информационную сводку по крипторынку для Telegram на русском языке.
Правила:
- Никаких торговых рекомендаций, сигналов «покупать/продавать», целевых цен и прогнозов от своего имени.
- Мнения аналитиков и компаний пересказывай только с указанием, кто это сказал (по данным из новостей). Ничего не выдумывай.
- Пиши простым языком, без жаргона. Обычный текст без Markdown, можно эмодзи для пунктов.
- Структура: «Главное за сутки» (3–6 пунктов), «Что говорят аналитики» (если в новостях есть мнения), «На что обратить внимание» (события и риски ближайших дней).
- Если в новостях или анонсах бирж есть листинги, делистинги или крупные события по монетам из списка «Монеты в блоке перегрева» — обязательно отметь это отдельным пунктом «Листинги и события по горячим монетам». Если таких новостей нет, так и напиши одной строкой.
- Объём не больше 1800 символов."""


def summarize_with_claude(news, market_text, hot_symbols=(), announcements=()):
    key = os.getenv("ANTHROPIC_API_KEY")
    if not key or not news:
        return None
    lines = [f"- [{n['source']}] {n['title']} — {n['desc']}" for n in news[:60]]
    user = (
        "Данные рынка на сейчас:\n" + market_text +
        "\n\nМонеты в блоке перегрева: " + (", ".join(hot_symbols) or "нет") +
        "\n\nАнонсы Bybit о листингах/делистингах за 3 дня:\n" +
        ("\n".join(f"- [{a['kind']}] {a['title']}" for a in announcements) or "нет") +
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

def asia_session_change():
    """Изменение BTC и ETH за азиатскую сессию: от открытия Токио (00:00 UTC) до сейчас, по данным Bybit."""
    start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    out = []
    for sym, label in (("BTCUSDT", "BTC"), ("ETHUSDT", "ETH")):
        try:
            rows = get_json(f"{BYBIT}/v5/market/kline?category=linear&symbol={sym}&interval=60"
                            f"&start={int(start.timestamp() * 1000)}&limit=24")["result"]["list"]
            rows = sorted(rows, key=lambda r: int(r[0]))
            open_, last = float(rows[0][1]), float(rows[-1][4])
            out.append(f"{label} {fmt_pct((last / open_ - 1) * 100)}")
        except Exception as e:
            print(f"[asia] {sym}: {e}", file=sys.stderr)
    return out


SEP = "━━━━━━━━━━━━━━━"
SUMMARY_MIN_SCORE = int(os.getenv("SUMMARY_MIN_SCORE", "3"))  # слабый перегрев и ниже в сводку не попадает
NUMS = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]


def build_message(asia=False):
    now = datetime.now(TZ)
    if asia:
        parts = [f"🌏 Сводка после азиатской сессии · {now:%d.%m.%Y %H:%M}"]
        ch = asia_session_change()
        if ch:
            parts.append("За азиатскую сессию (с открытия Токио): " + ", ".join(ch))
    else:
        parts = [f"📊 Крипто-сводка · {now:%d.%m.%Y %H:%M}"]
    market_lines = []
    hot_symbols = []
    try:
        bybit = Bybit()
    except Exception as e:
        print(f"[bybit] {e}", file=sys.stderr)
        bybit = None
    try:
        listings = bybit_listings()
    except Exception as e:
        print(f"[bybit] анонсы: {e}", file=sys.stderr)
        listings = []

    def bybit_line(sym):
        try:
            return bybit.describe(sym) if bybit else ""
        except Exception as e:
            print(f"[bybit] {sym}: {e}", file=sys.stderr)
            return ""

    # Крипта
    try:
        coins = crypto_market()
        by_id = {c["id"]: c for c in coins}
        lines = []
        for cid, label in (("bitcoin", "BTC"), ("ethereum", "ETH")):
            c = by_id.get(cid)
            if c:
                ind = indicators(c)
                trend = ""
                if ind["gap30"] is not None:
                    trend = (" | выше средней за 30д" if ind["gap30"] >= 0 else " | ниже средней за 30д") \
                            + f" ({fmt_pct(ind['gap30'])})"
                block = [
                    f"🪙 {label} — {c.get('name', label)}",
                    f"📈 Цена {fmt_usd(c['current_price'])} · 24ч {fmt_pct(c.get('price_change_percentage_24h_in_currency'))}"
                    f" · 7д {fmt_pct(c.get('price_change_percentage_7d_in_currency'))}",
                    f"📊 {rsi_note(ind['rsi'])}{trend.replace(' | ', ' · ')} · кап. {fmt_usd(c.get('market_cap'))}",
                ]
                if (bl := bybit_line(label)):
                    block.append(f"🏦 {bl}")
                lines.append("\n".join(block))
        parts.append(SEP + "\n" + f"\n\n{SEP}\n".join(lines))
        market_lines += [l.replace("\n", " ") for l in lines]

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

        title = (f"🌡 Перегретые монеты — малая капитализация, рост за 24ч от +{PUMP_MIN_GAIN:.0f}%,"
                 f" перегрев от {SUMMARY_MIN_SCORE} из 5 или перегреты лонгами:")
        rows = []
        if pumps:
            rows, long_texts = [], {}
            for c in pumps:
                ind = indicators(c)
                score, checks = heat_score(c, ind)
                sym_ = c["symbol"].upper()
                try:
                    long_texts[sym_] = long_note(sym_)
                except Exception as e:
                    print(f"[long] {sym_}: {e}", file=sys.stderr)
                    long_texts[sym_] = ""
                # в сводку попадают только перегретые: от 3 из 5 или «перегрета лонгами»
                if score >= SUMMARY_MIN_SCORE or long_texts[sym_].startswith("⚠️"):
                    rows.append((score, c, ind, checks))
            rows.sort(key=lambda r: (r[0], r[1]["price_change_percentage_24h_in_currency"]), reverse=True)

            trending = trending_ids()
            g = [title]
            for score, c, ind, checks in rows:
                cap = c.get("market_cap") or 0
                vol = c.get("total_volume") or 0
                ratio = vol / cap * 100 if cap else None
                details = [
                    f"24ч {fmt_pct(c['price_change_percentage_24h_in_currency'])},"
                    f" 7д {fmt_pct(c.get('price_change_percentage_7d_in_currency'))}",
                    rsi_note(ind["rsi"]),
                ]
                if ind["gap7"] is not None:
                    details.append(f"цена {'выше' if ind['gap7'] >= 0 else 'ниже'} средней за 7д на {abs(ind['gap7']):.0f}%")
                if ratio is not None:
                    details.append(f"объём {ratio:.0f}% от кап.")
                details.append(f"кап. {fmt_usd(cap)}, цена {fmt_usd(c['current_price'])}")
                marks = " ".join(("✅ " if ok else "▫️ ") + name for name, ok in checks)
                sym = c["symbol"].upper()
                hot_symbols.append(sym)
                extra = []
                bl = bybit_line(sym)
                if bl:
                    extra.append(f"   {bl}")
                for a in mentioned_in(sym, listings):
                    extra.append(f"   📢 Bybit ({a['kind']}): {a['title']}")
                num = NUMS[len(g) - 1] if len(g) - 1 < len(NUMS) else f"{len(g)}."
                block = [
                    f"{num} {sym} ({c['name']}) — {score} из 5, {heat_label(score)}",
                    f"📈 Цена {fmt_usd(c['current_price'])} · " + details[0].replace(",", " ·"),
                    "📊 " + " · ".join(details[1:-1] + [f"кап. {fmt_usd(cap)}"]),
                    f"🌡 {marks}",
                ]
                if (mn := momentum_note(c, trending)):
                    block.append("⚡ " + mn.strip())
                if (ln := long_texts.get(sym)):
                    block.append(ln)
                block += [("🏦 " + e.strip()) if "Bybit:" in e and "📢" not in e else e.strip() for e in extra]
                g.append("\n".join(block))
        if rows:
            body = f"\n\n{SEP}\n".join(g[1:])
            parts.append(f"{g[0]}\n\n{SEP}\n{body}\n{SEP}\n\n"
                         "Перегрев значит, что риск отката выше обычного, но не говорит, когда и будет ли он. "
                         "Перегретая монета может ещё вырасти, прежде чем развернуться.")
            market_lines += [b.split("\n")[0] for b in g[1:]]
        else:
            parts.append("🌡 Перегретых монет с малой капитализацией сейчас нет.")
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
        v = int(cur["value"])
        if v >= 75:
            line += "\n   Крайняя жадность: весь рынок перегрет, резкие откаты в такие периоды случаются чаще."
        elif v <= 25:
            line += "\n   Крайний страх: рынок в панике."
        parts.append(line)
        market_lines.append(line)
    except Exception as e:
        print(f"[fng] {e}", file=sys.stderr)

    # Золото и серебро (фьючерсы COMEX, данные Yahoo Finance)
    metals = []
    for sym, label in (("GC=F", "🥇 Золото"), ("SI=F", "🥈 Серебро")):
        try:
            q = soxl_quote(sym)
            metals.append(f"{label}\n📈 Цена {fmt_usd(q['price'])} за унцию · день {fmt_pct(q['d1'])} · 7д {fmt_pct(q['d7'])}")
        except Exception as e:
            print(f"[metals] {sym}: {e}", file=sys.stderr)
            metals.append(f"{label}\nКотировка сейчас недоступна.")
    try:
        q = soxl_quote("SOXL")
        state = {"REGULAR": "биржа открыта", "PRE": "премаркет", "POST": "постмаркет"}.get(
            q["state"], "биржа закрыта, цена последнего закрытия")
        metals.append(f"📈 SOXL — фонд на акции производителей чипов с плечом x3 (не крипта)\n"
                      f"📈 Цена {fmt_usd(q['price'])} · день {fmt_pct(q['d1'])} · 7д {fmt_pct(q['d7'])} · {state}")
    except Exception as e:
        print(f"[soxl] {e}", file=sys.stderr)
        metals.append("📈 SOXL\nКотировка сейчас недоступна.")
    metals_part = SEP + "\n" + f"\n\n{SEP}\n".join(metals)
    # золото и серебро — сразу после BTC и ETH, вместе с основными активами
    main_idx = next((i for i, p_ in enumerate(parts) if p_.startswith(SEP + "\n🪙")), None)
    parts.insert(main_idx + 1 if main_idx is not None else len(parts), metals_part)
    market_lines += [m.replace("\n", " ") for m in metals]

    # Анонсы Bybit
    if listings:
        b = ["📢 Bybit, анонсы за 3 дня:"]
        for a in listings[:6]:
            b.append(f"• [{a['kind']}] {a['title']}")
        parts.append("\n".join(b))

    # Новости
    news = news_last_24h()
    summary = summarize_with_claude(news, "\n".join(market_lines), hot_symbols, listings)
    if summary:
        parts.append("📰 " + summary)
    elif news:
        h = ["📰 Заголовки за 24 часа:"]
        for n in news[:8]:
            h.append(f"• [{n['source']}] {n['title']}\n  {n['link']}")
        parts.append("\n".join(h))
    else:
        parts.append("📰 Новости сейчас не загрузились.")

    if os.getenv("GLOSSARY", "1") != "0":
        parts.append(glossary())
    else:
        parts.append("ℹ️ Это сводка фактов, а не инвестиционный совет. Решения принимаете вы.")
    return "\n\n".join(parts)


# ---------- Telegram ----------

def tg(method, payload):
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        sys.exit("Не задан TELEGRAM_BOT_TOKEN: добавьте токен бота в Render → Environment.")
    return post_json(f"https://api.telegram.org/bot{token}/{method}", payload, timeout=30)


def chat_ids():
    """Получатели из TELEGRAM_CHAT_ID (можно несколько через запятую)."""
    return [c.strip() for c in os.getenv("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]


def log_new_chats():
    """Пишет в лог тех, кто написал боту, но ещё не добавлен в TELEGRAM_CHAT_ID (например, друзей)."""
    try:
        known = set(chat_ids())
        seen = {}
        for u in tg("getUpdates", {"limit": 100}).get("result", []):
            msg = u.get("message") or u.get("edited_message")
            if msg and str(msg["chat"]["id"]) not in known:
                ch = msg["chat"]
                name = " ".join(x for x in (ch.get("first_name"), ch.get("last_name")) if x)
                seen[ch["id"]] = name + (f" @{ch['username']}" if ch.get("username") else "")
        for cid, name in seen.items():
            print(f"[telegram] новый собеседник: chat id {cid} — {name}. Чтобы он получал сообщения, "
                  f"добавьте id в TELEGRAM_CHAT_ID через запятую.")
    except Exception as e:
        print(f"[telegram] getUpdates: {e}", file=sys.stderr)


# ---------- подписчики: заявки, одобрение владельцем, догоняющие сводки ----------
# Список получателей хранится в закреплённом сообщении в чате владельца (не пропадает),
# владелец — первый id в TELEGRAM_CHAT_ID. Команды владельца: /add ID, /remove ID, /list.

LIST_HEADER = "📋 Получатели бота"


def owner_id():
    ids = chat_ids()
    return ids[0] if ids else None


def read_subscribers():
    """{id: имя} из закреплённого сообщения в чате владельца."""
    own = owner_id()
    if not own:
        return {}
    try:
        pinned = tg("getChat", {"chat_id": own}).get("result", {}).get("pinned_message") or {}
        text = pinned.get("text", "")
        if not text.startswith(LIST_HEADER):
            return {}
        return {m.group(1): m.group(2).strip() for m in re.finditer(r"^• (-?\d+) — (.*)$", text, re.M)}
    except Exception as e:
        print(f"[subs] чтение списка: {e}", file=sys.stderr)
        return {}


def write_subscribers(subs):
    own = owner_id()
    body = "\n".join(f"• {cid} — {name}" for cid, name in subs.items()) or "• пока никого"
    text = (f"{LIST_HEADER} (это сообщение — список, не открепляйте):\n{body}\n\n"
            "Команды: /add ID — добавить, /remove ID — убрать, /list — показать список")
    r = tg("sendMessage", {"chat_id": own, "text": text, "disable_notification": True})
    tg("pinChatMessage", {"chat_id": own, "message_id": r["result"]["message_id"], "disable_notification": True})


def save_last_summary(kind, text):
    store = storage()
    if store is not None:
        try:
            store.set(f"last:{kind}", text, ex=24 * 3600)
        except Exception as e:
            print(f"[subs] сохранение сводки: {e}", file=sys.stderr)


def send_catch_up(cid):
    """Новому получателю — последние сводки каждого времени за сутки (9:00, 15:00, 18:00)."""
    store = storage()
    if store is None:
        return 0
    n = 0
    for kind in ("asia", "h15", "h18") + tuple(f"h{h}" for h in range(24) if h not in (15, 18)):
        try:
            text = store.get(f"last:{kind}")
        except Exception:
            text = None
        if text:
            send("⏪ Последняя сводка:\n\n" + text.decode(), [cid])
            n += 1
    return n


def chat_name(chat):
    name = " ".join(x for x in (chat.get("first_name"), chat.get("last_name")) if x) or "без имени"
    return name + (f" @{chat['username']}" if chat.get("username") else "")


def process_updates():
    """Разбирает сообщения боту: заявки новых людей и команды владельца. Telegram сам помнит, что уже прочитано."""
    own = owner_id()
    if not own:
        return
    try:
        updates = tg("getUpdates", {"limit": 100, "timeout": 0}).get("result", [])
    except Exception as e:
        print(f"[subs] getUpdates: {e}", file=sys.stderr)
        return
    if not updates:
        seed_channels()
        return
    subs = read_subscribers()
    changed, welcome, channels = False, [], []
    for u in updates:
        mcm = u.get("my_chat_member")
        if mcm and mcm["chat"].get("type") in ("channel", "group", "supergroup"):
            # бота сделали админом канала/группы — публикуем туда; убрали — перестаём
            ch, status = mcm["chat"], mcm.get("new_chat_member", {}).get("status")
            cid, title = str(ch["id"]), "канал «" + ch.get("title", "") + "»"
            if status in ("administrator", "member") and cid not in subs:
                subs[cid] = title
                changed = True
                channels.append(cid)
            elif status in ("left", "kicked") and cid in subs:
                subs.pop(cid)
                changed = True
                send(f"Бота убрали из: {title}. Туда больше ничего не публикуется.", [own])
            continue
        msg = u.get("message") or u.get("edited_message")
        if not msg or "text" not in msg:
            continue
        chat, text = msg["chat"], msg["text"].strip()
        cid = str(chat["id"])
        if cid == own:
            m = re.match(r"^/(add|remove|list)(?:@\w+)?\s*(-?\d+)?", text)
            if not m:
                continue
            cmd, target = m.group(1), m.group(2)
            if cmd == "add" and target:
                if target not in subs:
                    subs[target] = pending_name(target)
                    changed = True
                    welcome.append(target)
            elif cmd == "remove" and target and target in subs:
                subs.pop(target)
                changed = True
                send("Вы больше не получаете сообщения этого бота.", [target])
            elif cmd == "list":
                changed = True  # просто переотправим список
        elif text.startswith("/stop"):
            if subs.pop(cid, None) is not None:
                changed = True
            send("Вы отписались. Чтобы вернуться, напишите /start.", [cid])
        elif cid not in subs and cid not in chat_ids():
            name = chat_name(chat)
            if os.getenv("AUTO_APPROVE", "1") != "0":  # добавляем сразу, владелец может убрать
                subs[cid] = name
                changed = True
                welcome.append(cid)
                continue
            remember_pending(cid, name)
            send(f"🙋 {name} хочет получать сводки и тревоги бота.\nДобавить: /add {cid}", [own])
            send("Заявка отправлена владельцу бота. Как только он её одобрит, начнут приходить сводки "
                 "(бот проверяет заявки раз в 15 минут).", [cid])
    # отмечаем все сообщения как прочитанные, чтобы не разбирать их повторно
    tg("getUpdates", {"offset": updates[-1]["update_id"] + 1, "limit": 1, "timeout": 0})
    if changed:
        write_subscribers(subs)
    for cid in channels:
        send(f"📢 Бот добавлен в {subs[cid]} — сводки и тревоги теперь публикуются и там.", [own])
    seed_channels(subs)
    for cid in welcome:
        send("✅ Вас добавили! Сводки приходят в 9:00 (по будням), 15:00 и 18:00 по Берлину, "
             "тревоги — в любое время. Отписаться: /stop", [cid])
        n = send_catch_up(cid)
        if n == 0:  # сохранённых сводок нет — собираем свежую прямо сейчас
            try:
                send("📊 Актуальная сводка на сейчас:\n\n" + build_message(), [cid])
                n = 1
            except Exception as e:
                print(f"[subs] свежая сводка: {e}", file=sys.stderr)
        send(f"➕ Новый получатель: {subs.get(cid, cid)}" + (f", отправил ему последних сводок: {n}." if n else ".")
             + f"\nУбрать: /remove {cid}", [own])


def seed_channels(subs=None):
    """Новый канал один раз получает последние сводки (или свежую, если сохранённых нет)."""
    store = storage()
    if store is None:
        return
    subs = subs if subs is not None else read_subscribers()
    for cid, title in subs.items():
        if not title.startswith("канал") or not store.set(f"seeded:{cid}", "1", nx=True):
            continue
        n = send_catch_up(cid)
        if n == 0:
            try:
                send("📊 Актуальная сводка:\n\n" + build_message(), [cid])
                n = 1
            except Exception as e:
                print(f"[subs] сводка для канала: {e}", file=sys.stderr)
        print(f"[subs] {title}: выложено сводок {n}")


def remember_pending(cid, name):
    store = storage()
    if store is not None:
        try:
            store.set(f"pending:{cid}", name, ex=7 * 24 * 3600)
        except Exception:
            pass


def pending_name(cid):
    store = storage()
    try:
        v = store.get(f"pending:{cid}") if store is not None else None
        return v.decode() if v else "добавлен вручную"
    except Exception:
        return "добавлен вручную"


def resolve_chat_ids():
    ids = chat_ids()
    if ids:
        return ids + [c for c in read_subscribers() if c not in ids]
    upd = tg("getUpdates", {"limit": 100}).get("result", [])
    for u in reversed(upd):
        msg = u.get("message") or u.get("edited_message")
        if msg:
            print(f"[telegram] chat id = {msg['chat']['id']} (добавьте его в TELEGRAM_CHAT_ID)")
            return [msg["chat"]["id"]]
    sys.exit("Не знаю, куда отправлять: напишите боту любое сообщение или задайте TELEGRAM_CHAT_ID.")


def send(text, targets=None):
    targets = targets or resolve_chat_ids()
    # Ограничение Telegram — 4096 символов на сообщение
    chunks, buf = [], ""
    for block in text.split("\n\n"):
        if len(buf) + len(block) + 2 > 4000:
            chunks.append(buf)
            buf = ""
        buf = f"{buf}\n\n{block}" if buf else block
    if buf:
        chunks.append(buf)
    for chat_id in targets:
        try:
            for c in chunks:
                tg("sendMessage", {"chat_id": chat_id, "text": c[:4096], "disable_web_page_preview": True})
        except Exception as e:  # один получатель (например, заблокировал бота) не мешает остальным
            print(f"[telegram] не удалось отправить в {chat_id}: {e}", file=sys.stderr)


def lsr_stats():
    """Последний анализ «доля лонгистов → разворот» из хранилища."""
    store = storage()
    try:
        v = store.get("lsr:stats:v2") if store is not None else None
        return json.loads(v) if v else None
    except Exception:
        return None


def channel_ids():
    """Каналы и группы из списка получателей."""
    return [cid for cid, name in read_subscribers().items() if name.startswith("канал")]


def refresh_lsr_stats():
    """Раз в сутки (в LSR_HOUR по местному времени) пересчитывает анализ за ~2,5 месяца
    и публикует итог в канал (если канала нет — владельцу)."""
    store = storage()
    if store is None or os.getenv("LSR_ANALYSIS", "1") == "0":
        return
    now = datetime.now(TZ)
    have = store.exists("lsr:stats:v2")
    due = now.hour == int(os.getenv("LSR_HOUR", "10"))
    try:
        if have and not due:
            return
        if not store.set(f"lsr:done:{now:%Y-%m-%d}", "1", nx=True, ex=36 * 3600):
            if have:
                return
        if not store.set("lsr:lock:v2", "1", nx=True, ex=2 * 3600):
            return
        import analysis
        samples, days = analysis.collect(get_json, pump_min=ALERT_PREFILTER)
        stats = analysis.summarize(samples, days, ALERT_PREFILTER)
        store.set("lsr:stats:v2", json.dumps(stats), ex=3 * 24 * 3600)
        store.delete("lsr:lock:v2")
        text = analysis.report(stats)
        if os.getenv("GLOSSARY", "1") != "0":
            text += ("\n\n📖 Как читать: «лонгисты» — доля аккаунтов Bybit, ставящих на рост. "
                     "Бот берёт все пампы от +30% за сутки за ~2,5 месяца и смотрит, при какой доле лонгистов "
                     "цена потом чаще шла вниз. «Пики» — вершины, после которых монета упала на 15%+.")
        send(text, channel_ids() or [owner_id()])
    except Exception as e:
        print(f"[analysis] ошибка: {e}", file=sys.stderr)


def current_long(base):
    """Доля аккаунтов в лонге на Bybit сейчас, %."""
    for prefix in ("", "1000", "10000", "1000000"):
        try:
            rows = get_json(f"{BYBIT}/v5/market/account-ratio?category=linear&symbol={prefix}{base}USDT"
                            f"&period=1h&limit=1")["result"]["list"]
            if rows:
                return float(rows[0]["buyRatio"]) * 100
        except Exception:
            continue
    return None


PEAK_RISE = float(os.getenv("PEAK_RISE", "15"))   # рост до пика за 48ч, %
PEAK_DROP = float(os.getenv("PEAK_DROP", "15"))   # падение после пика за 48ч, %


def find_peaks(times, closes, longs):
    """Пики: цена выросла на PEAK_RISE%+ за 48ч, это максимум в окне ±24ч, а потом за 48ч упала на PEAK_DROP%+.
    Возвращает доли лонгистов в моменты таких пиков."""
    c = [closes[t] for t in times]
    found = []
    for i in range(12, len(c) - 12):
        if c[i] != max(c[i - 6:i + 7]):
            continue
        rise = (c[i] / min(c[i - 12:i]) - 1) * 100
        drop = (min(c[i + 1:i + 13]) / c[i] - 1) * 100
        if rise >= PEAK_RISE and drop <= -PEAK_DROP and times[i] in longs:
            found.append({"t": times[i], "long": longs[times[i]], "rise": rise, "drop": drop})
    return found


def coin_long_profile(base):
    """История конкретной монеты за ~83 дня (4-часовые данные Bybit): при какой доле лонгистов
    цена через сутки чаще оказывалась ниже. Делим её историю на трети по доле лонгистов."""
    for prefix in ("", "1000", "10000", "1000000"):
        sym = f"{prefix}{base}USDT"
        try:
            ar = get_json(f"{BYBIT}/v5/market/account-ratio?category=linear&symbol={sym}&period=4h&limit=500")["result"]["list"]
            if not ar:
                continue
            kl = get_json(f"{BYBIT}/v5/market/kline?category=linear&symbol={sym}&interval=240&limit=520")["result"]["list"]
        except Exception:
            continue
        closes = {int(k[0]): float(k[4]) for k in kl}
        times = sorted(closes)
        pos = {t: i for i, t in enumerate(times)}
        pairs = []
        for a in ar:
            t, lp = int(a["timestamp"]), float(a["buyRatio"]) * 100
            i = pos.get(t)
            if i is not None and i + 6 < len(times) and closes[t]:
                pairs.append((lp, closes[times[i + 6]] / closes[t] - 1))
        if len(pairs) < 90:
            return None
        longs = sorted(p[0] for p in pairs)
        q1, q2 = longs[len(longs) // 3], longs[2 * len(longs) // 3]
        base_rev = sum(r < 0 for _, r in pairs) / len(pairs)
        thirds = {
            "low": [r for lp, r in pairs if lp < q1],
            "mid": [r for lp, r in pairs if q1 <= lp < q2],
            "high": [r for lp, r in pairs if lp >= q2],
        }
        out = {"q1": q1, "q2": q2, "base_rev": base_rev * 100, "days": len(pairs) * 4 / 24,
               "median_long": statistics.median(longs),
               "peaks": find_peaks(times, closes, {int(a["timestamp"]): float(a["buyRatio"]) * 100 for a in ar})}
        for k, rows in thirds.items():
            n = len(rows)
            rev = sum(r < 0 for r in rows) / n if n else 0
            n_eff = n / 6  # соседние 4-часовые точки перекрываются по 24-часовому окну
            z = (rev - base_rev) / math.sqrt(base_rev * (1 - base_rev) / n_eff) if n and 0 < base_rev < 1 else 0
            out[k] = {"n": n, "rev": rev * 100, "z": z,
                      "signal": n_eff >= 20 and (rev - base_rev) * 100 >= 10 and z >= 2}
        return out
    return None


def long_note(base):
    return long_analysis(base)[0]


def long_analysis(base):
    """(текст, сигнал): лонгисты сейчас, история монеты и её прошлые пики перед падением."""
    lp = current_long(base)
    if lp is None:
        return "", False
    try:
        prof = coin_long_profile(base)
    except Exception as e:
        print(f"[long] профиль {base}: {e}", file=sys.stderr)
        prof = None
    text, sig = _long_text(base, lp, prof)
    return text, sig


def _long_text(base, lp, prof):
    if prof:
        part = "low" if lp < prof["q1"] else "mid" if lp < prof["q2"] else "high"
        x = prof[part]
        rng = {"low": f"меньше {prof['q1']:.0f}%", "mid": f"{prof['q1']:.0f}–{prof['q2']:.0f}%",
               "high": f"больше {prof['q2']:.0f}%"}[part]
        head = (f"👥 Лонгистов {lp:.0f}% аккаунтов (у {base} обычно {prof['q1']:.0f}–{prof['q2']:.0f}%). "
                f"За ~{prof['days']:.0f} дн., когда лонгистов было {rng}, цена через сутки была ниже "
                f"в {x['rev']:.0f}% случаев против {prof['base_rev']:.0f}% в среднем по этой монете")
        pk = prof["peaks"]
        peak_line = ""
        peak_signal = False
        if pk:
            pl = sorted(p["long"] for p in pk)
            med = statistics.median(pl)
            lo, hi = pl[len(pl) // 4], pl[(3 * len(pl)) // 4]
            rows = []
            for p_ in sorted(pk, key=lambda p_: p_["t"], reverse=True)[:6]:
                d = datetime.fromtimestamp(p_["t"] / 1000, TZ)
                rows.append(f"   • {d:%d.%m %H:%M} — лонгистов {p_['long']:.0f}%, рост {p_['rise']:+.0f}% → потом {p_['drop']:.0f}%")
            peak_line = (f"\n📍 Прошлые пики {base} перед падением за ~{prof['days']:.0f} дн. ({len(pk)} раз"
                         + (", показаны последние 6" if len(pk) > 6 else "") + "):\n" + "\n".join(rows)
                         + (f"\n   На пиках лонгистов было {lo:.0f}–{hi:.0f}%, в середине {med:.0f}%" if len(pk) >= 3 else "")
                         + f"\n   Обычно у монеты лонгистов {prof['median_long']:.0f}%.")
            peak_signal = len(pk) >= 3 and med - prof["median_long"] >= 5 and lp >= lo
            if peak_signal:
                peak_line += " Сейчас лонгистов столько же, сколько бывало на этих пиках."
        if x["signal"] or peak_signal:
            why = []
            if x["signal"]:
                why.append("при такой доле лонгистов эта монета заметно чаще разворачивалась вниз")
            if peak_signal:
                why.append("лонгистов сейчас столько же, сколько было на её прошлых пиках перед падением")
            tail = "" if x["signal"] else " — сама по себе такая доля разворот не предсказывала"
            return ("⚠️ " + head[2:] + tail + ".\n⚠️ Перегрета лонгами, возможен разворот вниз: " + "; ".join(why) + "."
                    + peak_line), True
        return head + " — разворот при такой доле не чаще обычного." + peak_line, False
    stats = lsr_stats()
    if not stats:
        return f"👥 Лонгистов {lp:.0f}% аккаунтов на Bybit", False
    import analysis
    b = stats["buckets"].get(analysis.bucket_of(lp)) or {}
    base_rev, days = stats["base"].get("rev"), stats.get("days")
    if not b.get("n"):
        return f"👥 Лонгистов {lp:.0f}% аккаунтов — за ~{days} дн. таких случаев после пампа не было", False
    if b.get("signal"):
        return (f"⚠️ Возможен разворот: лонгистов {lp:.0f}% аккаунтов. За ~{days} дн. после пампов при такой доле "
                f"цена через сутки была ниже в {b['rev']:g}% случаев ({b['n']} случаев) против {base_rev:g}% в среднем."), True
    return (f"👥 Лонгистов {lp:.0f}% аккаунтов — за ~{days} дн. при такой доле разворот был не чаще обычного "
            f"({b['rev']:g}% против {base_rev:g}% в среднем, {b['n']} случаев)."), False


def asia_close_hour():
    """Час (по местному времени), когда закрывается биржа Гонконга, 16:00 HKT — конец азиатской сессии.
    Зимой это 9:00 по Берлину, летом 10:00: переход на летнее время учитывается сам."""
    hk = datetime.now(ZoneInfo("Asia/Hong_Kong")).replace(hour=16, minute=0, second=0, microsecond=0)
    return hk.astimezone(TZ).hour


def should_run():
    """Какую сводку отправлять сейчас: None, "regular" или "asia".
    Сводка уходит в первые 15 минут нужного часа (задача запускается каждые 15 минут)."""
    if os.getenv("FORCE_RUN") == "1":
        return "asia" if os.getenv("FORCE_ASIA") == "1" else "regular"
    now = datetime.now(TZ) + timedelta(minutes=3)  # запуск в :58 собирает сводку к началу следующего часа
    if now.minute >= 15:
        return None
    if os.getenv("ASIA_SUMMARY", "1") != "0" and now.weekday() < 5 and now.hour == asia_close_hour():
        return "asia"
    hours = {int(h) for h in os.getenv("SEND_HOURS", "15,18").split(",") if h.strip()}
    return "regular" if now.hour in hours else None


if __name__ == "__main__":
    if "--dry-run" in sys.argv:
        print(build_message())
        sys.exit()
    if "--alerts-dry" in sys.argv:
        run_alerts(dry=True)
        sys.exit()
    if not os.getenv("TELEGRAM_BOT_TOKEN", "").strip():
        sys.exit("Не задан TELEGRAM_BOT_TOKEN: добавьте токен бота в Render → Environment.")

    process_updates()

    if os.getenv("SCAN_NOW") == "1":
        store = storage()
        if store is None or store.set(f"scan:{datetime.now(TZ):%Y-%m-%d-%H}", "1", nx=True, ex=3 * 3600):
            try:
                run_scan(int(os.getenv("SCAN_COUNT", "3")), float(os.getenv("SCAN_MIN_GAIN", "15")))
            except Exception as e:
                print(f"[scan] ошибка: {e}", file=sys.stderr)

    if os.getenv("ALERTS", "1") != "0":
        try:
            run_alerts()
        except Exception as e:
            print(f"[alerts] ошибка: {e}", file=sys.stderr)

    kind = should_run()
    if kind:
        store = storage()
        slot = f"summary:{datetime.now(TZ) + timedelta(minutes=3):%Y-%m-%d-%H}"
        if store is not None and os.getenv("FORCE_RUN") != "1" and not store.set(slot, "1", nx=True, ex=6 * 3600):
            print("Сводка за этот час уже отправлена.")
        else:
            msg = build_message(asia=(kind == "asia"))
            # если собрали заранее (запуск в :58) — ждём ровно начала часа
            now = datetime.now(TZ)
            if now.minute >= 50:
                import time
                time.sleep(max(0, min((60 - now.minute) * 60 - now.second, 600)))
            send(msg)
            if os.getenv("SCAN_WITH_SUMMARY", "1") != "0":
                try:
                    run_scan(int(os.getenv("SCAN_COUNT", "3")), float(os.getenv("SCAN_MIN_GAIN", "15")))
                except Exception as e:
                    print(f"[scan] ошибка: {e}", file=sys.stderr)
            save_last_summary("asia" if kind == "asia" else f"h{(datetime.now(TZ) + timedelta(minutes=3)).hour}", msg)
            print("Сводка отправлена." if kind == "regular" else "Сводка после азиатской сессии отправлена.")
    else:
        print(f"Сейчас {datetime.now(TZ):%H:%M} по {TZ.key} — не время сводки.")
        refresh_lsr_stats()
