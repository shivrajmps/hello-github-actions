# Nifty 50 quant snapshot

`nifty_quant.py` pulls two years of daily bars for every symbol in `nifty50.txt`
plus the Nifty 50 index from Yahoo Finance's free chart endpoint, then writes a
report and the flat CSVs behind the **Nifty 50 Quant Desk** dashboard.

```bash
python3 nifty/nifty_quant.py            # fetch (cached 6 h), analyse, write nifty/out/
python3 nifty/nifty_quant.py --refresh  # ignore the cache
```

Needs Python 3.8+ and numpy. Nothing else. Outputs land in `nifty/out/`, which is
gitignored:

| file | what |
| --- | --- |
| `report.md` | the readable summary: index stats, Monte Carlo, breadth, every stock by score, why each signal |
| `data.json` | everything, nested |
| `stocks.csv` | one row per constituent: returns, volatility, Sharpe, drawdown, beta, RSI, MACD, ATR, entry/stop/target, Monte Carlo odds, signal and the rule text behind it |
| `index.csv` | one row for the Nifty 50 plus breadth, signal counts and run metadata |
| `mc_hist.csv` | 30 bins of simulated 20-day index returns, bootstrap and zero-drift |
| `index_daily.csv` | two years of index OHLC with 50- and 200-day averages |
| `intraday.csv` | the last session's 5-minute index closes |

## What it computes

- **Returns and risk**: 1d/5d/20d/60d/1y returns, 20d and 1y annualised volatility,
  annualised return, Sharpe (6.5 % risk-free), 1y max drawdown, beta and correlation
  to the index, 52-week range, ATR(14).
- **Trend and momentum**: SMA 20/50/200, RSI(14), MACD(12, 26, 9), cross-sectional
  60-day momentum rank.
- **Monte Carlo**: 10,000 paths of 20 trading days per stock (seed 19). Bootstrap
  draws from the stock's own last 252 daily log returns; the zero-drift GBM uses the
  same volatility with no trend. Reports P(up), median, 5th/95th percentiles, 95 % VaR
  and expected shortfall, and P(target first) / P(stop first) / E[R] for a long at the
  close with stop 2 ATR below and target 3 ATR above.
- **Signals**: trend (+1/-1), momentum top or bottom fifth (+1/-1), RSI under 30 or
  over 70 (+1/-1), MACD above or below signal (+1/-1). BUY at +3, SELL at -3, LEAN at
  +-1 or +-2. A long signal the Monte Carlo does not confirm becomes WATCH.

## The dashboard

`dashboard/index.html` is the page of the Claude **Data** artifact. It reads the
CSVs above as attached sources, so refreshing it is: run the script, upload the
new CSVs to the artifact's sources, and the charts, lists and table redraw. The
page itself does not change between runs.

## Caveats

- Yahoo's chart endpoint is unofficial, delayed and can lag a day. The script
  builds the current session's bar from Yahoo's quote block when the daily series
  lacks it; that bar's open is then the close.
- The constituent list is kept by hand and lags NSE's March/September reshuffles.
  Tata Motors appears as TMPV and TMCV after the 2025 demerger.
- Levels are checked on daily closes, so an intraday touch of a stop is not counted.
- Not financial advice. The signals are rule outputs on free data. Two independent
  backtests of a comparable breakout rule on US stocks lost money after costs.

## Price alerts

`nifty_alerts.py` polls the Yahoo 1-minute chart during NSE hours and prints one
line per alert, each firing once: touch levels (`--above`, `--below`), completed
15-minute closes (`--close-above`, `--close-below`) and a `--flat-by HH:MM`
reminder. Run it in a terminal with `--bell`, or under any watcher that reads
stdout. Example for a range-under-double-top day:

```
python3 nifty/nifty_alerts.py --above 26150 --below 25710 \
    --close-above 26155 --close-below 25874 --close-below 25440 --flat-by 15:15 --bell
```

The feed lags by a minute or more. Confirm every level on your broker's terminal
before acting.

## Option tickets

`option_ticket.py` turns index levels into an option trade ticket with rupee
P&L per lot: stop, each target, the time-stop cost, max loss, and expected P&L
for a given hit rate. Premium change is delta x index move minus theta for the
hold, so it is an estimate, not a quote.

```
python3 nifty/option_ticket.py --side put --entry 25826 --stop 25900 \
    --target 25750 --target 25620 --hold-min 110 --p-target 0.5
```

## Trade plan (all studies, one ticket per setup)

`trade_plan.py` runs the full study set on Yahoo daily, 5-minute (60 sessions) and
India VIX data and writes `out/plan.md` and `out/plan.json`:

1. Daily context: trend, RSI, MACD, ATR, realised vol, Bollinger squeeze, NR7, inside
   day, gap statistics.
2. Levels: prior day and week high/low, pivots, daily swing points, a 20-session
   profile (volume, or time-at-price for the index), round numbers, clustered into
   zones with a confluence count.
3. Time of day: average move and range per 30-minute slot, and how often each slot
   sets the day's high or low. Slots with above-average movement become the only
   windows in which triggers count.
4. Backtest of the four trigger rules (breakout above/below the prior day's range on a
   15-minute close, and rejection fades) over the last 60 sessions with the plan's own
   stop, two targets and the 15:15 time exit.
5. Black-Scholes Greeks for strikes round the money, India VIX as implied volatility,
   and a repricing of the chosen option, a debit spread and futures at every exit.
6. Stock tickets from `nifty_quant.py` with quantity sized to a fixed rupee risk.

Each index ticket shows trigger bar, entry, stop, targets, trade windows, time stop,
rupee P&L per lot at every exit and the expected P&L from the backtest hit rates. A
ticket with negative expected P&L is printed as NO TRADE. Run it after the close:

```
python3 nifty/trade_plan.py --refresh            # lot 75, risk 2,500 INR per stock trade
python3 nifty/trade_plan.py --lot 75 --risk-inr 5000 --stop-atr 0.22 --t1-atr 0.22 --t2-atr 0.6
```
