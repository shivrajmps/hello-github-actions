#!/usr/bin/env python3
"""Nifty 50 quant snapshot.

Fetches two years of daily OHLC for every symbol in nifty50.txt plus the Nifty 50
index from Yahoo Finance's chart endpoint (unofficial, free, can lag), computes
return, risk, trend and momentum statistics, runs a Monte Carlo over the next
HORIZON trading days (bootstrap of the last 252 daily returns, and a zero-drift
GBM), scores every stock against explicit rules, and writes:

    nifty/out/data.json     everything, for the dashboard
    nifty/out/report.md     the readable summary
    nifty/out/dashboard.html  if nifty/dashboard.html (the template) exists

    python3 nifty/nifty_quant.py            # fetch (cached 6 h), analyze, write
    python3 nifty/nifty_quant.py --refresh  # ignore the cache

Not financial advice. The signals are the outputs of the rules written below,
nothing more. Most people who trade on signals like these lose money.
"""
import argparse
import datetime as dt
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "out")
CACHE = os.path.join(OUT, "cache")
LIST = os.path.join(HERE, "nifty50.txt")
TEMPLATE = os.path.join(HERE, "dashboard.html")
INDEX = "^NSEI"
UA = "Mozilla/5.0 (compatible; nifty-quant/0.1)"

RF = 0.065          # annual risk-free rate used for Sharpe (India, approx.)
TRADING_DAYS = 252
HORIZON = 20        # Monte Carlo horizon, trading days (about one month)
PATHS = 10000
SEED = 19
STOP_ATR = 2.0      # stop  = close - 2 ATR
TARGET_ATR = 3.0    # target = close + 3 ATR  (reward:risk 1.5)
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


# ------------------------------------------------------------------ data

def read_list(path):
    syms = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            s = line.strip()
            if s and not s.startswith("#"):
                syms.append(s)
    return syms


def fetch(symbol, rng="2y", interval="1d", max_age_h=6.0, refresh=False):
    os.makedirs(CACHE, exist_ok=True)
    fn = os.path.join(CACHE, "%s_%s_%s.json" % (symbol.replace("^", "IDX_"), rng, interval))
    if not refresh and os.path.exists(fn) and time.time() - os.path.getmtime(fn) < max_age_h * 3600:
        with open(fn, encoding="utf-8") as fh:
            return json.load(fh)
    url = "https://query2.finance.yahoo.com/v8/finance/chart/%s?range=%s&interval=%s" % (
        urllib.parse.quote(symbol), rng, interval)
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    raw = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = json.load(r)
            break
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            if attempt == 2:
                raise RuntimeError("Yahoo: %s" % e)
            time.sleep(2 * (attempt + 1))
    chart = raw.get("chart") or {}
    if chart.get("error") or not chart.get("result"):
        raise RuntimeError("Yahoo has no data for %s: %s" % (symbol, (chart.get("error") or {}).get("description", "empty")))
    r = chart["result"][0]
    q = r["indicators"]["quote"][0]
    rows = [[t, o, h, l, c, v] for t, o, h, l, c, v in
            zip(r["timestamp"], q["open"], q["high"], q["low"], q["close"], q["volume"])
            if c is not None and h is not None and l is not None and o is not None]
    meta = r.get("meta") or {}
    doc = {"symbol": symbol,
           "meta": {k: meta.get(k) for k in ("regularMarketPrice", "regularMarketTime", "exchangeName",
                                              "currency", "longName", "shortName", "exchangeTimezoneName",
                                              "regularMarketDayHigh", "regularMarketDayLow", "regularMarketOpen",
                                              "regularMarketVolume", "chartPreviousClose")},
           "rows": rows}
    with open(fn, "w", encoding="utf-8") as fh:
        json.dump(doc, fh)
    return doc


def ist_date(ts):
    return dt.datetime.fromtimestamp(int(ts), IST).date()


