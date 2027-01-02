"""
Backtest of the bot's own stage-1 rules on Binance 1h history (temporal holdout, previous 300 candles only).
Compares ATR/swing and SMC exits after the same strategy analysis; each mode independently tracks one open trade,
shows results by score band and side, and scores every concept (FVG, sweeps, S/R, trend ...) on its own.
Uses next-candle-open entries and configurable fee/slippage assumptions. Limits: past data, stage 1 only
(no multi-timeframe, order book, derivatives, funding, variable spreads or market impact).
"""
import html
import math
import os
import random
import re
import time
from concurrent.futures import ThreadPoolExecutor

import signal_once as S

COINS = max(3, min(60, int(os.getenv("BT_COINS") or 25)))
CANDLES = max(600, min(20000, int(os.getenv("BT_CANDLES") or 2000)))
STEP = max(1, int(os.getenv("BT_STEP") or 2))
HORIZON, WINDOW, SPLIT = 72, 300, 0.6
MODES = ("atr", "smc")
REG = {}
FEE = float(os.getenv("BT_FEE_PCT") or 0.10)          # percent per side (Binance spot taker is about 0.10)
SLIPPAGE = float(os.getenv("BT_SLIPPAGE_PCT") or 0.05)
if not math.isfinite(FEE) or FEE < 0 or not math.isfinite(SLIPPAGE) or SLIPPAGE < 0:
    raise ValueError("BT_FEE_PCT and BT_SLIPPAGE_PCT must be finite, non-negative percentages")


BTC_CLOSE = {}


