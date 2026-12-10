#!/usr/bin/env python3
"""Nifty trade plan: every study, then one ticket per setup.

Studies run on free Yahoo data (daily 2y, 5-minute 60 days, India VIX):
  1. Daily context: trend, momentum, volatility, Bollinger squeeze, NR7/inside day, gap stats.
  2. Levels: prior day/week H-L, pivots, daily swing highs/lows, 20-session volume (or
     time-at-price) profile, round numbers -> clustered zones with a confluence count.
  3. Time of day: which 30-minute slots carry the move and set the day's high/low.
  4. Breakout and rejection backtest on 15-minute closes beyond the prior day's high/low
     over the last 60 sessions, with the plan's own stop, targets and 15:15 time exit.
  5. Option Greeks (Black-Scholes, India VIX as implied vol) for strikes round the money,
     and a full repricing of the chosen option / debit spread / futures at each exit.
  6. Monte Carlo and stock signals from nifty_quant.py.
Then it writes nifty/out/plan.md and nifty/out/plan.json: the exact tickets for the next
session, each with trigger bar, entry, stop, targets, time window, time stop, rupee P&L per
lot at each exit, and the expected P&L from the backtest hit rates. A ticket whose expected
P&L is negative is printed as NO TRADE. Not financial advice.
"""
import argparse, datetime as dt, json, math, os, sys
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from nifty_quant import fetch, fetch_daily, ema, rsi, atr, IST, RF, INDEX, OUT, analyze, read_list, LIST  # noqa: E402

VIX = "^INDIAVIX"
LOT = 75
N = lambda x: 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))
PDF = lambda x: math.exp(-0.5 * x * x) / math.sqrt(2 * math.pi)


# ----------------------------------------------------------------------------- data
def sessions_5m(doc):
    """Group 5-minute rows by IST session date -> list of (date, ndarray[t,o,h,l,c,v])."""
    by = {}
    for t, o, h, l, c, v in doc["rows"]:
        d = dt.datetime.fromtimestamp(t, IST)
        if d.time() < dt.time(9, 15) or d.time() >= dt.time(15, 30):
            continue
        by.setdefault(d.date(), []).append([t, o, h, l, c, v or 0])
    out = [(d, np.array(r, dtype=float)) for d, r in sorted(by.items()) if len(r) >= 60]
    return out


def bars_15m(s):
    """Aggregate a session's 5m array into 15m bars -> ndarray[t_end, o, h, l, c, v]."""
    out = []
    for i in range(0, len(s) - 2, 3):
        g = s[i:i + 3]
        out.append([g[-1, 0] + 300, g[0, 1], g[:, 2].max(), g[:, 3].min(), g[-1, 4], g[:, 5].sum()])
    return np.array(out)


def hhmm(ts):
    return dt.datetime.fromtimestamp(ts, IST).strftime("%H:%M")


# ----------------------------------------------------------------------------- 1. daily context
def daily_context(doc):
    r = np.array(doc["rows"], dtype=float)
    o, h, l, c, v = r[:, 1], r[:, 2], r[:, 3], r[:, 4], r[:, 5]
    n = len(c)
    sma = lambda k: c[-k:].mean()
    a14 = atr(h, l, c, 14)
    lr = np.diff(np.log(c))
    mid = np.convolve(c, np.ones(20) / 20, "valid")
    sd = np.array([c[i - 19:i + 1].std() for i in range(19, n)])
    bw = (4 * sd) / mid * 100
    pctb = (c[19:] - (mid - 2 * sd)) / (4 * sd)
    bw_pct = (bw[-252:] < bw[-1]).mean() * 100
    rng = h - l
    gaps = np.abs(o[1:] - c[:-1])[-60:]
    filled = np.mean([(l[i] <= c[i - 1] <= h[i]) for i in range(n - 60, n)])
    macd = ema(c, 12) - ema(c, 26)
    hist = macd - ema(macd, 9)
    return {
        "date": dt.datetime.fromtimestamp(r[-1, 0], IST).strftime("%Y-%m-%d"), "open": o[-1], "high": h[-1], "low": l[-1], "close": c[-1],
        "prev_close": c[-2], "ret_1d": (c[-1] / c[-2] - 1) * 100, "sma20": sma(20), "sma50": sma(50), "sma200": sma(200),
        "sma20_slope5": (sma(20) - c[-6:-1].mean() if False else (c[-20:].mean() - c[-25:-5].mean())), "rsi14": rsi(c, 14), "macd_hist": hist[-1], "macd_hist_prev": hist[-2],
        "atr14": a14, "range_today": rng[-1], "range_vs_atr": rng[-1] / a14, "vol20": lr[-20:].std() * math.sqrt(252) * 100,
        "boll_pctb": pctb[-1], "boll_bw_pct": bw_pct, "nr7": bool(rng[-1] <= rng[-7:].min()), "inside_day": bool(h[-1] <= h[-2] and l[-1] >= l[-2]),
        "gap_avg": gaps.mean(), "gap_fill_pct": filled * 100, "hi52": h[-252:].max(), "lo52": l[-252:].min(),
        "prev_week_high": h[-6:-1].max(), "prev_week_low": l[-6:-1].min(), "arrays": (o, h, l, c, v)}


