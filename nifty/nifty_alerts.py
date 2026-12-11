#!/usr/bin/env python3
"""Nifty price alerts on free delayed Yahoo data.

Polls the 1-minute chart for a symbol during NSE hours (09:15-15:30 IST) and
prints ONE line per alert to stdout, each firing once:

  --above  L   price trades at or above L  (touch)
  --below  L   price trades at or below L  (touch)
  --close-above L   a completed 15-minute bar closes above L
  --close-below L   a completed 15-minute bar closes below L
  --flat-by HH:MM   reminder at that IST time

Example (today's Nifty plan):
  python3 nifty/nifty_alerts.py --above 26150 --below 25710 \
      --close-above 26155 --close-below 25874 --close-below 25440 --flat-by 15:15

Only price action after the script starts counts, so a watch armed mid-session
does not fire on the morning's bars. Each stdout line is self-contained, so the script works under any watcher
(Claude Code's Monitor, a terminal with the bell, cron + mail). Pass --bell to
ring the terminal on every alert. Ctrl-C stops it. Not financial advice; the
feed is delayed by a minute or more, so check levels against your broker.
"""
import argparse, datetime as dt, json, sys, time, urllib.parse, urllib.request

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
OPEN, CLOSE = dt.time(9, 15), dt.time(15, 30)
UA = {"User-Agent": "Mozilla/5.0"}


def fetch(symbol):
    url = f"https://query2.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?range=1d&interval=1m"
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=20) as r:
        res = json.load(r)["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    bars = [(dt.datetime.fromtimestamp(t, IST), o, h, l, c) for t, o, h, l, c in
            zip(res.get("timestamp", []), q["open"], q["high"], q["low"], q["close"]) if c is not None]
    m = res["meta"]
    return m.get("regularMarketPrice"), dt.datetime.fromtimestamp(m["regularMarketTime"], IST), m.get("chartPreviousClose"), bars


def fifteen_min_closes(bars, now):
    """Closes of completed 15-minute buckets (09:15-09:30, 09:30-09:45, ...) as {bucket_end: close}."""
    out = {}
    for t, o, h, l, c in bars:
        if t.date() != now.date():
            continue
        mins = (t.hour * 60 + t.minute) - (9 * 60 + 15)
        if mins < 0:
            continue
        end = t.replace(hour=9, minute=15, second=0, microsecond=0) + dt.timedelta(minutes=15 * (mins // 15 + 1))
        out[end] = c  # last bar in the bucket wins
    # a bucket is complete once the clock is past its end plus one minute of feed lag
    return {e: c for e, c in out.items() if now >= e + dt.timedelta(minutes=1)}


def fmt(x):
    return f"{x:,.2f}"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--symbol", default="^NSEI")
    ap.add_argument("--above", type=float, action="append", default=[])
    ap.add_argument("--below", type=float, action="append", default=[])
    ap.add_argument("--close-above", type=float, action="append", default=[])
    ap.add_argument("--close-below", type=float, action="append", default=[])
    ap.add_argument("--flat-by", default=None, help="HH:MM IST reminder")
    ap.add_argument("--windows", default=None, help="only count 15m closes whose bar ends inside these IST windows, e.g. '09:45-10:45,13:15-13:45'")
    ap.add_argument("--interval", type=int, default=60, help="seconds between polls (default 60)")
    ap.add_argument("--bell", action="store_true")
    ap.add_argument("--once", action="store_true", help="poll once and exit (for testing)")
    a = ap.parse_args(argv)

    fired = set()
    errors = 0
    armed_at = dt.datetime.now(IST)  # only price action from here on counts
    flat_by = dt.datetime.strptime(a.flat_by, "%H:%M").time() if a.flat_by else None
    wins = None
    if a.windows:
        wins = [tuple(dt.datetime.strptime(x.strip(), "%H:%M").time() for x in w.split("-")) for w in a.windows.split(",")]
    in_window = lambda end: (not wins) or any(w0 < end.time() <= w1 for w0, w1 in wins)
    name = a.symbol.replace("^NSEI", "NIFTY").replace("^NSEBANK", "BANKNIFTY").replace(".NS", "")

    def say(msg):
        print(("\a" if a.bell else "") + msg, flush=True)

    say(f"ARMED {name}: touch above {[fmt(x) for x in a.above]} below {[fmt(x) for x in a.below]} | 15m close above {[fmt(x) for x in a.close_above]} below {[fmt(x) for x in a.close_below]} | flat-by {a.flat_by} | windows {a.windows or 'all'}")

    while True:
        now = dt.datetime.now(IST)
        if now.time() > CLOSE and not a.once:
            say(f"CLOSED {now:%H:%M} IST: market shut, alerts done ({len(fired)} fired)")
            return 0
        if now.time() < OPEN and not a.once:
            time.sleep(min(a.interval, 60)); continue
        try:
            last, at, prev, bars = fetch(a.symbol)
            errors = 0
        except Exception as e:  # transient feed trouble should not kill the watch
            errors += 1
            if errors in (5, 20):
                say(f"FEED {now:%H:%M} IST: {errors} consecutive fetch failures ({str(e)[:80]})")
            time.sleep(a.interval); continue
        if last is None or at.date() != now.date():
            time.sleep(a.interval); continue
        today = [b for b in bars if b[0].date() == now.date()]
        since = [b for b in today if b[0] >= armed_at - dt.timedelta(minutes=1)] or today[-1:]
        hi = max((b[2] for b in since), default=last); lo = min((b[3] for b in since), default=last)
        chg = (last / prev - 1) * 100 if prev else 0.0
        dhi = max((b[2] for b in today), default=last); dlo = min((b[3] for b in today), default=last)
        tag = f"{name} {fmt(last)} ({chg:+.2f}%) H {fmt(dhi)} L {fmt(dlo)} @ {at:%H:%M} IST"

        for L in a.above:
            if ("above", L) not in fired and hi >= L:
                fired.add(("above", L)); say(f"ALERT touch ABOVE {fmt(L)} | {tag}")
        for L in a.below:
            if ("below", L) not in fired and lo <= L:
                fired.add(("below", L)); say(f"ALERT touch BELOW {fmt(L)} | {tag}")
        closes = {e: c for e, c in fifteen_min_closes(bars, now).items() if e >= armed_at and in_window(e)}
        for end, c in sorted(closes.items()):
            for L in a.close_above:
                if ("cabove", L) not in fired and c > L:
                    fired.add(("cabove", L)); say(f"ALERT 15m CLOSE ABOVE {fmt(L)}: bar ending {end:%H:%M} closed {fmt(c)} | {tag}")
            for L in a.close_below:
                if ("cbelow", L) not in fired and c < L:
                    fired.add(("cbelow", L)); say(f"ALERT 15m CLOSE BELOW {fmt(L)}: bar ending {end:%H:%M} closed {fmt(c)} | {tag}")
        if flat_by and "flat" not in fired and now.time() >= flat_by:
            fired.add("flat"); say(f"ALERT FLAT-BY {a.flat_by} IST reached | {tag}")
        if a.once:
            say(f"STATUS {tag} | 15m closes: " + ", ".join(f"{e:%H:%M}={fmt(c)}" for e, c in sorted(closes.items())))
            return 0
        time.sleep(a.interval)


if __name__ == "__main__":
    sys.exit(main())