def fetch_daily(symbol, refresh=False):
    """Two years of daily bars, plus the latest session merged in from a short pull:
    Yahoo's long daily series can lag the current session by a day."""
    doc = fetch(symbol, refresh=refresh)
    try:
        recent = fetch(symbol, rng="5d", interval="1d", max_age_h=0.5, refresh=refresh)
    except Exception:  # noqa: BLE001 - the long series alone is fine
        return doc
    if not doc["rows"]:
        return doc
    last = ist_date(doc["rows"][-1][0])
    extra = [r for r in recent["rows"] if ist_date(r[0]) > last]
    # the long series' last bar can be partial when the two overlap on the same day: take the short pull's copy
    same = [r for r in recent["rows"] if ist_date(r[0]) == last]
    if same:
        doc["rows"][-1] = same[-1]
    if extra:
        doc = dict(doc, rows=doc["rows"] + extra, meta=recent.get("meta") or doc["meta"])
        last = ist_date(doc["rows"][-1][0])
    # Yahoo often publishes the current session only in the meta block until the next day: build its bar from there
    m = recent.get("meta") or {}
    px, ts = m.get("regularMarketPrice"), m.get("regularMarketTime")
    if px and ts and ist_date(ts) > last:
        o = m.get("regularMarketOpen") or px
        h = m.get("regularMarketDayHigh") or max(o, px)
        l = m.get("regularMarketDayLow") or min(o, px)
        v = m.get("regularMarketVolume") or 0
        doc = dict(doc, rows=doc["rows"] + [[int(ts), float(o), float(h), float(l), float(px), float(v)]], meta=m,
                   synthesized_last_bar=True)
    return doc


# ------------------------------------------------------------------ indicators

def ema(x, n):
    a = 2.0 / (n + 1)
    e = np.empty_like(x)
    e[0] = x[0]
    for i in range(1, len(x)):
        e[i] = a * x[i] + (1 - a) * e[i - 1]
    return e


def rsi(c, n=14):
    d = np.diff(c)
    up = np.where(d > 0, d, 0.0)
    dn = np.where(d < 0, -d, 0.0)
    au, ad = up[:n].mean(), dn[:n].mean()
    for i in range(n, len(d)):
        au = (au * (n - 1) + up[i]) / n
        ad = (ad * (n - 1) + dn[i]) / n
    if ad == 0:
        return 100.0
    return float(100 - 100 / (1 + au / ad))


def atr(h, l, c, n=14):
    tr = np.maximum(h[1:] - l[1:], np.maximum(np.abs(h[1:] - c[:-1]), np.abs(l[1:] - c[:-1])))
    return float(tr[-n:].mean())


def max_drawdown(c):
    peak = np.maximum.accumulate(c)
    return float((c / peak - 1).min())


def pct(x):
    return None if x is None else round(100.0 * x, 2)


# ------------------------------------------------------------------ analysis

def series(doc):
    rows = np.array(doc["rows"], dtype=float)
    t, o, h, l, c, v = rows.T
    return t.astype(np.int64), o, h, l, c, v


def log_returns_by_day(t, c):
    lr = np.diff(np.log(c))
    return dict(zip(t[1:].tolist(), lr.tolist()))


