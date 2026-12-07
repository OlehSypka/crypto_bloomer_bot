"""
Разовый анализ: при какой доле лонгистов (Bybit, доля аккаунтов в лонге) монеты после пампа разворачиваются вниз.

Берём все бессрочные фьючерсы USDT на Bybit, часовые свечи и часовую долю лонгистов (account-ratio)
за последние ~500 часов. «Момент пампа» — цена выросла за 24 часа на 10%+ (не чаще раза в 4 часа на монету).
Для каждого момента смотрим, что было дальше: изменение цены через 4, 12 и 24 часа и падение от точки входа
на 10%+ в течение 24 часов. Группируем по доле лонгистов и по силе пампа.
"""

import json
import statistics
import sys
import time

BYBIT = "https://api.bybit.com"


def run(get_json, log=print):
    started = time.time()
    tickers = get_json(f"{BYBIT}/v5/market/tickers?category=linear")["result"]["list"]
    symbols = [t["symbol"] for t in tickers if t["symbol"].endswith("USDT")]
    log(f"[analysis] символов: {len(symbols)}")

    samples = []
    for i, sym in enumerate(symbols):
        try:
            kl = get_json(f"{BYBIT}/v5/market/kline?category=linear&symbol={sym}&interval=60&limit=1000")["result"]["list"]
            ar = get_json(f"{BYBIT}/v5/market/account-ratio?category=linear&symbol={sym}&period=1h&limit=500")["result"]["list"]
        except Exception as e:
            log(f"[analysis] {sym}: {e}")
            continue
        time.sleep(0.05)
        if len(kl) < 60 or len(ar) < 30:
            continue
        candles = sorted(((int(k[0]), float(k[3]), float(k[4])) for k in kl))  # (время, low, close)
        idx = {t: j for j, (t, _, _) in enumerate(candles)}
        ratio = {int(a["timestamp"]): float(a["buyRatio"]) for a in ar}
        last_taken = -10 ** 9
        for t, br in sorted(ratio.items()):
            # account-ratio помечен временем начала часа; берём закрытие этой свечи
            j = idx.get(t)
            if j is None or j < 24 or j + 24 >= len(candles):
                continue
            close = candles[j][2]
            prev = candles[j - 24][2]
            if not prev or not close:
                continue
            pump = (close / prev - 1) * 100
            if pump < 10 or j - last_taken < 4:
                continue
            last_taken = j
            fwd = lambda h: (candles[j + h][2] / close - 1) * 100
            low24 = min(c[1] for c in candles[j + 1:j + 25])
            samples.append({
                "sym": sym, "pump": pump, "long": br * 100,
                "r4": fwd(4), "r12": fwd(12), "r24": fwd(24),
                "dd24": (low24 / close - 1) * 100,
            })
        if i % 100 == 0:
            log(f"[analysis] обработано {i}/{len(symbols)}, моментов пампа: {len(samples)}")

    log(f"[analysis] всего моментов пампа: {len(samples)}, монет: {len({s['sym'] for s in samples})}, "
        f"за {time.time() - started:.0f} c")

    def stats(rows):
        if not rows:
            return None
        return {
            "n": len(rows),
            "coins": len({r["sym"] for r in rows}),
            "med_r4": round(statistics.median(r["r4"] for r in rows), 1),
            "med_r24": round(statistics.median(r["r24"] for r in rows), 1),
            "down24": round(100 * sum(r["r24"] < 0 for r in rows) / len(rows)),       # % случаев ниже через 24ч
            "drop10": round(100 * sum(r["dd24"] <= -10 for r in rows) / len(rows)),   # % случаев падения на 10%+
            "drop20": round(100 * sum(r["dd24"] <= -20 for r in rows) / len(rows)),
        }

    long_buckets = [(0, 30), (30, 40), (40, 50), (50, 60), (60, 70), (70, 80), (80, 101)]
    pump_buckets = [(10, 30), (30, 100), (100, 10 ** 6)]
    result = {"all": stats(samples), "by_long": {}, "by_pump_long": {}}
    for lo, hi in long_buckets:
        result["by_long"][f"{lo}-{hi}"] = stats([s for s in samples if lo <= s["long"] < hi])
    for plo, phi in pump_buckets:
        sub = [s for s in samples if plo <= s["pump"] < phi]
        result["by_pump_long"][f"pump {plo}-{phi}"] = {
            "all": stats(sub),
            **{f"long {lo}-{hi}": stats([s for s in sub if lo <= s["long"] < hi]) for lo, hi in long_buckets},
        }
    # Связь доли лонгов с дальнейшим движением (корреляция по рангам — устойчива к выбросам)
    try:
        ranks = lambda xs: {v: k for k, v in enumerate(sorted(xs))}
        L = [s["long"] for s in samples]
        R = [s["r24"] for s in samples]
        rl, rr = ranks(L), ranks(R)
        result["spearman_long_vs_r24"] = round(statistics.correlation([rl[x] for x in L], [rr[x] for x in R]), 3)
    except Exception:
        pass

    log("[analysis] RESULT " + json.dumps(result, ensure_ascii=False))
    return result


if __name__ == "__main__":
    sys.path.insert(0, ".")
    import bot
    run(bot.get_json)