def btc_regime(n=2400):
    """BTC daily trend (EMA50 above EMA200) and close by day; the previous day's value is used so nothing looks ahead."""
    rows, end = [], None
    while len(rows) < n:
        r = S.binance("/api/v3/klines?symbol=BTCUSDT&interval=1d&limit=1000" + (f"&endTime={end}" if end else ""))
        if not r:
            break
        rows = r + rows
        end = r[0][0] - 1
        if len(r) < 1000:
            break
    rows = rows[:-1]
    c = [float(r[4]) for r in rows]
    e50, e200 = S.ema(c, 50), S.ema(c, 200)
    for i in range(len(c)):
        BTC_CLOSE[int(rows[i][0]) // 86400000] = c[i]
    return {int(rows[i][0]) // 86400000: e50[i] > e200[i] for i in range(200, len(c))}


def fetch(sym):
    rows, end = [], None
    while len(rows) < CANDLES + 1:
        r = S.binance(f"/api/v3/klines?symbol={sym}&interval=1h&limit=1000" + (f"&endTime={end}" if end else ""))
        if not r:
            break
        rows = r + rows
        end = r[0][0] - 1
        if len(r) < 1000:
            break
    rows = rows[:-1][-CANDLES:]                      # drop the unfinished candle
    return {"t": [int(x[0]) for x in rows], "o": [float(x[1]) for x in rows], "h": [float(x[2]) for x in rows],
            "l": [float(x[3]) for x in rows], "c": [float(x[4]) for x in rows], "v": [float(x[5]) for x in rows],
            "tb": [float(x[9]) if len(x) > 9 else float(x[5]) / 2 for x in rows]}


def norm(cat, text):
    return f"{cat}: " + re.sub(r"\s+", " ", re.sub(r"[\d.,]+%?", "#", text.split(" (")[0])).strip()


def trend_flags(c, i, buy):
    """Does the trend of this coin on 4h / 12h / 1d (sampled from the 1h closes up to candle i) agree with the trade?"""
    want, out = (1 if buy else -1), {}
    for name, k in (("4h", 4), ("12h", 12), ("1d", 24)):
        idx = list(range(i, -1, -k))[:120][::-1]
        out[name] = (S.trend_dir([c[j] for j in idx]) == want) if len(idx) >= 35 else None
    have = [v for v in out.values() if v is not None]
    out["majority"] = (sum(have) * 2 > len(have)) if len(have) >= 2 else None
    return out


def resolve(D, first, end, buy, entry, sl, tp, dist):
    """Resolve bars chronologically; gaps fill at the open and ambiguous bars assume the stop."""
    for j in range(first, end):
        open_price = D["o"][j]
        if (open_price <= sl) if buy else (open_price >= sl):
            return ((open_price - entry) if buy else (entry - open_price)) / dist, j
        if (open_price >= tp) if buy else (open_price <= tp):
            return abs(tp - entry) / dist, j
        hi, lo = D["h"][j], D["l"][j]
        if (lo <= sl) if buy else (hi >= sl):
            return ((sl - entry) if buy else (entry - sl)) / dist, j
        if (hi >= tp) if buy else (lo <= tp):
            return abs(tp - entry) / dist, j
    j = end - 1
    last = D["c"][j]
    return ((last - entry) if buy else (entry - last)) / dist, j


def simulate(sym, D):
    """Evaluate closed-candle signals with next-candle-open fills and one trade at a time per mode."""
    n, split = len(D["c"]), int(len(D["c"]) * SPLIT)
    out = {m: [] for m in MODES}
    free = {m: WINDOW for m in MODES}
    i = WINDOW
    while i < n - 2:
        if all(i < free[m] for m in MODES):
            i += STEP
            continue
        d = {k: v[i - WINDOW + 1:i + 1] for k, v in D.items()}
        d["now"] = d["c"][-1]
        r = S.analyze_full(d)
        sc = r["score"]
        if abs(sc) >= S.PRE_SCORE:
            side, entry, buy = ("BUY" if sc > 0 else "SELL"), D["o"][i + 1], sc > 0
            con = [norm(c, t) for c, items in r["parts"].items() for p, t in items if p != 0 and (p > 0) == buy]
            for m in MODES:
                if i < free[m]:
                    continue
                lv = S.trade_levels(d, side, entry, r["atr"]) if m == "atr" else S.smc_levels(d, side, entry, r["atr"])
                if lv is None:
                    continue
                sl, tp, dist = lv
                if dist / entry * 100 > S.MAX_SL_PCT:
                    continue
                res, j = resolve(D, i + 1, min(i + 1 + HORIZON, n), buy, entry, sl, tp, dist)
                day = D["t"][i] // 86400000 - 1
                gross = res * dist / entry * 100
                costs = 2 * (FEE + SLIPPAGE)
                out[m].append({"sym": sym, "side": side, "entry": entry, "score": abs(sc), "R": res, "pct": gross,
                               "Rn": res - costs / (dist / entry * 100), "pn": gross - costs,
                               "opened": D["t"][i + 1], "closed": D["t"][j],
                               "oos": i + 1 >= split, "con": con, "gate": (REG[day] == buy) if day in REG else None,
                               "flags": {**trend_flags(D["c"], i, buy), "btc": (REG[day] == buy) if day in REG else None}})
                free[m] = j + 1
        i += STEP
    return out


def st(tr):
    if not tr:
        return None
    w = [t["R"] for t in tr if t["R"] > 0]
    lo = [t["R"] for t in tr if t["R"] <= 0]
    pf = sum(w) / abs(sum(lo)) if lo and sum(lo) else float("inf")
    return {"n": len(tr), "wr": len(w) / len(tr) * 100, "R": sum(t["R"] for t in tr) / len(tr),
            "pct": sum(t["pct"] for t in tr) / len(tr), "pf": pf, "dd": max_drawdown_r(tr)}


def reliability(n):
    if n < 30:
        return "insufficient sample (<30)"
    if n < 100:
        return "preliminary sample"
    return "larger sample (still not predictive)"


def monte_carlo(tr, simulations=1000, seed=2026):
    """Bootstrap net trade R outcomes; assumes independent trades and is not a forecast."""
    outcomes = [t["Rn"] for t in tr]
    if not outcomes:
        return None
    if len(outcomes) > 2000:
        stride = len(outcomes) / 2000
        outcomes = [outcomes[int(i * stride)] for i in range(2000)]
    rng = random.Random(seed)
    final_r, drawdowns = [], []
    for _ in range(simulations):
        equity = peak = max_dd = 0.0
        for _ in outcomes:
            equity += rng.choice(outcomes)
            peak = max(peak, equity)
            max_dd = max(max_dd, peak - equity)
        final_r.append(equity)
        drawdowns.append(max_dd)
    final_r.sort()
    drawdowns.sort()
    return {
        "p05_final_r": final_r[int((len(final_r) - 1) * 0.05)],
        "p95_drawdown_r": drawdowns[int((len(drawdowns) - 1) * 0.95)],
        "sampled_n": len(outcomes),
    }


def max_drawdown_r(tr):
    """Peak-to-trough drawdown in R after sorting trades by their simulated close time."""
    equity = peak = max_dd = 0.0
    for trade in sorted(tr, key=lambda t: (t.get("closed", 0), t.get("sym", ""))):
        equity += trade["R"]
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    return max_dd


def row(label, s, with_drawdown=False):
    if not s:
        return f"{label}: no trades"
    pf = "∞" if s["pf"] == float("inf") else f"{s['pf']:.2f}"
    dd = f" · max DD {s['dd']:.1f}R" if with_drawdown else ""
    return f"{label}: {s['n']} · win {s['wr']:.0f}% · {s['R']:+.2f}R · {s['pct']:+.2f}%/trade · PF {pf}{dd} · {reliability(s['n'])}"


def send_blocks(blocks):
    chunk = ""
    for b in blocks:
        if chunk and len(chunk) + len(b) > 3500:
            S.send_telegram(chunk.strip(), status=True)
            chunk = ""
        chunk += b + "\n\n"
    if chunk.strip():
        S.send_telegram(chunk.strip(), status=True)


def main():
    t0 = time.time()
    syms = S.get_top_symbols(COINS)
    with ThreadPoolExecutor(max_workers=4) as ex:
        data = list(ex.map(fetch, syms))
    try:
        REG.update(btc_regime())
    except Exception as e:
        print("BTC regime unavailable:", e)
    trades = {m: [] for m in MODES}
    for sym, D in zip(syms, data):
        if len(D["c"]) > WINDOW + 50:
            res = simulate(sym, D)
            for m in MODES:
                trades[m] += res[m]
            print(f"{sym}: atr {len(trades['atr'])} / smc {len(trades['smc'])} trades so far ({time.time() - t0:.0f}s)", flush=True)
    A, M = trades["atr"], trades["smc"]
    span = ""
    try:
        d0 = min(D["t"][WINDOW] for D in data if len(D["c"]) > WINDOW) // 86400000
        d1 = max(D["t"][-1] for D in data if len(D["c"]) > WINDOW) // 86400000
        c0 = BTC_CLOSE[max(k for k in BTC_CLOSE if k <= d0)]
        c1 = BTC_CLOSE[max(k for k in BTC_CLOSE if k <= d1)]
        span = f" · BTC moved {(c1 / c0 - 1) * 100:+.0f}% over the tested period"
    except Exception:
        pass
    names = {"atr": "ATR/swing exits (current)", "smc": "SMC exits (FVG / order block / swing)"}
    blocks = [f"🧪 <b>Backtest</b> · {len(syms)} coins · about {CANDLES / 24:.0f} days of 1h candles{span}",
              "<b>Exit modes after shared analysis</b>\n" + "\n".join(row(names[m], st(trades[m])) for m in MODES)
              + "\nEach mode runs independently and may take different trades because of its open-trade lockout. "
              "R = multiples of each trade's own stop; %/trade is average price move."]
    blocks.append("<b>By direction</b>\n" + "\n".join(
        row(f"{names[m].split(' ')[0]} {sd}", st([t for t in trades[m] if t["side"] == sd])) for m in MODES for sd in ("BUY", "SELL")))
    net = lambda tr: [{**t, "R": t["Rn"], "pct": t["pn"]} for t in tr]
    cost = FEE + SLIPPAGE
    blocks.append(f"<b>After modeled costs (fee {FEE:g}% + slippage {SLIPPAGE:g}% per side)</b>\n"
                  + "\n".join(row(f"{names[m].split(' ')[0]} {lbl}", st(net([t for t in trades[m] if sd is None or t["side"] == sd])))
                               for m in MODES for lbl, sd in (("all", None), ("BUY", "BUY"), ("SELL", "SELL")))
                  + f"\nModeled round-trip friction is {2 * cost:g}% of notional. Funding, spread variation, market impact and partial fills are not modeled."
                  + "\nBinance spot cannot sell short. SELL signals need futures or margin, which add funding costs and extra risk.")
    wf = ["<b>Walk-forward: older 60% vs newer 40% holdout (after modeled costs)</b>"]
    for mode in MODES:
        rows = trades[mode]
        older = st(net([t for t in rows if not t["oos"]]))
        newer = st(net([t for t in rows if t["oos"]]))
        wf.append(row(f"{mode.upper()} older", older, with_drawdown=True))
        wf.append(row(f"{mode.upper()} holdout", newer, with_drawdown=True))
    blocks.append("\n".join(wf))
    oos_atr = net([t for t in A if t["oos"]])
    mc = monte_carlo(oos_atr)
    if mc:
        blocks.append(
            "<b>Bootstrap sensitivity (ATR holdout, after modeled costs)</b>\n"
            f"5th percentile ending result {mc['p05_final_r']:+.1f}R · "
            f"95th percentile max drawdown {mc['p95_drawdown_r']:.1f}R over 1,000 resamples "
            f"of {mc['sampled_n']} representative trades.\n"
            "Resamples assume independent trades; cross-coin correlation and regime clustering are not captured."
        )
    lab = []
    for key, label in (("4h", "This coin's 4h trend"), ("12h", "This coin's 12h trend"), ("1d", "This coin's daily trend"),
                       ("majority", "Majority of 4h / 12h / 1d"), ("btc", "BTC daily trend (EMA50 vs EMA200)")):
        yes = st([t for t in A if t["flags"].get(key) is True])
        no = st([t for t in A if t["flags"].get(key) is False])
        lab.append(f"{label}\n   agrees: {row('', yes)[2:]}\n   disagrees: {row('', no)[2:]}")
    blocks.append("<b>Does trend alignment help?</b> (ATR exits; a gate is worth using only if 'agrees' is clearly better than 'disagrees')\n"
                  + "\n".join(lab)
                  + "\nDaily trend by direction:\n" + "\n".join(
                      f"   {sd}: agrees {row('', st([t for t in A if t['side'] == sd and t['flags'].get('1d') is True]))[2:]} | "
                      f"disagrees {row('', st([t for t in A if t['side'] == sd and t['flags'].get('1d') is False]))[2:]}"
                      for sd in ("BUY", "SELL"))
                  + "\nThis period may be mostly one market direction, so read it together with the History study.")
    bands = ((S.PRE_SCORE, 34), (35, 44), (45, 999))
    blocks.append("<b>By score (ATR exits)</b>\n" + "\n".join(
        row(f"Score {lo_}{'+' if hi_ == 999 else '-' + str(hi_)}", st([t for t in A if lo_ <= t["score"] <= hi_])) for lo_, hi_ in bands))

    stats = {}
    for t in A:
        for c in set(t["con"]):
            stats.setdefault(c, []).append(t)
    rows = []
    for c, tr in stats.items():
        a, o = st([t for t in tr if not t["oos"]]), st([t for t in tr if t["oos"]])
        if a and o and a["n"] >= 25 and o["n"] >= 25:
            rows.append((o["R"], c, a, o))
    rows.sort(reverse=True)
    f = lambda r: f"{html.escape(r[1])}: {r[3]['n']} · {r[3]['wr']:.0f}% · {r[3]['R']:+.2f}R (newer) / {r[2]['R']:+.2f}R (older)"
    sc = ["<b>Concept scorecard</b> (ATR exits, each concept alone, older 60% vs newer 40% of the period)"]
    if not rows:
        sc.append("Not enough trades per concept. Run with more coins or candles.")
    elif len(rows) <= 12:
        sc += [f(r) for r in rows]
    else:
        sc += [f(r) for r in rows[:7]] + ["…"] + [f(r) for r in rows[-5:]]
    both = [r for r in rows if r[2]["R"] > 0 and r[3]["R"] > 0]
    sc.append(f"Positive in BOTH periods: {len(both)} of {len(rows)}. With many concepts some look good by luck.")
    blocks.append("\n".join(sc))

    a, m = st(A), st(M)
    verdict = ["These rules lost money on this history. Do not trade them with real money." if a and a["R"] <= 0
               else "ATR exits were profitable on this history, which is no promise for the future."]
    if a and m:
        verdict.append(("SMC exits did better than ATR exits by " if m["pct"] > a["pct"] else "SMC exits did NOT beat ATR exits: ")
                       + f"{m['pct'] - a['pct']:+.2f}% per trade. Keep exit_mode at 'atr' unless SMC wins clearly with 100+ trades.")
    verdict.append(f"Break-even win rate is about {100 / (1 + S.RR):.0f}% at 1:{S.RR:g}; SMC exits have varying targets. Results use next-candle-open entries and modeled fees/slippage where labeled. Rows under 30 trades are unreliable.")
    blocks.append("\n".join(verdict))
    msg = "\n\n".join(blocks)
    print(re.sub(r"<[^>]+>", "", msg))
    send_blocks(blocks)
    path = os.getenv("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as fh:
            fh.write(re.sub(r"<[^>]+>", "", msg) + "\n")


if __name__ == "__main__":
    main()
