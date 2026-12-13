---
name: trader-alerts
description: >-
  NSE Price Alerts & IST Market Clock. Rings when an NSE price, stop, target,
  flat-by cutoff (15:15 IST ahead of ~15:20 broker MIS auto-square-off) or the
  09:15 IST opening bell hits. Turns trader/plan.json into three alerts in one
  go (stop, target and flat-by), plus above / below / percent move / time
  alerts, each ringing once. Knows NSE hours (09:15-15:30 IST) and 2026-2027
  NSE holidays, fetches free delayed Yahoo .NS quotes, and writes
  trader/prices.json for sizing and risk checks. Use when the user says "alert
  me when", "tell me if RELIANCE hits", "watch my stop", "watch my trade",
  "remind me to close by 3:15", "is NSE open", "when does NSE open", "get me a
  quote", or right after /trader-exit writes a plan.
argument-hint: "[symbol] [price]"
---

# trader-alerts

Price Alerts watches NSE levels and the IST clock so you do not have to stare
at a chart. An alert is information, never an order: when a stop alert rings,
nothing is sold by this skill. On NSE `MIS` intraday trades, stop-loss and
target orders are separate (not OCO), so when either alert rings, check your
positions and cancel the opposite pending leg immediately.

`${CLAUDE_SKILL_DIR}` below is this skill's folder (where this SKILL.md lives).

```bash
python3 "${CLAUDE_SKILL_DIR}/alerts.py" clock                          # NSE open or closed, next open (IST)
python3 "${CLAUDE_SKILL_DIR}/alerts.py" add --from-plan                # stop, target, flat by 15:15 IST
python3 "${CLAUDE_SKILL_DIR}/alerts.py" add --opening-bell
python3 "${CLAUDE_SKILL_DIR}/alerts.py" add --symbol RELIANCE --stop 1278.00
python3 "${CLAUDE_SKILL_DIR}/alerts.py" add --symbol RELIANCE --target 1293.00
python3 "${CLAUDE_SKILL_DIR}/alerts.py" add --at 15:15 --label "flat by close"
python3 "${CLAUDE_SKILL_DIR}/alerts.py" add --symbol TCS --pct 3
python3 "${CLAUDE_SKILL_DIR}/alerts.py" check                          # exit 0 = something rang
python3 "${CLAUDE_SKILL_DIR}/alerts.py" quote RELIANCE --write         # -> trader/prices.json
python3 "${CLAUDE_SKILL_DIR}/alerts.py" quote --holdings --write       # portfolio + plan symbols
python3 "${CLAUDE_SKILL_DIR}/alerts.py" list
python3 "${CLAUDE_SKILL_DIR}/alerts.py" reset reliance-plan-stop
```

`--now "2026-12-11 15:15"` pins the clock (IST); `--offline DIR` reads saved
quote files instead of the network.

## What it reads and writes

| file | what |
| --- | --- |
| `trader/plan.json` | the trade from trader-exit, for `add --from-plan` |
| `trader/alerts.json` | the rules (`alerts.example.json` in this folder) |
| `trader/state/alerts.json` | which rules rang and when, so each rings once |
| `trader/prices.json` | the latest INR quotes, merged in, for trader-budget and trader-risk |
| `trader/portfolio.json` | the symbols held, for `quote --holdings` |

## Rule types

| type | rings when | rings again |
| --- | --- | --- |
| `above` / `target` | price at or above `price` (INR) | after `reset`, or automatically if `"rearm": true` and price drops back |
| `below` / `stop` | price at or below `price` (INR) | same |
| `pct_move` | moved `pct` percent from previous close (or `ref`) | once per day at most |
| `time` | the IST clock passed `at` ("15:15") on an NSE trading day | once per trading day |
| `opening_bell` | NSE is open (`09:15 IST`) | once per trading day |

## Quotes & the NSE clock

- `yahoo` (default): `query2.finance.yahoo.com/v8/finance/chart/<SYMBOL>.NS`
  (falls back to `query1` on 429/5xx). Free, delayed and unofficial: for
  alerts and sizing checks only, never for timing fills.
- Regular NSE session: **09:15 to 15:30 IST** (UTC+05:30 fixed, no DST).
- Shared NSE calendar (`trader-risk/nse_calendar.json`): official 2026 NSE
  equity trading holidays (incl. `2026-01-15` Maharashtra Election), special
  live sessions (such as Union Budget Sunday `2026-02-01`), provisional 2027
  lunar dates, and optional `extra_holidays` / `special_sessions` overrides in
  `trader/config.json`. Price and `%` alerts require a current-session quote
  timestamp so pre-open or prior-day quotes never disarm today's rules.
- Diwali Laxmi Pujan is treated as closed for regular day trading (Muhurat
  Trading is a 1-hour evening special session).

## Steps

1. Right after `/trader-exit` writes the plan, run `add --from-plan` and
   confirm the three alerts (stop, target, 15:15 IST flat-by).
2. Run `alerts.py check` periodically while the trade is open (information
   only; never auto-place orders from a loop per SEBI 2026 retail-algo rules).
3. When a stop or target alert rings: check open positions, **cancel the
   opposite MIS exit leg immediately** so it cannot open an unintended short,
   and record the fill via `/trader-broker`.
4. When the 15:15 IST flat-by alert rings: cancel pending SL/target orders,
   then run `ticket.py flatten`, `/trader-risk`, and confirm with your yes.

## Rules

- An alert is a fact about a price or the IST clock, never a recommendation.
- Never present delayed Yahoo quotes as live exchange ticks.

## What it never does

It never places, cancels or changes an order, never claims a quote is live,
and never predicts price movement.

## Safety

- Education and tooling, not financial advice. A PASS is a rules check, not a recommendation.
- Paper trading by default (`"paper": true`). Going live is the user's own decision, in their own config.
- Nothing in this pack places an order except trader-broker, and only when all three hold: trader-risk
  passed that exact order today, the user typed an explicit yes for that one order in the chat, and the
  user clicked Allow once on Claude's own card because the order tool is set to "Needs approval".
  Never set an order tool to "Always allow", and never place orders from loops or schedules.
- No options, margin, short selling or leverage unless the config allows it and the user confirms.
- Broker keys live in environment variables or the Claude Desktop config, never in the chat.