def analyze_stock(doc, idx_lr_by_day, rs):
    t, o, h, l, c, v = series(doc)
    n = len(c)
    lr = np.diff(np.log(c))
    r252 = lr[-TRADING_DAYS:]

    def ret(k):
        return float(c[-1] / c[-1 - k] - 1) if n > k else None

    def sma(k):
        return float(c[-k:].mean()) if n >= k else None

    vol20 = float(lr[-20:].std(ddof=1) * math.sqrt(TRADING_DAYS))
    vol252 = float(r252.std(ddof=1) * math.sqrt(TRADING_DAYS))
    ann = float(math.exp(r252.mean() * TRADING_DAYS) - 1) if len(r252) >= 120 else None
    sharpe = (ann - RF) / vol252 if ann is not None and vol252 > 0 else None

    # beta and correlation to the index over the common days of the last year
    mine = log_returns_by_day(t, c)
    common = sorted(set(mine) & set(idx_lr_by_day))[-TRADING_DAYS:]
    beta = corr = None
    if len(common) >= 120:
        a = np.array([mine[d] for d in common])
        b = np.array([idx_lr_by_day[d] for d in common])
        cov = np.cov(a, b, ddof=1)
        beta = float(cov[0, 1] / cov[1, 1]) if cov[1, 1] > 0 else None
        corr = float(np.corrcoef(a, b)[0, 1])

    a14 = atr(h, l, c)
    hi52 = float(c[-TRADING_DAYS:].max())
    lo52 = float(c[-TRADING_DAYS:].min())
    mh = ema(c, 12) - ema(c, 26)
    sig = ema(mh, 9)
    hist, hist_prev = float(mh[-1] - sig[-1]), float(mh[-2] - sig[-2])

    st = {
        "symbol": doc["symbol"],
        "name": doc["meta"].get("longName") or doc["meta"].get("shortName") or doc["symbol"],
        "close": float(c[-1]),
        "last_bar": dt.datetime.fromtimestamp(int(t[-1]), IST).strftime("%Y-%m-%d"),
        "bars": int(n),
        "ret_1d": pct(ret(1)), "ret_5d": pct(ret(5)), "ret_20d": pct(ret(20)),
        "ret_60d": pct(ret(60)), "ret_252d": pct(ret(TRADING_DAYS)),
        "vol_20d": pct(vol20), "vol_252d": pct(vol252),
        "ann_return": pct(ann), "sharpe": None if sharpe is None else round(sharpe, 2),
        "max_dd_252d": pct(max_drawdown(c[-TRADING_DAYS:])),
        "beta": None if beta is None else round(beta, 2),
        "corr": None if corr is None else round(corr, 2),
        "sma20": sma(20), "sma50": sma(50), "sma200": sma(200),
        "rsi14": round(rsi(c), 1),
        "macd_hist": hist, "macd_hist_prev": hist_prev,
        "atr14": a14, "atr_pct": pct(a14 / c[-1]),
        "hi52": hi52, "lo52": lo52,
        "from_hi52": pct(c[-1] / hi52 - 1), "from_lo52": pct(c[-1] / lo52 - 1),
        "avg_volume_20d": float(v[-20:].mean()),
        "spark": [round(float(x), 2) for x in c[-60:]],
    }
    st["mc"] = monte_carlo(c, lr, a14, rs)
    return st


def monte_carlo(c, lr, a14, rs):
    s0 = float(c[-1])
    r = lr[-TRADING_DAYS:]
    stop = s0 - STOP_ATR * a14
    target = s0 + TARGET_ATR * a14
    risk = s0 - stop

    idx = rs.integers(0, len(r), size=(PATHS, HORIZON))
    boot = s0 * np.exp(np.cumsum(r[idx], axis=1))
    sig = r.std(ddof=1)
    z = rs.standard_normal((PATHS, HORIZON))
    gbm = s0 * np.exp(np.cumsum(-0.5 * sig ** 2 + sig * z, axis=1))

    def summarize(paths):
        end = paths[:, -1]
        rel = end / s0 - 1
        ht, hs = paths >= target, paths <= stop
        ft = np.where(ht.any(1), ht.argmax(1), HORIZON + 1)
        fs = np.where(hs.any(1), hs.argmax(1), HORIZON + 1)
        tf, sf = ft < fs, fs < ft
        neither = ~(tf | sf)
        r_out = np.where(tf, TARGET_ATR / STOP_ATR, np.where(sf, -1.0, (end - s0) / risk))
        q5 = float(np.percentile(rel, 5))
        return {
            "p_up": pct(float((end > s0).mean())),
            "median_pct": pct(float(np.median(rel))),
            "p5_pct": pct(float(np.percentile(rel, 5))),
            "p95_pct": pct(float(np.percentile(rel, 95))),
            "var95_pct": pct(q5),
            "es95_pct": pct(float(rel[rel <= q5].mean())),
            "p_target_first": pct(float(tf.mean())),
            "p_stop_first": pct(float(sf.mean())),
            "p_neither": pct(float(neither.mean())),
            "expected_r": round(float(r_out.mean()), 3),
            "end_hist": np.histogram(rel, bins=np.linspace(-0.3, 0.3, 31))[0].tolist(),
        }

    return {"horizon_days": HORIZON, "paths": PATHS, "seed": SEED,
            "entry": s0, "stop": round(stop, 2), "target": round(target, 2),
            "risk_per_share": round(risk, 2), "reward_risk": TARGET_ATR / STOP_ATR,
            "bootstrap": summarize(boot), "gbm": summarize(gbm)}