# ----------------------------------------------------------------------------- 2. levels
def swing_levels(h, l, k=2, lookback=120, tol=0.003):
    """Fractal swing highs/lows in the last `lookback` daily bars, de-duplicated within tol."""
    hi, lo = [], []
    for i in range(max(k, len(h) - lookback), len(h) - k):
        if h[i] == h[i - k:i + k + 1].max(): hi.append(h[i])
        if l[i] == l[i - k:i + k + 1].min(): lo.append(l[i])
    def dedup(xs):
        out = []
        for x in sorted(xs):
            if not out or abs(x - out[-1]) / x > tol: out.append(x)
        return out
    return dedup(hi), dedup(lo)


def profile(sess, n_sessions=20, bin_pts=25):
    """Volume at price over the last n sessions (time-at-price if the index has no volume)."""
    rows = np.vstack([s for _, s in sess[-n_sessions:]])
    use_vol = rows[:, 5].sum() > 0
    w = rows[:, 5] if use_vol else np.ones(len(rows))
    px = rows[:, 4]
    lo, hi = math.floor(px.min() / bin_pts) * bin_pts, math.ceil(px.max() / bin_pts) * bin_pts
    edges = np.arange(lo, hi + bin_pts, bin_pts)
    hist, _ = np.histogram(px, bins=edges, weights=w)
    mids = edges[:-1] + bin_pts / 2
    order = np.argsort(hist)[::-1]
    hvn = [float(mids[i]) for i in order[:4]]
    poc = float(mids[order[0]])
    lvn = [float(mids[i]) for i in np.argsort(hist)[:3] if hist[i] < hist.mean() * 0.35 and lo + bin_pts < mids[i] < hi - bin_pts]
    return {"kind": "volume" if use_vol else "time-at-price", "poc": poc, "hvn": sorted(hvn), "lvn": sorted(lvn), "value_lo": float(np.percentile(px, 15)), "value_hi": float(np.percentile(px, 85))}


def zones(ctx, prof, swings, sess):
    """Collect every level with a label, cluster within 0.15% into zones, count confluence."""
    c = ctx["close"]
    P = (ctx["high"] + ctx["low"] + ctx["close"]) / 3
    lv = [(ctx["high"], "prior day high"), (ctx["low"], "prior day low"), (ctx["close"], "prior close"), (P, "pivot"),
          (2 * P - ctx["low"], "R1"), (2 * P - ctx["high"], "S1"), (P + (ctx["high"] - ctx["low"]), "R2"), (P - (ctx["high"] - ctx["low"]), "S2"),
          (ctx["prev_week_high"], "5-day high"), (ctx["prev_week_low"], "5-day low"), (ctx["sma20"], "20-day avg"), (ctx["sma50"], "50-day avg"),
          (ctx["hi52"], "52-week high"), (prof["poc"], "profile POC")]
    lv += [(x, "volume node") for x in prof["hvn"]] + [(x, "swing high") for x in swings[0]] + [(x, "swing low") for x in swings[1]]
    for r in (100, 500):
        for k in (math.floor(c / r) * r, math.ceil(c / r) * r):
            lv.append((k, "round %d" % r))
    # intraday swing levels from the last 10 sessions' 15m bars
    for _, s in sess[-10:]:
        b = bars_15m(s)
        lv.append((b[:, 2].max(), "recent session high")); lv.append((b[:, 3].min(), "recent session low"))
    lv = [(float(x), n) for x, n in lv if x and abs(x - c) / c < 0.06]
    lv.sort()
    zs = []
    for x, n in lv:
        if zs and (x - zs[-1]["hi"]) / c < 0.0015 and (x - zs[-1]["lo"]) / c < 0.003:
            zs[-1]["hi"] = max(zs[-1]["hi"], x); zs[-1]["names"].append(n)
        else:
            zs.append({"lo": x, "hi": x, "names": [n]})
    for z in zs:
        z["mid"] = (z["lo"] + z["hi"]) / 2; z["count"] = len(z["names"]); z["side"] = "above" if z["mid"] > c else "below"
        z["dist"] = z["mid"] - c
    return zs


