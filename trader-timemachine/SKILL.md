---
name: trader-timemachine
description: >-
  NSE Time Machine. Replays every possible outcome of an NSE day trade before
  you risk a rupee: 10,000 simulated sessions plus every past time the setup
  fired. Takes the plan from trader-exit (entry, stop, target), rebuilds the
  rest of the NSE session (09:15-15:30 IST, 75 five-minute bars) 10,000 times
  from the stock's own last 60 days of .NS 5-minute bars, and re-runs the same
  rule on every past full session. Prints target-first, stop-first, and
  neither odds, close range, average R, real history, and one honest verdict,
  then hands off to /trader-budget. Use when the user says "run the time
  machine", "replay this trade", "what are the odds", "simulate this trade",
  "monte carlo", "backtest this setup", "how often does this hit the target",
  "is this a coin flip", or after /trader-exit writes a plan, before
  /trader-budget.
argument-hint: "[path to plan.json, or SYMBOL]"
---

# trader-timemachine

The Time Machine sits between the plan and the money. trader-exit has set
the entry, the stop and the target. Before anything is sized or sent, this
skill asks one question: if today's NSE session plays out like the stock's
own last 60 days, how often does this plan hit the target first, the stop
first, or neither? It answers with 10,000 replays and with the real record
of the same rule on every past full session. It is a simulation built from
recent bars, not a prediction.

`${CLAUDE_SKILL_DIR}` below is this skill's folder (where this SKILL.md lives).

```bash
python3 "${CLAUDE_SKILL_DIR}/timemachine.py" run                    # trader/plan.json, 10,000 replays, seed 19
python3 "${CLAUDE_SKILL_DIR}/timemachine.py" run --write            # also save trader/timemachine.json
python3 "${CLAUDE_SKILL_DIR}/timemachine.py" run --until 15:15      # end each replay at your flat-by time
python3 "${CLAUDE_SKILL_DIR}/timemachine.py" run --json
python3 "${CLAUDE_SKILL_DIR}/timemachine.py" run --symbol RELIANCE --date 2026-12-11 \
    --entry 1285.50 --stop 1278.00 --target 1293.00 --entry-time "10:00 AM"
python3 "${CLAUDE_SKILL_DIR}/timemachine.py" chart --from           # ASCII fan chart of the saved run
```

Other flags: `--replays N`, `--seed N` (default 19), `--window N` (default 2
bars), `--offline FILE` (saved Yahoo `.NS` chart JSON), `--now "2026-12-11 10:00"` (IST).

## 1-week real-time historical replay (`replay.py`)

To test the entire skill pipeline (`scanner -> entry -> exit -> timemachine ->
budget -> risk -> paper broker -> alerts -> flatten`) bar by bar across the
last ~5 NSE trading sessions with strict zero look-ahead and an automated issue
report:

```bash
python3 "${CLAUDE_SKILL_DIR}/replay.py" fetch --symbols RELIANCE,HDFCBANK,TCS,INFY,ICICIBANK
python3 "${CLAUDE_SKILL_DIR}/replay.py" run --bundle trader/sim/bundle --speed 60 --mode interactive
python3 "${CLAUDE_SKILL_DIR}/replay.py" run --bundle trader/sim/bundle --speed 0 --mode auto
python3 "${CLAUDE_SKILL_DIR}/replay.py" report --run trader/sim/runs/<run-id>
```

- **Pacing (`--speed`)**: `1` = true 1x wall-clock real-time, `60` = 60x accelerated (5s per 5m bar), `0` = instant batch for fast bug hunting.
- **Modes (`--mode`)**: `auto` (unattended full-week paper-only audit) or `interactive` (pauses the simulated clock at each trigger/exit for manual `y`/`n`/`c`/`q` stepping).
- **Strategy & quality filters**: fresh-bar trigger enforcement (`--max-trigger-age 0` default, never chases stale breakouts), `--rank-by turnover|pct-over|alpha` (default `turnover` instead of alphabetical tie-breaking), `--require-nifty-green` (causal intraday `^NSEI` > `09:15` open gate), `--breakeven-at R` (causal stop ratchet to entry after `+R`), `--no-entries-after HH:MM`, `--max-trades-per-day N`, `--stop or-low|atr:1.5`, `--target 1.5R|2R`, `--min-volume-x X`, `--min-stop-pct X`, `--min-net-rr X`, `--gate-timemachine`, `--max-vix X`, `--min-nifty-pct X`, and `--require-daily-hit`.
- **Outputs**: writes `summary.json`, `issues.json`, `events.jsonl`, and `report.md` into an isolated run folder (`trader/sim/runs/<run-id>/`), flagging pipeline errors, look-ahead leaks, intrabar stop breaches missed by close-only alerts, Indian charge drag on net R:R, MIS flat-by misses, and Yahoo bar gaps.
- **Hard paper-only lock**: `replay.py` refuses any config with `"paper": false`, never touches live `trader/` state, and never calls live Kite MCP tools.

## Sleeve A: NSE Index Noise Area + VWAP Momentum (`index_momentum.py`)