def score(st, mom_rank):
    s, why = 0, []
    if st["sma50"] and st["sma200"]:
        if st["close"] > st["sma50"] > st["sma200"]:
            s += 1; why.append("uptrend: close above the 50-day average, which is above the 200-day")
        elif st["close"] < st["sma50"] < st["sma200"]:
            s -= 1; why.append("downtrend: close below the 50-day average, which is below the 200-day")
    if mom_rank is not None:
        if mom_rank >= 0.8:
            s += 1; why.append("60-day return in the top fifth of the Nifty 50")
        elif mom_rank <= 0.2:
            s -= 1; why.append("60-day return in the bottom fifth of the Nifty 50")
    if st["rsi14"] < 30:
        s += 1; why.append("RSI(14) under 30: oversold, mean-reversion long")
    elif st["rsi14"] > 70:
        s -= 1; why.append("RSI(14) over 70: overbought")
    if st["macd_hist"] > 0:
        s += 1; why.append("MACD above its signal line" + (" (just crossed)" if st["macd_hist_prev"] <= 0 else ""))
    else:
        s -= 1; why.append("MACD below its signal line" + (" (just crossed)" if st["macd_hist_prev"] >= 0 else ""))
    label = ("BUY" if s >= 3 else "LEAN BUY" if s >= 1 else "SELL" if s <= -3 else "LEAN SELL" if s <= -1 else "NEUTRAL")
    mc = st["mc"]["bootstrap"]
    odds_ok = mc["p_target_first"] > mc["p_stop_first"]
    if label in ("BUY", "LEAN BUY") and not odds_ok:
        label = "WATCH"
        why.append("rules lean long but the Monte Carlo puts the stop ahead of the target: not confirmed")
    return s, label, why


def analyze(symbols, refresh=False, log=print):
    rs = np.random.default_rng(SEED)
    idx_doc = fetch_daily(INDEX, refresh=refresh)
    it, io_, ih, il, ic, iv = series(idx_doc)
    idx_lr = log_returns_by_day(it, ic)

    stocks, failed = [], []
    for i, sym in enumerate(symbols, 1):
        try:
            doc = fetch_daily(sym, refresh=refresh)
            if len(doc["rows"]) < 260:
                raise RuntimeError("only %d daily bars" % len(doc["rows"]))
            stocks.append(analyze_stock(doc, idx_lr, rs))
            log("  %2d/%d  %-16s %10.2f" % (i, len(symbols), sym, stocks[-1]["close"]))
        except Exception as e:  # noqa: BLE001 - report and continue
            failed.append({"symbol": sym, "error": str(e)})
            log("  %2d/%d  %-16s FAILED: %s" % (i, len(symbols), sym, e))
        time.sleep(0.25)

    # cross-sectional momentum rank, then scores
    m = [s["ret_60d"] for s in stocks]
    order = sorted(range(len(stocks)), key=lambda k: (m[k] is None, m[k]))
    for rank, k in enumerate(order):
        stocks[k]["mom_rank"] = round(rank / max(1, len(stocks) - 1), 3) if m[k] is not None else None
    for s in stocks:
        s["score"], s["signal"], s["why"] = score(s, s["mom_rank"])

    # the index itself
    idx_st = analyze_stock(idx_doc, idx_lr, rs)
    idx_st["name"] = "Nifty 50"
    idx_st["score"], idx_st["signal"], idx_st["why"] = score(idx_st, None)

    # breadth and average pairwise correlation over the last year
    above50 = sum(1 for s in stocks if s["sma50"] and s["close"] > s["sma50"])
    above200 = sum(1 for s in stocks if s["sma200"] and s["close"] > s["sma200"])
    avg_corr = None
    try:
        days = None
        mats = []
        for s in stocks:
            d = fetch_daily(s["symbol"])  # cached
            t, o, h, l, c, v = series(d)
            byday = log_returns_by_day(t, c)
            days = set(byday) if days is None else days & set(byday)
            mats.append(byday)
        days = sorted(days)[-TRADING_DAYS:]
        M = np.array([[bd[d] for d in days] for bd in mats])
        C = np.corrcoef(M)
        iu = np.triu_indices(len(stocks), 1)
        avg_corr = round(float(C[iu].mean()), 3)
    except Exception:  # noqa: BLE001
        pass

    # intraday curve of the index for the header (last session, 5-minute)
    intraday = []
    try:
        d5 = fetch(INDEX, rng="1d", interval="5m", max_age_h=0.5, refresh=refresh)
        intraday = [[int(r[0]), round(float(r[4]), 2)] for r in d5["rows"]]
    except Exception:  # noqa: BLE001
        pass

    now = dt.datetime.now(IST)
    return {
        "generated_at": now.strftime("%Y-%m-%d %H:%M IST"),
        "data_through": idx_st["last_bar"],
        "source": "Yahoo Finance chart endpoint (unofficial, free, delayed or lagging; check against your broker)",
        "assumptions": {"risk_free": RF, "horizon_days": HORIZON, "paths": PATHS, "seed": SEED,
                        "stop_atr": STOP_ATR, "target_atr": TARGET_ATR, "lookback_days": TRADING_DAYS},
        "index": idx_st,
        "intraday": intraday,
        "breadth": {"count": len(stocks), "above_sma50": above50, "above_sma200": above200,
                    "avg_pairwise_corr_252d": avg_corr,
                    "signals": {k: sum(1 for s in stocks if s["signal"] == k)
                                for k in ("BUY", "LEAN BUY", "WATCH", "NEUTRAL", "LEAN SELL", "SELL")}},
        "stocks": sorted(stocks, key=lambda s: (-s["score"], -(s["mc"]["bootstrap"]["expected_r"]))),
        "failed": failed,
    }