# ----------------------------------------------------------------------------- 3. time of day
def time_of_day(sess):
    slots = [(dt.time(9, 15), dt.time(9, 45)), (dt.time(9, 45), dt.time(10, 15)), (dt.time(10, 15), dt.time(10, 45)), (dt.time(10, 45), dt.time(11, 15)),
             (dt.time(11, 15), dt.time(11, 45)), (dt.time(11, 45), dt.time(12, 15)), (dt.time(12, 15), dt.time(12, 45)), (dt.time(12, 45), dt.time(13, 15)),
             (dt.time(13, 15), dt.time(13, 45)), (dt.time(13, 45), dt.time(14, 15)), (dt.time(14, 15), dt.time(14, 45)), (dt.time(14, 45), dt.time(15, 15)), (dt.time(15, 15), dt.time(15, 30))]
    stats = [{"slot": "%s-%s" % (a.strftime("%H:%M"), b.strftime("%H:%M")), "move": [], "range": [], "hi": 0, "lo": 0} for a, b in slots]
    for _, s in sess:
        times = [dt.datetime.fromtimestamp(t, IST).time() for t in s[:, 0]]
        ih, il = int(s[:, 2].argmax()), int(s[:, 3].argmin())
        for k, (a, b) in enumerate(slots):
            idx = [i for i, t in enumerate(times) if a <= t < b]
            if not idx: continue
            g = s[idx]
            stats[k]["move"].append(abs(g[-1, 4] - g[0, 1])); stats[k]["range"].append(g[:, 2].max() - g[:, 3].min())
            if a <= times[ih] < b: stats[k]["hi"] += 1
            if a <= times[il] < b: stats[k]["lo"] += 1
    n = len(sess)
    for st in stats:
        st["avg_move"] = float(np.mean(st["move"])) if st["move"] else 0; st["avg_range"] = float(np.mean(st["range"])) if st["range"] else 0
        st["p_day_high"] = st["hi"] / n * 100; st["p_day_low"] = st["lo"] / n * 100
        del st["move"], st["range"], st["hi"], st["lo"]
    return stats


# ----------------------------------------------------------------------------- 4. backtest
def parse_windows(text):
    """'09:45-10:15, 13:15-13:45' -> [(time, time), ...]"""
    out = []
    for part in text.split(","):
        a, b = part.strip().split("-")
        out.append((dt.datetime.strptime(a, "%H:%M").time(), dt.datetime.strptime(b, "%H:%M").time()))
    return out


def merge_slots(slots):
    """Merge touching 30-minute slots into ranges."""
    rs = []
    for sl in slots:
        a, b = sl.split("-")
        if rs and rs[-1][1] == a: rs[-1][1] = b
        else: rs.append([a, b])
    return ", ".join("%s-%s" % (a, b) for a, b in rs)


