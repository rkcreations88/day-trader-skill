---
name: trader-scanner
description: >-
  NSE Chart Scanner. Scans Indian equity charts on NSE for setups (opening-range
  breakouts, flags, oversold bounces) and prints the morning Market Pulse (Nifty
  50, Bank Nifty, India VIX volatility regime). Builds the NSE EQ-series equity
  list from nsearchives.nseindia.com (EQUITY_L.csv, Nifty 50 or Nifty 500), runs
  a pre-market scan of daily closes and an intraday opening-range breakout scan
  on 5-minute bars (09:15-15:30 IST), then writes trader/watchlist.json for
  trader-news and trader-entry. Free Yahoo .NS data, bar by bar. Use when the
  user says "scan NSE", "scan the market", "find me setups", "what is breaking
  out", "opening range breakouts", "scan for bull flags", "oversold stocks",
  "pre-market scan", "market pulse", "check India VIX", "build my watchlist",
  or at the start of an NSE trading day before /trader-news.
argument-hint: "[universe | pulse | daily | orb] [--at HH:MM]"
---

# trader-scanner

The Chart Scanner is the first step of an NSE day trade. It reads free charts
across NSE equities and lists the ones that match a rule, plus checks the
morning Market Pulse (Nifty 50, Bank Nifty and India VIX). That is all it
does. A scan is a list of charts that match a rule, not a list of stocks to
buy, and a setup on a chart is not a prediction. Most people who day trade
lose money; the scanner does not change that.

`${CLAUDE_SKILL_DIR}` below is this skill's folder (where this SKILL.md lives).

```bash
python3 "${CLAUDE_SKILL_DIR}/scan.py" universe                          # NSE EQUITY_L.csv -> trader/universe.txt
python3 "${CLAUDE_SKILL_DIR}/scan.py" universe --index nifty500         # or --index nifty50
python3 "${CLAUDE_SKILL_DIR}/scan.py" pulse                             # Nifty 50, Bank Nifty, India VIX regime
python3 "${CLAUDE_SKILL_DIR}/scan.py" daily                             # before 09:15 IST -> trader/watchlist.json
python3 "${CLAUDE_SKILL_DIR}/scan.py" daily --symbols RELIANCE,TCS,INFY # or --watchlist FILE, --limit 200
python3 "${CLAUDE_SKILL_DIR}/scan.py" orb                               # after 09:35 IST -> trader/watchlist.json
python3 "${CLAUDE_SKILL_DIR}/scan.py" orb --at 10:00                    # cut the clock at 10:00 AM IST
python3 "${CLAUDE_SKILL_DIR}/scan.py" orb --watchlist trader/watchlist.json --json
```

Flags: `--min-price 20` (INR) and `--min-volume` (daily 500,000, orb 0),
`--or-minutes 15`, `--max-confirm 200` (orb stage 2),
`--now "2026-12-11 10:00"` (IST) to pin the clock, `--offline PATH` to read
saved files, `--no-write`, `--show N`, `--json`. Exit code 0 when the scan
found something, 1 when it found nothing or could not run (the reason is one
plain line).

## What it reads and writes

| file | what |
| --- | --- |
| `trader/universe.txt` | written by `universe`: one `SYMBOL\|Name` a line, read by `daily` and `orb` |
| `trader/watchlist.json` | written by `daily` and `orb`: `mode`, `exchange` (`NSE`), `as_of`, `universe`, `scanned`, `failed`, `hits[]`. trader-news and trader-entry read `hits[].symbol` |
| `trader/config.json` | read by `orb`: `no_entries_after` (default 15:00 IST) |

## The universe

`universe` downloads `EQUITY_L.csv` from `nsearchives.nseindia.com/content/equities/`
(or `ind_nifty50list.csv` / `ind_nifty500list.csv` with `--index nifty50` /
`--index nifty500`) and keeps active NSE cash equities:

1. Series is `EQ` (drops T2T `BE`, `BZ`, SME `SM`/`ST`, illiquid and warrant series).
2. Valid NSE symbol (`RELIANCE`, `HDFCBANK`, `M&M`, `BAJAJ-AUTO`).
3. Drops ETFs, InvITs, REITs, liquid/gold/silver bees and debt instruments by name.

Canonical bare NSE symbols are stored everywhere (`RELIANCE`, not
`RELIANCE.NS`). The `.NS` suffix is appended (and URL-encoded for symbols
like `M&M`) only when calling Yahoo Finance.

## Market Pulse (`pulse`)

Before scanning individual charts, run `scan.py pulse` to check the NSE
regime via Yahoo Finance:

- **Nifty 50 (`^NSEI`)** and **Bank Nifty (`^NSEBANK`)**: level and 1-day % move.
- **India VIX (`^INDIAVIX`)**: volatility regime (`low` under 13, `normal`
  13-20, `elevated` 20-25 where wider stops are needed, `high` at or above 25).

## The daily scan (before 09:15 IST)

Yahoo's spark endpoint returns closes for 20 symbols a request. Liquidity
comes from the spark meta: last price at least `--min-price` (₹20) and last
session's volume at least `--min-volume` (500,000). Run it before the 09:15
IST open or after the 15:30 IST close: during the session today's daily bar
is left out until 15:30 IST.

| setup | the rule on closes |
| --- | --- |
| `breakout_20d` | the last close is above every close of the 20 sessions before it |
| `bull_flag` | up more than 10 % over the 10 sessions before the last 5, then the last 5 closes inside a 5 % range |
| `reclaim_ma20` | the close before was under its 20-day average, the last close is above it |
| `oversold` | RSI 14 (Wilder) under 30 |
| `oversold_bounce` | RSI 14 was under 30 yesterday and today closed up |

Hits are listed most traded first (price times volume, in INR turnover).

## The opening-range breakout scan (during the NSE session)

The NSE regular session runs 09:15 to 15:30 IST (75 five-minute bars). The
opening range is the first `--or-minutes` (15) of the session: the 09:15,
09:20 and 09:25 five-minute bars. A hit is the first completed 5-minute bar
to CLOSE above the range high, at that bar's close time (earliest: 09:35 IST).

1. Stage 1, every symbol: spark closes of today's 5-minute bars, 20 a
   request. A chart goes on only if a completed bar after the range closed at
   or above the highest close of the range.
2. Stage 2, each candidate: the v8 chart with real highs and lows, one
   request each. Range high = highest high of the range bars, range low =
   lowest low. Stage 2 checks at most `--max-confirm` (200) most-traded
   candidates and prints PARTIAL with any skipped count.

A chart is usable only when every 5-minute bar from 09:15 to the cutoff is
present; a missing bar means a halt, circuit lock or thin stock. Null closes
and off-grid live ticks are dropped, and a bar counts only once complete
(start + 5 minutes). Before 09:35 IST, on a weekend or NSE holiday, after the
15:30 close, or after `no_entries_after` (15:00 IST) it prints one plain line
and writes nothing.

## Data and limits

- Yahoo's `.NS` chart and spark endpoints are free, unofficial and can lag.
  Bars are 5-minute bars, bar by bar, never tick by tick. `query2` first,
  `query1` on a 429 or 5xx, one retry after 5 seconds on a 429.
- Partial results are said as partial. Never round a partial scan up to "the
  whole market".
- NSE 2026 official holidays and provisional 2027 lunar dates are built in;
  verify 2027 lunar dates against NSE's annual holiday circular.

## Steps

1. Once a week or so: `scan.py universe` (or `--index nifty500` for liquid names).
2. Before 09:15 IST: `scan.py pulse`, then `scan.py daily`. Report the Nifty /
   VIX regime, counts (fetched, liquid, scanned, hits) and top setups.
3. After 09:35 IST (10:00 IST is classic): `scan.py orb`. Report how many
   usable charts broke their range and when.
4. The user picks one chart. Hand it on: `/trader-news SYMBOL`, then
   `/trader-entry SYMBOL`. Never pick for them.

## Rules

- Say what was scanned: how many symbols, how many charts came back, how many
  were usable, and the IST time of the data.
- Say "matched a rule", never "a buy", "a winner" or "a good trade".
- Never print a P&L, a return or a profit figure.
- Watch out for stocks in ASM/GSM surveillance or near daily circuit limits
  (5%, 10%, 20%): a circuit lock can trap intraday exits.

## What it never does

It never places, sizes or checks an order, never says which stock to buy,
never calls data real time, and never promises that a setup works.

## Safety

- Education and tooling, not financial advice. A PASS is a rules check, not a recommendation.
- Paper trading by default (`"paper": true`). Going live is the user's own decision, in their own config.
- Nothing in this pack places an order except trader-broker, and only when all three hold: trader-risk
  passed that exact order today, the user typed an explicit yes for that one order in the chat, and the
  user clicked Allow once on Claude's own card because the order tool is set to "Needs approval".
  Never set an order tool to "Always allow", and never place orders from loops or schedules (SEBI 2026 retail-algo rules).
- No options, margin, short selling or leverage unless the config allows it and the user confirms.
- Broker keys live in environment variables or the Claude Desktop config, never in the chat.