# ------------------------------------------------------------------ output

def write_report(data, path):
    L = []
    ix, b = data["index"], data["index"]["mc"]["bootstrap"]
    L.append("# Nifty 50 quant snapshot\n")
    L.append("Generated %s. Daily bars through %s. %s\n" % (data["generated_at"], data["data_through"], data["source"]))
    L.append("## Nifty 50 index\n")
    L.append("| close | 1d | 20d | 60d | 1y | vol 20d | vol 1y | RSI | max DD 1y |")
    L.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    L.append("| %.2f | %s%% | %s%% | %s%% | %s%% | %s%% | %s%% | %s | %s%% |" % (
        ix["close"], ix["ret_1d"], ix["ret_20d"], ix["ret_60d"], ix["ret_252d"], ix["vol_20d"], ix["vol_252d"], ix["rsi14"], ix["max_dd_252d"]))
    L.append("\nMonte Carlo, %d paths, %d trading days, bootstrap of the last year's daily returns:\n" % (data["assumptions"]["paths"], data["assumptions"]["horizon_days"]))
    L.append("- P(higher in %d days): %s%%. Median %s%%. 5th to 95th percentile: %s%% to %s%%." % (HORIZON, b["p_up"], b["median_pct"], b["p5_pct"], b["p95_pct"]))
    L.append("- 95%% VaR over the horizon: %s%%. Expected shortfall beyond it: %s%%." % (b["var95_pct"], b["es95_pct"]))
    g = data["index"]["mc"]["gbm"]
    L.append("- Zero-drift GBM check: P(up) %s%%, VaR %s%%. The gap to the bootstrap is the past year's drift, which may not persist.\n" % (g["p_up"], g["var95_pct"]))
    br = data["breadth"]
    L.append("## Breadth\n")
    L.append("%d of %d above the 50-day average, %d above the 200-day. Average pairwise correlation over the last year: %s.\n" % (
        br["above_sma50"], br["count"], br["above_sma200"], br["avg_pairwise_corr_252d"]))
    L.append("Signals: " + ", ".join("%s %d" % (k, v) for k, v in br["signals"].items()) + "\n")
    L.append("## Every stock, by score\n")
    L.append("Entry = last close. Stop = close - %.0f ATR. Target = close + %.0f ATR (reward:risk %.1f). Odds from the bootstrap Monte Carlo over %d days.\n" % (STOP_ATR, TARGET_ATR, TARGET_ATR / STOP_ATR, HORIZON))
    L.append("| symbol | signal | score | close | stop | target | P(target first) | P(stop first) | E[R] | 60d | RSI | vol 1y | beta |")
    L.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for s in data["stocks"]:
        m = s["mc"]
        L.append("| %s | %s | %+d | %.2f | %.2f | %.2f | %s%% | %s%% | %+.2f | %s%% | %s | %s%% | %s |" % (
            s["symbol"].replace(".NS", ""), s["signal"], s["score"], s["close"], m["stop"], m["target"],
            m["bootstrap"]["p_target_first"], m["bootstrap"]["p_stop_first"], m["bootstrap"]["expected_r"],
            s["ret_60d"], s["rsi14"], s["vol_252d"], s["beta"]))
    L.append("\n## Why each signal\n")
    for s in data["stocks"]:
        L.append("- **%s** %s (%+d): %s" % (s["symbol"].replace(".NS", ""), s["signal"], s["score"], "; ".join(s["why"])))
    if data["failed"]:
        L.append("\n## Symbols that failed\n")
        for f in data["failed"]:
            L.append("- %s: %s" % (f["symbol"], f["error"]))
    L.append("\nNot financial advice. These are rule outputs on free, delayed data. Most people who trade signals like these lose money after costs.\n")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(L))