def backtest(sess, stop_pts, t1_pts, t2_pts, windows=None, flat=dt.time(15, 15)):
    first_entry, last_entry = dt.time(9, 30), dt.time(14, 30)
    win = parse_windows(windows) if windows else None
    """15m close beyond prior-day high/low -> breakout; wick beyond then close back inside -> rejection fade.
    Exits: stop, T1 (book), runner (stop to entry after T1, exit at T2 / entry / flat), flat time."""
    res = {"breakout_long": [], "breakout_short": [], "reject_short": [], "reject_long": []}
    for i in range(1, len(sess)):
        pdh, pdl, pdc = sess[i - 1][1][:, 2].max(), sess[i - 1][1][:, 3].min(), sess[i - 1][1][-1, 4]
        s = sess[i][1]; b15 = bars_15m(s)
        taken = set()
        for j, bar in enumerate(b15):
            t_end = dt.datetime.fromtimestamp(bar[0], IST).time()
            if t_end < first_entry or t_end > last_entry: continue
            if win and not any(a < t_end <= b for a, b in win): continue
            sigs = []
            if bar[4] > pdh and "bl" not in taken: sigs.append(("breakout_long", +1, bar[4], "bl"))
            if bar[4] < pdl and "bs" not in taken: sigs.append(("breakout_short", -1, bar[4], "bs"))
            if bar[2] > pdh and bar[4] < pdh and "rs" not in taken and j > 0: sigs.append(("reject_short", -1, bar[4], "rs"))
            if bar[3] < pdl and bar[4] > pdl and "rl" not in taken and j > 0: sigs.append(("reject_long", +1, bar[4], "rl"))
            for name, sgn, entry, tag in sigs:
                taken.add(tag)
                stop, t1, t2 = entry - sgn * stop_pts, entry + sgn * t1_pts, entry + sgn * t2_pts
                after = s[s[:, 0] >= bar[0]]
                out1 = None; out2 = None; be = False; t_exit = None
                for k, row in enumerate(after):
                    tm = dt.datetime.fromtimestamp(row[0], IST).time()
                    hi, lo, cl = row[2], row[3], row[4]
                    adverse = lo <= stop if sgn > 0 else hi >= stop
                    hit1 = hi >= t1 if sgn > 0 else lo <= t1
                    hit2 = hi >= t2 if sgn > 0 else lo <= t2
                    back_to_entry = lo <= entry if sgn > 0 else hi >= entry
                    if out1 is None:
                        if adverse: out1 = ("stop", -stop_pts); out2 = ("stop", -stop_pts); t_exit = tm; break
                        if hit1: out1 = ("t1", t1_pts); be = True; t_exit = tm
                    if be and out2 is None:
                        if hit2: out2 = ("t2", t2_pts); break
                        if k > 0 and back_to_entry and not hit1: out2 = ("breakeven", 0.0); break
                    if tm >= flat:
                        pl = (cl - entry) * sgn
                        if out1 is None: out1 = ("flat", pl)
                        if out2 is None: out2 = ("flat", pl)
                        t_exit = t_exit or tm; break
                if out1 is None: out1 = ("flat", (after[-1, 4] - entry) * sgn)
                if out2 is None: out2 = ("flat", (after[-1, 4] - entry) * sgn)
                res[name].append({"date": str(sess[i][0]), "time": t_end.strftime("%H:%M"), "entry": entry, "book": out1, "runner": out2, "exit_time": (t_exit or flat).strftime("%H:%M")})
    summary = {}
    for name, trades in res.items():
        n = len(trades)
        if n == 0: summary[name] = {"n": 0}; continue
        b = np.array([t["book"][1] for t in trades]); r = np.array([t["runner"][1] for t in trades])
        summary[name] = {"n": n, "p_t1": float(np.mean([t["book"][0] == "t1" for t in trades]) * 100), "p_stop": float(np.mean([t["book"][0] == "stop" for t in trades]) * 100),
                         "p_flat": float(np.mean([t["book"][0] == "flat" for t in trades]) * 100), "p_t2": float(np.mean([t["runner"][0] == "t2" for t in trades]) * 100),
                         "avg_pts_book": float(b.mean()), "avg_pts_runner": float(r.mean()), "sum_pts_book": float(b.sum()), "sum_pts_runner": float(r.sum()),
                         "avg_R_book": float(b.mean() / stop_pts), "avg_R_runner": float(r.mean() / stop_pts),
                         "median_entry_time": sorted(t["time"] for t in trades)[n // 2], "last5": [(t["date"], t["time"], t["book"][0], t["runner"][0]) for t in trades[-5:]]}
    return summary, res


# ----------------------------------------------------------------------------- 5. options
def bs(S, K, T, r, sig, call):
    if T <= 0:
        return {"price": max(0.0, (S - K) if call else (K - S)), "delta": float(call) if S > K else (0.0 if call else -1.0), "gamma": 0.0, "theta": 0.0, "vega": 0.0}
    d1 = (math.log(S / K) + (r + sig * sig / 2) * T) / (sig * math.sqrt(T)); d2 = d1 - sig * math.sqrt(T)
    if call:
        price = S * N(d1) - K * math.exp(-r * T) * N(d2); delta = N(d1); th = -S * PDF(d1) * sig / (2 * math.sqrt(T)) - r * K * math.exp(-r * T) * N(d2)
    else:
        price = K * math.exp(-r * T) * N(-d2) - S * N(-d1); delta = N(d1) - 1; th = -S * PDF(d1) * sig / (2 * math.sqrt(T)) + r * K * math.exp(-r * T) * N(-d2)
    return {"price": price, "delta": delta, "gamma": PDF(d1) / (S * sig * math.sqrt(T)), "theta": th / 365, "vega": S * PDF(d1) * math.sqrt(T) / 100}


def next_expiry(plan_date, weekday=1):
    d = plan_date
    while d.weekday() != weekday: d += dt.timedelta(days=1)
    return dt.datetime.combine(d, dt.time(15, 30), IST)


def years_to(expiry, when):
    return max((expiry - when).total_seconds(), 0) / (365 * 86400)


# ----------------------------------------------------------------------------- tickets
def make_ticket(side, zone, ctx, bt, iv, expiry, plan_date, stop_pts, t1_pts, t2_pts, windows, lot, kind="breakout"):
    sgn = 1 if side == "call" else -1
    if kind == "breakout":
        entry = (zone["hi"] + 5) if sgn > 0 else (zone["lo"] - 5)
        trigger = "15-minute bar CLOSES %s %s (%s)" % ("above" if sgn > 0 else "below", f"{zone['hi'] if sgn > 0 else zone['lo']:,.0f}", ", ".join(dict.fromkeys(zone["names"])))
        stats = bt["breakout_long" if sgn > 0 else "breakout_short"]
    else:
        entry = zone["lo"] - 5 if sgn < 0 else zone["hi"] + 5
        trigger = "15-minute bar WICKS %s %s and CLOSES back %s it" % ("above" if sgn < 0 else "below", f"{zone['hi'] if sgn < 0 else zone['lo']:,.0f}", "below" if sgn < 0 else "above")
        stats = bt["reject_short" if sgn < 0 else "reject_long"]
    stop, t1, t2 = entry - sgn * stop_pts, entry + sgn * t1_pts, entry + sgn * t2_pts
    # option: first strike beyond entry on the 50 grid, one step out of the money
    K = (math.ceil(entry / 50) * 50 + 50) if sgn > 0 else (math.floor(entry / 50) * 50 - 50)
    K2 = K + sgn * 200
    t_entry = dt.datetime.combine(plan_date, dt.time(10, 30), IST)  # typical trigger time; reprice later exits with less time
    def px(S, K_, hours_later, call):
        return bs(S, K_, years_to(expiry, t_entry + dt.timedelta(hours=hours_later)), RF, iv, call)
    call = sgn > 0
    g0 = px(entry, K, 0, call); g0b = px(entry, K2, 0, call)
    prem, prem_spread = g0["price"], g0["price"] - g0b["price"]
    legs = {"stop": (stop, 1.0), "t1": (t1, 1.5), "t2": (t2, 3.0), "flat_unchanged": (entry, 4.5)}
    pnl = {}
    for name, (S, hrs) in legs.items():
        opt = px(S, K, hrs, call)["price"] - prem
        spr = (px(S, K, hrs, call)["price"] - px(S, K2, hrs, call)["price"]) - prem_spread
        fut = (S - entry) * sgn
        pnl[name] = {"index_pts": (S - entry) * sgn, "futures": fut * lot, "option": opt * lot, "spread": spr * lot}
    n = stats.get("n", 0)
    ev = {}
    if n >= 8:
        p1, ps, pf = stats["p_t1"] / 100, stats["p_stop"] / 100, stats["p_flat"] / 100
        for inst in ("futures", "option", "spread"):
            ev[inst] = p1 * pnl["t1"][inst] + ps * pnl["stop"][inst] + pf * pnl["flat_unchanged"][inst]
        ev["runner_pts"] = stats["avg_pts_runner"]
    best = max((k for k in ("futures", "option", "spread") if k in ev), key=lambda k: ev[k], default=None)
    verdict = "NO TRADE" if (not ev or all(ev[k] <= 0 for k in ("futures", "option", "spread"))) else ("TRADE with %s" % best)
    return {"side": side, "kind": kind, "trigger": trigger, "entry": entry, "stop": stop, "t1": t1, "t2": t2, "stop_pts": stop_pts,
            "windows": windows, "time_stop": "15:15", "strike": K, "spread_sell_strike": K2, "premium_est": prem, "spread_debit_est": prem_spread,
            "greeks": {k: g0[k] for k in ("delta", "gamma", "theta", "vega")}, "pnl": pnl, "backtest": stats, "expected": ev, "verdict": verdict}


def fmt_ticket(t, lot):
    L = []
    L.append(f"### {t['side'].upper()} {t['kind']} — {t['verdict']}")
    L.append(f"- Trigger: {t['trigger']}, only between {t['windows']}")
    L.append(f"- Entry {t['entry']:,.0f} | Stop {t['stop']:,.0f} ({t['stop_pts']:.0f} pts) | Target 1 {t['t1']:,.0f} | Target 2 {t['t2']:,.0f} | Time stop {t['time_stop']} IST")
    L.append(f"- Option: {t['strike']:,.0f} {'CE' if t['side']=='call' else 'PE'} nearest weekly, est. premium {t['premium_est']:.0f} (delta {t['greeks']['delta']:+.2f}, theta {t['greeks']['theta']:.1f}/day, gamma {t['greeks']['gamma']:.5f}, vega {t['greeks']['vega']:.1f}); spread sells {t['spread_sell_strike']:,.0f}, est. debit {t['spread_debit_est']:.0f}")
    L.append(f"- Rules: book at T1 or move stop to entry and run for T2; exit on a 15-minute close back through the stop; flat by 15:15 whatever the price.")
    L.append("")
    L.append(f"| exit | index pts | futures INR/lot | option INR/lot | spread INR/lot |")
    L.append("|---|---|---|---|---|")
    for k, lab in (("stop", "stop"), ("t1", "target 1"), ("t2", "target 2 (runner)"), ("flat_unchanged", "15:15, index unchanged")):
        p = t["pnl"][k]; L.append(f"| {lab} | {p['index_pts']:+.0f} | {p['futures']:+,.0f} | {p['option']:+,.0f} | {p['spread']:+,.0f} |")
    b = t["backtest"]
    if b.get("n", 0) >= 8:
        L.append("")
        L.append(f"- Backtest, last 60 sessions: {b['n']} signals, target 1 first {b['p_t1']:.0f}%, stop first {b['p_stop']:.0f}%, neither by 15:15 {b['p_flat']:.0f}%, target 2 reached {b['p_t2']:.0f}%; avg {b['avg_pts_book']:+.0f} pts booking at T1, {b['avg_pts_runner']:+.0f} pts running; median trigger time {b['median_entry_time']}")
        e = t["expected"]; L.append(f"- Expected P&L per lot: futures {e['futures']:+,.0f}, option {e['option']:+,.0f}, spread {e['spread']:+,.0f}")
    else:
        L.append(f"- Backtest: only {b.get('n',0)} signals in 60 sessions, too few to trust. Treat as NO TRADE unless it also lines up with the zone study.")
    return "\n".join(L)


# ----------------------------------------------------------------------------- main
def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--refresh", action="store_true"); ap.add_argument("--lot", type=int, default=LOT)
    ap.add_argument("--stop-atr", type=float, default=0.22, help="stop as a fraction of daily ATR"); ap.add_argument("--t1-atr", type=float, default=0.22); ap.add_argument("--t2-atr", type=float, default=0.60)
    ap.add_argument("--risk-inr", type=float, default=2500, help="rupees risked per stock trade, sets the quantity")
    ap.add_argument("--expiry-weekday", type=int, default=1, help="0=Mon ... 1=Tue (Nifty weekly)")
    a = ap.parse_args(argv)
    os.makedirs(OUT, exist_ok=True)

    daily = fetch_daily(INDEX, refresh=a.refresh)
    m5 = fetch(INDEX, rng="60d", interval="5m", max_age_h=1.0, refresh=a.refresh)
    vixdoc = fetch(VIX, rng="5d", interval="1d", max_age_h=1.0, refresh=a.refresh)
    iv = (vixdoc["meta"].get("regularMarketPrice") or vixdoc["rows"][-1][4]) / 100
    sess = sessions_5m(m5)
    ctx = daily_context(daily)
    o, h, l, c, v = ctx.pop("arrays")
    plan_date = dt.datetime.strptime(ctx["date"], "%Y-%m-%d").date() + dt.timedelta(days=1)
    while plan_date.weekday() >= 5: plan_date += dt.timedelta(days=1)
    expiry = next_expiry(plan_date, a.expiry_weekday)
    swings = swing_levels(h, l)
    prof = profile(sess)
    zs = zones(ctx, prof, swings, sess)
    tod = time_of_day(sess)
    stop_pts, t1_pts, t2_pts = round(ctx["atr14"] * a.stop_atr), round(ctx["atr14"] * a.t1_atr), round(ctx["atr14"] * a.t2_atr)
    # trade windows: 30-minute slots with above-average movement, excluding the opening 30 minutes of noise and the close
    mv = np.array([s["avg_move"] for s in tod[1:-1]]); good = [tod[1:-1][i]["slot"] for i in range(len(mv)) if mv[i] >= mv.mean()]
    windows = merge_slots(good) if good else "09:45-14:30"
    bt, trades = backtest(sess, stop_pts, t1_pts, t2_pts, windows)
    # nearest zones with confluence >= 2 above and below the close
    above = [z for z in zs if z["side"] == "above" and z["count"] >= 2] or [z for z in zs if z["side"] == "above"]
    below = [z for z in zs if z["side"] == "below" and z["count"] >= 2] or [z for z in zs if z["side"] == "below"]
    res_zone, sup_zone = above[0], below[-1]
    tickets = [make_ticket("call", res_zone, ctx, bt, iv, expiry, plan_date, stop_pts, t1_pts, t2_pts, windows, a.lot, "breakout"),
               make_ticket("put", sup_zone, ctx, bt, iv, expiry, plan_date, stop_pts, t1_pts, t2_pts, windows, a.lot, "breakout"),
               make_ticket("put", res_zone, ctx, bt, iv, expiry, plan_date, stop_pts, t1_pts, t2_pts, windows, a.lot, "rejection"),
               make_ticket("call", sup_zone, ctx, bt, iv, expiry, plan_date, stop_pts, t1_pts, t2_pts, windows, a.lot, "rejection")]

    # Greeks table round the money
    S = ctx["close"]; T0 = years_to(expiry, dt.datetime.combine(plan_date, dt.time(9, 15), IST))
    greeks = []
    for K in range(int(round(S / 50) * 50) - 200, int(round(S / 50) * 50) + 250, 50):
        for call in (True, False):
            g = bs(S, K, T0, RF, iv, call); greeks.append({"strike": K, "type": "CE" if call else "PE", **{k: round(g[k], 4) for k in g}})

    # stocks from nifty_quant (reuse today's data.json if fresh)
    dj = os.path.join(OUT, "data.json")
    data = json.load(open(dj)) if os.path.exists(dj) and json.load(open(dj)).get("data_through") == ctx["date"] else analyze(read_list(LIST), refresh=a.refresh, log=lambda *x: None)
    stock_tickets = []
    for s in data["stocks"]:
        if s["signal"] in ("BUY", "LEAN BUY") or (s["score"] >= 2 and s["mc"]["bootstrap"]["expected_r"] >= 0.2):
            b = s["mc"]["bootstrap"]; risk = s["close"] - s["mc"]["stop"]; qty = int(a.risk_inr // risk) if risk > 0 else 0
            try: pdh = fetch_daily(s["symbol"])["rows"][-1][2]
            except Exception: pdh = None
            rule = ("15-minute close above %.2f (prior day high); skip if it opens more than 0.5%% above it" % pdh) if pdh else "15-minute close above the prior day high"
            stock_tickets.append({"symbol": s["symbol"].replace(".NS", ""), "signal": s["signal"], "score": s["score"], "close": s["close"], "prior_day_high": pdh, "entry_rule": rule,
                                  "stop": s["mc"]["stop"], "target": s["mc"]["target"], "qty": qty, "risk_inr": round(qty * risk), "reward_inr": round(qty * (s["mc"]["target"] - s["close"])),
                                  "p_target": b["p_target_first"], "p_stop": b["p_stop_first"], "expected_r": b["expected_r"], "expected_inr": round(b["expected_r"] * qty * risk), "why": s["why"]})
    stock_tickets.sort(key=lambda t: -t["expected_r"])

    regime = ("compression" if ctx["boll_bw_pct"] < 25 else "expansion" if ctx["boll_bw_pct"] > 75 else "normal")
    plan = {"generated_at": dt.datetime.now(IST).strftime("%Y-%m-%d %H:%M IST"), "for_session": str(plan_date), "expiry": expiry.strftime("%Y-%m-%d (%a)"), "iv_vix": iv * 100,
            "context": {k: (round(v, 2) if isinstance(v, float) else v) for k, v in ctx.items()}, "regime": regime, "stop_pts": stop_pts, "t1_pts": t1_pts, "t2_pts": t2_pts,
            "zones": zs, "profile": prof, "time_of_day": tod, "trend_windows": windows, "backtest": bt, "tickets": tickets, "greeks": greeks, "stocks": stock_tickets,
            "alert_levels": {"call_trigger": res_zone["hi"], "put_trigger": sup_zone["lo"], "call_stop": tickets[0]["stop"], "put_stop": tickets[1]["stop"],
                             "call_t1": tickets[0]["t1"], "call_t2": tickets[0]["t2"], "put_t1": tickets[1]["t1"], "put_t2": tickets[1]["t2"]}}
    with open(os.path.join(OUT, "plan.json"), "w", encoding="utf-8") as fh:
        json.dump(plan, fh, indent=1, default=str)

    # ---- markdown
    L = [f"# Nifty trade plan for {plan_date:%A %d %B %Y}", "", f"Generated {plan['generated_at']} on data through {ctx['date']}. Weekly expiry {plan['expiry']}, India VIX {iv*100:.1f}%. Lot {a.lot}. Not financial advice.", ""]
    L += ["## 1. Context", "",
          f"- Close {ctx['close']:,.2f} ({ctx['ret_1d']:+.2f}%), day range {ctx['low']:,.0f}-{ctx['high']:,.0f} = {ctx['range_today']:.0f} pts ({ctx['range_vs_atr']:.2f} ATR). ATR(14) {ctx['atr14']:.0f}.",
          f"- Trend: 20-day {ctx['sma20']:,.0f}, 50-day {ctx['sma50']:,.0f}, 200-day {ctx['sma200']:,.0f}. RSI(14) {ctx['rsi14']:.1f}. MACD histogram {ctx['macd_hist']:+.0f} ({'rising' if ctx['macd_hist']>ctx['macd_hist_prev'] else 'falling'}).",
          f"- Volatility: 20-day realised {ctx['vol20']:.1f}% vs VIX {iv*100:.1f}%. Bollinger bandwidth at the {ctx['boll_bw_pct']:.0f}th percentile of the year ({regime}); %B {ctx['boll_pctb']:.2f}.",
          f"- Price action: {'NR7 (narrowest range in 7 days)' if ctx['nr7'] else 'not NR7'}, {'inside day' if ctx['inside_day'] else 'not an inside day'}. Average opening gap {ctx['gap_avg']:.0f} pts; gap filled on {ctx['gap_fill_pct']:.0f}% of days.",
          f"- 52-week {ctx['lo52']:,.0f}-{ctx['hi52']:,.0f}; close is {(ctx['close']/ctx['hi52']-1)*100:+.1f}% from the high.", ""]
    L += ["## 2. Levels (clustered zones, nearest first)", "", "| side | zone | confluence | made of |", "|---|---|---|---|"]
    for z in sorted([z for z in zs if z["side"] == "above"], key=lambda z: z["dist"])[:6]: L.append(f"| above | {z['lo']:,.0f}-{z['hi']:,.0f} | {z['count']} | {', '.join(dict.fromkeys(z['names']))} |")
    for z in sorted([z for z in zs if z["side"] == "below"], key=lambda z: -z["dist"])[:6]: L.append(f"| below | {z['lo']:,.0f}-{z['hi']:,.0f} | {z['count']} | {', '.join(dict.fromkeys(z['names']))} |")
    L += ["", f"Profile ({prof['kind']}, 20 sessions): point of control {prof['poc']:,.0f}, high-volume nodes {', '.join(f'{x:,.0f}' for x in prof['hvn'])}, value area {prof['value_lo']:,.0f}-{prof['value_hi']:,.0f}" + (f", thin zones {', '.join(f'{x:,.0f}' for x in prof['lvn'])}" if prof['lvn'] else ""), ""]
    L += ["## 3. Time of day (60 sessions)", "", "| slot | avg move | avg range | sets day high | sets day low |", "|---|---|---|---|---|"]
    for s in tod: L.append(f"| {s['slot']} | {s['avg_move']:.0f} | {s['avg_range']:.0f} | {s['p_day_high']:.0f}% | {s['p_day_low']:.0f}% |")
    L += ["", f"Trade windows (above-average movement): {windows}. Outside them, triggers are ignored.", ""]
    L += ["## 4. Backtest of the trigger rules (60 sessions, stop %d / T1 %d / T2 %d pts, flat 15:15)" % (stop_pts, t1_pts, t2_pts), "", "| rule | signals | T1 first | stop first | flat | T2 reached | avg pts (book) | avg pts (run) | total pts (book) |", "|---|---|---|---|---|---|---|---|---|"]
    for k, b in bt.items():
        if b.get("n", 0): L.append(f"| {k} | {b['n']} | {b['p_t1']:.0f}% | {b['p_stop']:.0f}% | {b['p_flat']:.0f}% | {b['p_t2']:.0f}% | {b['avg_pts_book']:+.0f} | {b['avg_pts_runner']:+.0f} | {b['sum_pts_book']:+.0f} |")
        else: L.append(f"| {k} | 0 | | | | | | | |")
    L += ["", "## 5. Tickets for the index", ""]
    for t in tickets: L += [fmt_ticket(t, a.lot), ""]
    L += ["## 6. Option Greeks at tomorrow's open (Black-Scholes, VIX as IV)", "", "| strike | type | price | delta | gamma | theta/day | vega |", "|---|---|---|---|---|---|---|"]
    for g in greeks: L.append(f"| {g['strike']:,} | {g['type']} | {g['price']:.0f} | {g['delta']:+.2f} | {g['gamma']:.5f} | {g['theta']:.1f} | {g['vega']:.1f} |")
    L += ["", "## 7. Stock tickets (delta 1, quantity sized to %.0f rupees risk)" % a.risk_inr, ""]
    if stock_tickets:
        L += ["| stock | signal | entry rule | stop | target | qty | risk INR | reward INR | P(target) | P(stop) | expected INR |", "|---|---|---|---|---|---|---|---|---|---|---|"]
        for t in stock_tickets: L.append(f"| {t['symbol']} | {t['signal']} {t['score']:+d} | {t['entry_rule']} | {t['stop']:.2f} | {t['target']:.2f} | {t['qty']} | {t['risk_inr']:,} | {t['reward_inr']:,} | {t['p_target']:.0f}% | {t['p_stop']:.0f}% | {t['expected_inr']:+,} |")
    else: L.append("No stock meets the bar today.")
    L += ["", "## Method notes", "", "Option P&L reprices the option with Black-Scholes at each exit using India VIX as implied volatility and the hours elapsed; real premiums differ with skew and the weekly IV. Backtest fills at the 15-minute close with no slippage or costs; subtract about 0.1% round trip for futures and the spread for options. 60 sessions is a small sample. Expected P&L is probability-weighted over the backtest's three outcomes."]
    with open(os.path.join(OUT, "plan.md"), "w", encoding="utf-8") as fh: fh.write("\n".join(L))
    print("\n".join(L))
    return 0


if __name__ == "__main__":
    sys.exit(main())
