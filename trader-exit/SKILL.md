---
name: trader-exit
description: >-
  NSE Exit Planner. Sets your stop and target before you enter an NSE intraday
  trade, rounded to valid NSE tick sizes (NSE price bands: ₹0.01 below ₹250,
  ₹0.05 to ₹1,000, ₹0.10 to ₹5,000, ₹0.50 to ₹10,000). Reads the entry from
  trader-entry (or a price you give), puts the stop
  at the opening-range midpoint by default (or range low, your price, percent,
  or ATR multiple), rounds it down away from the entry, sets the target at 2R
  (or 1R or price:X), notes indicative Indian MIS statutory costs, and sets
  flat_by to 15:15 IST ahead of broker MIS auto-square-off (~15:20 IST). Writes
  trader/plan.json for Time Machine, Budget Manager and Price Alerts. Long side
  only. Use when the user says "where's my stop", "set my stop and target",
  "plan the exit", "when do I get out", "stop loss", "what's my R", "risk
  reward", or right after /trader-entry triggers, before /trader-timemachine.
argument-hint: "[--stop or-mid|or-low|price:X|pct:X|atr:K] [--target 2R|1R|price:X]"
---

# trader-exit

The Exit Planner decides how an NSE intraday trade ends before it starts. The
stop is where the setup has failed. The target is where you take what you came
for. Both are set BEFORE the entry, rounded to valid NSE ticks, written down
and handed on. A stop is a plan, not a guarantee: a gap, circuit-limit lock or
fast market can fill past it.

`${CLAUDE_SKILL_DIR}` below is this skill's folder (where this SKILL.md lives).

```bash
python3 "${CLAUDE_SKILL_DIR}/exit.py" plan                          # trader/entry.json: midpoint stop, 2R target
python3 "${CLAUDE_SKILL_DIR}/exit.py" plan --stop or-mid --target 1R --write
python3 "${CLAUDE_SKILL_DIR}/exit.py" plan --stop atr:1.5           # needs the session's bars (Yahoo .NS or --offline)
python3 "${CLAUDE_SKILL_DIR}/exit.py" plan --symbol RELIANCE --entry 1285.50 --or-high 1284.00 --or-low 1272.00
python3 "${CLAUDE_SKILL_DIR}/exit.py" show                          # the current trader/plan.json
```

Other flags: `--flat-by 15:15`, `--tick-size 0.10` (or `"tick_sizes"` in
`trader/config.json` when NSE's monthly tick from last month's close differs
from today's price band), `--json`, `--now "2026-12-11 10:00"` (IST),
`--entry PRICE` (preserves `entry_time` / `entry_bar` when `entry.json` has
triggered, or plans ahead on a waiting setup), `--setup level`, `--offline FILE`.

## What it reads and writes

| file | what |
| --- | --- |
| `trader/entry.json` | the trigger from trader-entry: symbol, entry price, IST time, bar, opening range |
| `trader/config.json` | `flat_by` (15:15 IST) and `min_reward_risk` (1.0: a note here, trader-risk enforces it) |
| Yahoo chart API (`.NS`) | only for an `atr:K` stop: the session's bars up to the entry bar, free and unofficial |
| `trader/plan.json` | with `--write`: exchange (`NSE`), product (`MIS`), entry, stop, target, risk a share, reward:risk, NSE tick size, flat by |

## Stops, targets and NSE ticks

| stop | where it goes |
| --- | --- |
| `or-mid` | the opening-range midpoint (the default for an opening-range breakout) |
| `or-low` | the opening-range low: wider, so fewer shares for the same max loss |
| `price:X` | your price in INR |
| `pct:X` | X percent under the entry |
| `atr:K` | K times the 14-bar ATR under the entry, on the session's bars up to the entry bar |

- **NSE tick rounding.** Since 15 Apr 2025 NSE ticks follow price bands:
  ₹0.01 under ₹250, ₹0.05 up to ₹1,000, ₹0.10 up to ₹5,000, ₹0.50 up to
  ₹10,000, ₹1 up to ₹20,000 and ₹5 above (NSE reviews the bands; check the
  instrument's tick in Kite if unsure). The band is chosen once from the entry
  and the stop, entry and target all use it. Stops round **down** to the
  nearest valid tick (away from entry so risk is never understated). Targets
  round half-up to the nearest valid tick.
- **Indian MIS costs context.** Displays the indicative statutory MIS rate
  (~0.0355% plus up to ₹47.20 brokerage+GST round trip). `/trader-budget`
  computes exact itemized INR charges and net R:R once quantity is sized.
- **Refused, with the reason.** A stop at or above the entry, target at or
  below it, risk under 0.05% of the entry price, un-triggered entry without
  `--entry`, or a short (longs only).
- **Flat by.** 15:15 IST by default, 5 minutes ahead of Indian broker MIS
  auto-square-off (~15:20 IST) and before the 15:30 close. Note that the
  final 30 minutes (15:00-15:30 IST) also set NSE's closing VWAP.

## Steps

1. Run right after `/trader-entry` triggers, or pass `--entry PRICE` to plan ahead.
2. Run `exit.py plan --write`. Read back entry, stop, target, risk a share,
   gross reward:risk, NSE tick size, and flat-by IST time.
3. Say once that a stop is a plan, not a guarantee (especially if an NSE stock
   locks at its lower circuit band).
4. Hand off to `/trader-timemachine` to replay the plan, then `/trader-budget`
   for INR sizing and exact net R:R after Indian charges.

## Rules

- The stop and target are set before the entry, never after.
- Never move a stop further from the entry once the trade is open.
- Long side only. Never print predicted profits or guarantees.

## What it never does

It never places an order, never sizes a position, never widens a stop to
make a plan pass, and never calls a stop a guarantee.

## Safety

- Education and tooling, not financial advice. A PASS is a rules check, not a recommendation.
- Paper trading by default (`"paper": true`). Going live is the user's own decision, in their own config.
- Nothing in this pack places an order except trader-broker, and only when all three hold: trader-risk
  passed that exact order today, the user typed an explicit yes for that one order in the chat, and the
  user clicked Allow once on Claude's own card because the order tool is set to "Needs approval".
  Never set an order tool to "Always allow", and never place orders from loops or schedules.
- No options, margin, short selling or leverage unless the config allows it and the user confirms.
- Broker keys live in environment variables or the Claude Desktop config, never in the chat.