def write_csvs(data, outdir):
    """Flat CSVs for a dashboard: one row per stock, one for the index, histogram bins, closes."""
    import csv
    def row(s):
        m, b, g = s["mc"], s["mc"]["bootstrap"], s["mc"]["gbm"]
        return {
            "symbol": s["symbol"].replace(".NS", "").replace("^NSEI", "NIFTY50"), "name": s["name"],
            "signal": s.get("signal"), "score": s.get("score"), "why": "; ".join(s.get("why", [])),
            "close": round(s["close"], 2), "last_bar": s["last_bar"],
            "ret_1d_pct": s["ret_1d"], "ret_5d_pct": s["ret_5d"], "ret_20d_pct": s["ret_20d"],
            "ret_60d_pct": s["ret_60d"], "ret_252d_pct": s["ret_252d"],
            "vol_20d_pct": s["vol_20d"], "vol_252d_pct": s["vol_252d"], "ann_return_pct": s["ann_return"],
            "sharpe": s["sharpe"], "max_dd_252d_pct": s["max_dd_252d"], "beta": s["beta"], "corr": s["corr"],
            "sma20": None if s["sma20"] is None else round(s["sma20"], 2),
            "sma50": None if s["sma50"] is None else round(s["sma50"], 2),
            "sma200": None if s["sma200"] is None else round(s["sma200"], 2),
            "rsi14": s["rsi14"], "macd_hist": round(s["macd_hist"], 3), "atr14": round(s["atr14"], 2), "atr_pct": s["atr_pct"],
            "hi52": round(s["hi52"], 2), "lo52": round(s["lo52"], 2), "from_hi52_pct": s["from_hi52"], "from_lo52_pct": s["from_lo52"],
            "avg_volume_20d": round(s["avg_volume_20d"]), "mom_rank": s.get("mom_rank"),
            "entry": round(m["entry"], 2), "stop": m["stop"], "target": m["target"], "risk_per_share": m["risk_per_share"], "reward_risk": m["reward_risk"],
            "mc_horizon_days": m["horizon_days"], "mc_paths": m["paths"],
            "boot_p_up_pct": b["p_up"], "boot_median_pct": b["median_pct"], "boot_p5_pct": b["p5_pct"], "boot_p95_pct": b["p95_pct"],
            "boot_var95_pct": b["var95_pct"], "boot_es95_pct": b["es95_pct"],
            "boot_p_target_first_pct": b["p_target_first"], "boot_p_stop_first_pct": b["p_stop_first"], "boot_p_neither_pct": b["p_neither"],
            "boot_expected_r": b["expected_r"],
            "gbm_p_up_pct": g["p_up"], "gbm_var95_pct": g["var95_pct"], "gbm_p_target_first_pct": g["p_target_first"],
            "gbm_p_stop_first_pct": g["p_stop_first"], "gbm_expected_r": g["expected_r"],
        }
    rows = [row(s) for s in data["stocks"]]
    with open(os.path.join(outdir, "stocks.csv"), "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys())); w.writeheader(); w.writerows(rows)
    ix = row(data["index"])
    ix.update({"generated_at": data["generated_at"], "data_through": data["data_through"], "source": data["source"],
               "stocks_loaded": data["breadth"]["count"], "above_sma50": data["breadth"]["above_sma50"],
               "above_sma200": data["breadth"]["above_sma200"], "avg_pairwise_corr_252d": data["breadth"]["avg_pairwise_corr_252d"],
               "risk_free_pct": round(100 * RF, 2), "failed_symbols": "; ".join(f["symbol"] for f in data["failed"])})
    for k, v in data["breadth"]["signals"].items():
        ix["count_" + k.lower().replace(" ", "_")] = v
    with open(os.path.join(outdir, "index.csv"), "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(ix.keys())); w.writeheader(); w.writerow(ix)
    edges = np.linspace(-0.3, 0.3, 31)
    with open(os.path.join(outdir, "mc_hist.csv"), "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh); w.writerow(["bin_from_pct", "bin_to_pct", "bin_mid_pct", "bootstrap_paths", "gbm_paths"])
        for i in range(30):
            w.writerow([round(100 * edges[i], 1), round(100 * edges[i + 1], 1), round(100 * (edges[i] + edges[i + 1]) / 2, 1),
                        data["index"]["mc"]["bootstrap"]["end_hist"][i], data["index"]["mc"]["gbm"]["end_hist"][i]])
    idx_doc = fetch_daily(INDEX)
    t, o, h, l, c, v = series(idx_doc)
    with open(os.path.join(outdir, "index_daily.csv"), "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh); w.writerow(["date", "open", "high", "low", "close", "sma50", "sma200"])
        for i in range(len(c)):
            w.writerow([dt.datetime.fromtimestamp(int(t[i]), IST).strftime("%Y-%m-%d"), round(o[i], 2), round(h[i], 2), round(l[i], 2), round(c[i], 2),
                        round(float(c[i - 49:i + 1].mean()), 2) if i >= 49 else "", round(float(c[i - 199:i + 1].mean()), 2) if i >= 199 else ""])
    with open(os.path.join(outdir, "intraday.csv"), "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh); w.writerow(["time_ist", "close"])
        for ts, px in data["intraday"]:
            w.writerow([dt.datetime.fromtimestamp(ts, IST).strftime("%Y-%m-%d %H:%M"), px])


def write_html(data, template, path):
    with open(template, encoding="utf-8") as fh:
        html = fh.read()
    blob = json.dumps(data, separators=(",", ":")).replace("</", "<\\/")
    if "/*__DATA__*/" not in html:
        raise RuntimeError("template has no /*__DATA__*/ marker")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(html.replace("/*__DATA__*/", "window.NIFTY_DATA = %s;" % blob))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--refresh", action="store_true", help="ignore the 6-hour cache")
    ap.add_argument("--list", default=LIST, help="symbols file (default nifty/nifty50.txt)")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args(argv)
    log = (lambda *x: None) if a.quiet else print
    os.makedirs(OUT, exist_ok=True)
    symbols = read_list(a.list)
    log("Fetching %d symbols + %s from Yahoo Finance..." % (len(symbols), INDEX))
    data = analyze(symbols, refresh=a.refresh, log=log)
    with open(os.path.join(OUT, "data.json"), "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1)
    write_report(data, os.path.join(OUT, "report.md"))
    write_csvs(data, OUT)
    if os.path.exists(TEMPLATE):
        write_html(data, TEMPLATE, os.path.join(OUT, "dashboard.html"))
        log("Wrote out/data.json, out/report.md, CSVs, out/dashboard.html")
    else:
        log("Wrote out/data.json, out/report.md and the CSVs (stocks, index, mc_hist, index_daily, intraday)")
    if data["failed"]:
        log("%d symbol(s) failed; see report.md" % len(data["failed"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
