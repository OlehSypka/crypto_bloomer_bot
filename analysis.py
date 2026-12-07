"""
Анализ «доля лонгистов → разворот после пампа» по всем фьючерсам Bybit за ~2,5 месяца.

Данные: 4-часовые свечи и 4-часовая доля аккаунтов в лонге (account-ratio, до 500 точек ≈ 83 дня).
Момент пампа: цена выросла за 24 часа (6 свечей) на PUMP_MIN% и больше; одна монета — не чаще раза в сутки,
чтобы один памп не считался много раз. Разворот: через 24 часа цена ниже, чем в момент пампа.

Для каждой группы по доле лонгистов считаем, как часто был разворот, и сравниваем со средним по всем пампам.
Группа считается «сигнальной», только если разница большая (≥ MIN_EDGE п.п.), случаев достаточно (≥ MIN_N)
и разница статистически заметна (z ≥ 2). Иначе — доля лонгов разворот не предсказывала.
"""

import math
import statistics
import time

BYBIT = "https://api.bybit.com"
BUCKETS = [(0, 40), (40, 50), (50, 60), (60, 70), (70, 101)]
MIN_N, MIN_EDGE, MIN_Z = 30, 10.0, 2.0


def bucket_of(long_pct):
    for lo, hi in BUCKETS:
        if lo <= long_pct < hi:
            return f"{lo}-{min(hi, 100)}"
    return None


def collect(get_json, pump_min=30.0, log=print):
    started = time.time()
    tickers = get_json(f"{BYBIT}/v5/market/tickers?category=linear")["result"]["list"]
    symbols = [t["symbol"] for t in tickers if t["symbol"].endswith("USDT")]
    samples = []
    collect.peak_longs, collect.all_longs = [], []
    for i, sym in enumerate(symbols):
        try:
            kl = get_json(f"{BYBIT}/v5/market/kline?category=linear&symbol={sym}&interval=240&limit=1000")["result"]["list"]
            ar = get_json(f"{BYBIT}/v5/market/account-ratio?category=linear&symbol={sym}&period=4h&limit=500")["result"]["list"]
        except Exception as e:
            log(f"[analysis] {sym}: {e}")
            continue
        time.sleep(0.05)
        if len(kl) < 30 or len(ar) < 12:
            continue
        candles = sorted((int(k[0]), float(k[3]), float(k[4])) for k in kl)  # (время, low, close)
        idx = {t: j for j, (t, _, _) in enumerate(candles)}
        lmap = {int(a["timestamp"]): float(a["buyRatio"]) * 100 for a in ar}
        collect.all_longs += list(lmap.values())
        c = [x[2] for x in candles]
        for j in range(12, len(c) - 12):  # пики: рост 15%+ за 48ч, вершина ±24ч, затем падение 15%+ за 48ч
            if c[j] == max(c[j - 6:j + 7]) and candles[j][0] in lmap and min(c[j - 12:j]) and \
                    c[j] / min(c[j - 12:j]) >= 1.15 and min(c[j + 1:j + 13]) / c[j] <= 0.85:
                collect.peak_longs.append(lmap[candles[j][0]])
        last = -10 ** 9
        for t, br in sorted((int(a["timestamp"]), float(a["buyRatio"])) for a in ar):
            j = idx.get(t)
            if j is None or j < 6 or j + 6 >= len(candles) or j - last < 6:
                continue
            close, prev = candles[j][2], candles[j - 6][2]
            if not close or not prev:
                continue
            pump = (close / prev - 1) * 100
            if pump < pump_min:
                continue
            last = j
            samples.append({
                "sym": sym, "t": t, "pump": pump, "long": br * 100,
                "r24": (candles[j + 6][2] / close - 1) * 100,
                "dd24": (min(c[1] for c in candles[j + 1:j + 7]) / close - 1) * 100,
            })
    days = 0
    if samples:
        days = (max(s["t"] for s in samples) - min(s["t"] for s in samples)) / 86400000
    log(f"[analysis] пампов от +{pump_min:g}%: {len(samples)} на {len({s['sym'] for s in samples})} монетах, "
        f"период ~{days:.0f} дн., {time.time() - started:.0f} c")
    return samples, days


def summarize(samples, days, pump_min):
    def block(rows):
        n = len(rows)
        if not n:
            return {"n": 0}
        return {
            "n": n, "coins": len({r["sym"] for r in rows}),
            "rev": round(100 * sum(r["r24"] < 0 for r in rows) / n, 1),        # % разворотов (ниже через 24ч)
            "drop10": round(100 * sum(r["dd24"] <= -10 for r in rows) / n, 1),
            "med_r24": round(statistics.median(r["r24"] for r in rows), 1),
        }

    base = block(samples)
    p0 = base.get("rev", 0) / 100
    out = {"pump_min": pump_min, "days": round(days), "base": base, "buckets": {}, "updated": int(time.time())}
    pk, al = getattr(collect, "peak_longs", []), getattr(collect, "all_longs", [])
    if pk and al:
        out["peaks"] = {"n": len(pk), "median": round(statistics.median(pk), 1),
                        "q25": round(sorted(pk)[len(pk) // 4], 1), "q75": round(sorted(pk)[3 * len(pk) // 4], 1),
                        "overall_median": round(statistics.median(al), 1)}
    for lo, hi in BUCKETS:
        key = f"{lo}-{min(hi, 100)}"
        b = block([s for s in samples if lo <= s["long"] < hi])
        if b["n"] and 0 < p0 < 1:
            z = (b["rev"] / 100 - p0) / math.sqrt(p0 * (1 - p0) / b["n"])
            b["z"] = round(z, 2)
            b["signal"] = b["n"] >= MIN_N and b["rev"] - base["rev"] >= MIN_EDGE and z >= MIN_Z
        else:
            b["signal"] = False
        out["buckets"][key] = b
    return out


def report(stats):
    """Короткий текст для владельца бота."""
    b = stats["base"]
    lines = [f"📊 Анализ доли лонгистов (Bybit, ~{stats['days']} дн., пампы от +{stats['pump_min']:g}% за сутки)",
             f"Всего пампов: {b.get('n', 0)} на {b.get('coins', 0)} монетах. "
             f"В среднем через сутки цена была ниже в {b.get('rev', 0):g}% случаев.", ""]
    for key, x in stats["buckets"].items():
        if not x["n"]:
            lines.append(f"• лонгистов {key}%: нет случаев")
            continue
        mark = " ⚠️ чаще разворот" if x.get("signal") else ""
        lines.append(f"• лонгистов {key}%: {x['n']} случаев, ниже через сутки в {x['rev']:g}%, "
                     f"типично {x['med_r24']:+g}%{mark}")
    if stats.get("peaks"):
        pk = stats["peaks"]
        lines += ["", f"📍 На пиках перед падением (рост 15%+ за 2 дня, потом −15% и больше) — {pk['n']} случаев: "
                      f"лонгистов было {pk['q25']:g}–{pk['q75']:g}%, в середине {pk['median']:g}%, "
                      f"а в обычное время в середине {pk['overall_median']:g}%."]
    sig = [k for k, x in stats["buckets"].items() if x.get("signal")]
    lines.append("")
    if sig:
        lines.append("Заметно чаще разворачивались при доле лонгистов: " + ", ".join(f"{k}%" for k in sig)
                     + ". Это будет отмечаться в тревогах.")
    else:
        lines.append("Ни при какой доле лонгистов разворот не был заметно чаще среднего — "
                     "в тревогах доля лонгов показывается просто как информация.")
    return "\n".join(lines)