Implements the peer-reviewed causal Noise Area + intraday VWAP momentum model
(`SSRN 4824172` / `7323419`) for `NIFTYBEES`, `BANKBEES`, or multi-year Kite
5m CSV exports with volatility-targeted sizing and exact 2026 Indian MIS &
Futures charges:

```bash
python3 "${CLAUDE_SKILL_DIR}/index_momentum.py" fetch --symbols NIFTYBEES,BANKBEES --out /tmp/trader-sim/index-60d
python3 "${CLAUDE_SKILL_DIR}/index_momentum.py" sweep --data /tmp/trader-sim/index-60d/NIFTYBEES.json.gz --capital 1000000
python3 "${CLAUDE_SKILL_DIR}/index_momentum.py" run --csv /path/to/nifty_5m_3yr.csv --symbol NIFTY --instrument futures --capital 1000000
```

## Sleeve B: NSE Stocks-in-Play 5-Minute ORB (`stocks_in_play.py`)

Implements the peer-reviewed causal Stocks-in-Play 5m ORB portfolio model
(`SSRN 4729284`) with 14-day opening-bar RVOL ranking, first-candle long/short
direction, ATR stops, EOD `15:15` hold, multi-position sizing, and a Sleeve A+B
portfolio combiner:

```bash
python3 "${CLAUDE_SKILL_DIR}/stocks_in_play.py" fetch --universe /tmp/trader-sim/nifty500.txt --limit 80 --out /tmp/trader-sim/sip-60d
python3 "${CLAUDE_SKILL_DIR}/stocks_in_play.py" sweep --dir /tmp/trader-sim/sip-60d --capital 1000000
python3 "${CLAUDE_SKILL_DIR}/stocks_in_play.py" combine --a /tmp/trader-sim/sleeve_a.json --b /tmp/trader-sim/sleeve_b.json --capital 1000000
```

## Phase 3: Multi-Year Data Ingestion & Walk-Forward Validator (`validate.py`)

Downloads or normalizes multi-year 5-minute NSE data (Zerodha Kite v3, free
Upstox v3 back to Jan 2022, Kaggle/GitHub CSVs with automatic 1m-to-5m
resampling, or incremental Yahoo archives) and runs strict In-Sample /
Out-of-Sample + rolling walk-forward validation with hard Go-Live Promotion
Gates (`PROMOTE` / `HOLD` / `REJECT`):

```bash
python3 "${CLAUDE_SKILL_DIR}/validate.py" import-csv --in /path/to/kaggle_1m.csv --out /tmp/nse/BANKNIFTY.csv.gz
python3 "${CLAUDE_SKILL_DIR}/validate.py" download-upstox --instrument-key "NSE_EQ|INF204K01560" --from 2022-01-01 --to 2026-12-11 --out /tmp/nse/BANKBEES.csv.gz
python3 "${CLAUDE_SKILL_DIR}/validate.py" download-kite --symbol BANKBEES --from 2023-01-01 --to 2026-12-11 --out /tmp/nse/BANKBEES.csv.gz
python3 "${CLAUDE_SKILL_DIR}/validate.py" merge-yahoo --symbols BANKBEES,NIFTYBEES --out /tmp/nse-archive
python3 "${CLAUDE_SKILL_DIR}/validate.py" walkforward --sleeve a --csv /tmp/nse/BANKBEES.csv.gz --instrument futures --capital 1000000
python3 "${CLAUDE_SKILL_DIR}/validate.py" walkforward --sleeve combined --a-csv /tmp/nse/BANKBEES.csv.gz --b-dir /tmp/nse/stocks --capital 1000000
```

## Core Sleeve: 10-Year NSE Cross-Sectional Momentum (`momentum_core.py`)

Risk-managed `CNC` equity delivery momentum (INR 0 Zerodha brokerage,
volatility-adjusted Sharpe ranking, inverse-volatility or equal weighting,
hysteresis turnover control, and Nifty 50 200-DMA regime cash parking in
LiquidBees) validated over 10 years of free split-adjusted Yahoo `.NS` daily
bars across two distinct universe modes:

- **`--mode core150` (default)**: 150 large/upper-mid NSE stocks (`top=15`, `keep=25`, `ADV >= 5 Cr`, `10 bps` slip, `-5%` survivorship haircut, default persistent cache `~/.cache/day-trader-skill/mom10y`, default universe `docs/universes/nse150.txt`).
- **`--mode nifty500`**: full ~500-stock Nifty 500 universe in a separate persistent cache (`top=20`, `keep=35`, `ADV >= 10 Cr`, `max_vol <= 70%`, `15 bps` slip, `-6%` survivorship haircut, default persistent cache `~/.cache/day-trader-skill/mom10y-500`, default universe `docs/universes/nifty500.txt`).

```bash
# Core-150 mode (uses committed docs/universes/nse150.txt + ~/.cache/day-trader-skill/mom10y by default)
python3 "${CLAUDE_SKILL_DIR}/momentum_core.py" fetch --mode core150 --update --portfolio trader/portfolio.json
python3 "${CLAUDE_SKILL_DIR}/momentum_core.py" sweep --mode core150 --capital 1000000
python3 "${CLAUDE_SKILL_DIR}/momentum_core.py" today --mode core150 --portfolio trader/portfolio.json --capital 1000000

# Full Nifty 500 mode (uses committed docs/universes/nifty500.txt + ~/.cache/day-trader-skill/mom10y-500 by default)
python3 "${CLAUDE_SKILL_DIR}/momentum_core.py" fetch --mode nifty500 --update --portfolio trader/portfolio.json
python3 "${CLAUDE_SKILL_DIR}/momentum_core.py" sweep --mode nifty500 --capital 1000000
python3 "${CLAUDE_SKILL_DIR}/momentum_core.py" run --mode nifty500 --weighting equal --target-vol 0.15 --capital 1000000
python3 "${CLAUDE_SKILL_DIR}/momentum_core.py" today --mode nifty500 --weighting equal --portfolio trader/portfolio.json --capital 1000000

# Monthly CNC rebalance through trader-budget -> trader-risk -> trader-broker (propose-only by default; --execute-paper requires per-order 'yes')
python3 "${CLAUDE_SKILL_DIR}/momentum_core.py" rebalance --mode nifty500 --weighting equal --capital 1000000
python3 "${CLAUDE_SKILL_DIR}/momentum_core.py" rebalance --mode nifty500 --weighting equal --capital 1000000 --execute-paper
python3 "${CLAUDE_SKILL_DIR}/momentum_core.py" rebalance-sim --mode nifty500 --weighting equal --target-vol 0.15 --capital 1000000
```

## What it reads and writes

| file | what |
| --- | --- |
| `trader/plan.json` | the plan from trader-exit: symbol, date, entry, entry_time / entry_bar, stop, stop_rule, target, target_r, opening range |
| Yahoo chart API (`.NS`) | one request: 60 days of 5-minute bars (`range=60d&interval=5m`), free and unofficial |
| `trader/timemachine.json` | with `--write`: `{plan, mc, history}` plus verdict, bands, 160 sample paths and 24-bin histogram |

## How it works

1. **The pool.** Keeps only FULL NSE sessions before the plan's date: all 75
   five-minute bars, 09:15 to 15:30 IST. Yahoo's `.NS` data often has null
   bars (most days at 15:20, often 15:15/15:25): a session with its first bar
   and at most 6 missing bars is kept, each gap filled with a flat bar at the
   previous close (reported). Special sessions (such as Diwali Muhurat
   Trading), bigger gaps and today are left out.
2. **One replay.** Starts at entry. For each remaining 5-minute bar, picks a
   past bar from the same time of day (+-2 bars) at random and scales its
   OHLC to current price. Checks stop before target on every bar and models
   protective SL-limit gap slippage and non-fills when price gaps and stays
   beyond the SL limit.
3. **10,000 replays** give four odds: target first, stop first, neither
   (still open at `--until`, defaulting to the plan's `flat_by` such as
   `15:15 IST`, or `15:30 IST` when no `flat_by` is set), and green.
   R is before Indian charges; `/trader-budget` computes net R:R after STT,
   brokerage, exchange, SEBI, stamp duty and GST.
4. **The history.** Re-runs the same opening-range rule (including NSE tick
   rounding, OR/ATR/pct stop rule, entry window `no_entries_before`..`no_entries_after`,
   and any `min_volume_x` filter) on every past full session in the 60-day data.
5. **The verdict.** Compares target's conditional share of resolved replays
   against break-even `1 / (1 + R)` while checking overall expectancy
   (`avg_R`) across all replays so timeout-dominated or negative-expectancy
   setups are never labeled with an opposite directional edge.

## Steps

1. Make sure `trader/plan.json` is today's plan from `/trader-exit`.
2. Run `timemachine.py run --write --until 15:15` (matching your MIS flat-by
   time ahead of ~15:20 broker auto-square-off).
3. Report the four odds, median and 5-95% close range, average R, real
   history, and the exact verdict line plus the seed.
4. Note once that this is built from the last 60 days and cannot see
   earnings, RBI policy events, news or NSE circuit locks.
5. Hand off to `/trader-budget` for INR sizing and exact Indian charges.

## Rules

- Repeat the tool's verdict line verbatim; never spin a coin flip into an edge.
- Always state the seed so anyone can reproduce the numbers.
- 5-minute bars only; never use an unclosed bar or today's bars in the pool.

## What it never does

It never places an order, never sizes a position, never changes the plan,
and never promises a trade outcome.

## Safety

- Education and tooling, not financial advice. A PASS is a rules check, not a recommendation.
- Paper trading by default (`"paper": true`). Going live is the user's own decision, in their own config.
- Nothing in this pack places an order except trader-broker, and only when all three hold: trader-risk
  passed that exact order today, the user typed an explicit yes for that one order in the chat, and the
  user clicked Allow once on Claude's own card because the order tool is set to "Needs approval".
  Never set an order tool to "Always allow", and never place orders from loops or schedules.
- No options, margin, short selling or leverage unless the config allows it and the user confirms.
- Broker keys live in environment variables or the Claude Desktop config, never in the chat.
