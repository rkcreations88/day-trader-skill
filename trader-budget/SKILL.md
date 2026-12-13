---
name: trader-budget
description: >-
  NSE Budget Manager & Exact Indian Charges Calculator. Sizes every NSE
  position in whole shares to your INR budget and max loss per trade, computes
  exact 2026 Indian MIS/CNC round-trip charges (brokerage, STT, NSE txn fee,
  SEBI fee, stamp duty, 18% GST), breakeven price and net R:R after charges,
  and writes a Zerodha Kite / NSE order proposal (entry plus separate
  protective SL and Target leg specs) to trader/orders.json. Nothing is
  placed. Use when the user says "how many shares", "size this trade",
  "calculate NSE charges", "what is my breakeven after STT", "I have ₹1 lakh",
  "I only want to risk ₹1,000 a trade", "set my rules", or after /trader-exit
  writes a plan.
argument-hint: "[budget in INR]"
---

# trader-budget

The Budget Manager turns an NSE plan ("buy RELIANCE at ₹1,285.50, stop
₹1,278.00") into an exact whole-share order inside your INR rules, and shows
the exact Indian charges and **net R:R after STT, brokerage, NSE txn, SEBI,
stamp duty and 18% GST**. It writes a proposal only; `/trader-risk` checks it
and `/trader-broker` asks for your explicit yes.

`${CLAUDE_SKILL_DIR}` below is this skill's folder (where this SKILL.md lives).

```bash
python3 "${CLAUDE_SKILL_DIR}/size.py"                        # trader/plan.json + trader/config.json
python3 "${CLAUDE_SKILL_DIR}/size.py" --write                # write trader/orders.json
python3 "${CLAUDE_SKILL_DIR}/size.py" --limit --write        # LIMIT order at plan entry
python3 "${CLAUDE_SKILL_DIR}/size.py" --limit 1285.00 --json
python3 "${CLAUDE_SKILL_DIR}/size.py" --weights RELIANCE=30,HDFCBANK=30,TCS=40 --prices trader/prices.json
```

`--now "2026-12-11 10:00"` pins the clock (IST).

## What it reads and writes

| file | what |
| --- | --- |
| `trader/config.json` | your INR rules (start from `config.example.json` in this folder) |
| `trader/plan.json` | the NSE trade plan from trader-exit |
| `trader/prices.json` | optional fresh Yahoo `.NS` quote (<15 min) |
| `trader/portfolio.json` | optional cash balance cap |
| `trader/orders.json` | proposed Zerodha Kite / NSE entry order + separate SL/Target legs + itemized charges |

## Exact Indian Charges (Zerodha 2026 rate card)

| charge | MIS (Intraday Equity) | CNC (Delivery Equity) |
| --- | --- | --- |
| Brokerage | `min(₹20, 0.03%)` per executed leg | ₹0 (Zerodha standard) |
| STT | `0.025%` on sell turnover | `0.1%` on both buy & sell |
| NSE Transaction | `0.00307%` on total turnover | `0.00307%` on total turnover |
| SEBI Fee | `₹10 / crore` (`0.0001%`) | `₹10 / crore` (`0.0001%`) |
| Stamp Duty | `0.003%` on buy turnover | `0.015%` on buy turnover |
| GST | `18%` on (brokerage + NSE txn + SEBI) | `18%` on (brokerage + NSE txn + SEBI) |
| DP charge | none | `₹15.34` per scrip on the sell day (Zerodha, incl. GST) |

Every sized trade displays: itemized charges, **breakeven price**, **net max
loss at stop (gross loss + charges)**, and **net R:R after charges**.

## Sizing limits (whole NSE shares only)

| limit | shares |
| --- | --- |
| max loss | `max_loss_per_trade_inr` / worst SL-limit risk a share (`entry minus sl_limit`, conditional on the SL filling) |
| position cap | (account equity x `max_position_pct` minus existing holding in the symbol) / entry |
| max order | `max_order_inr` / entry |
| cash | (cash minus `cash_buffer_pct` of total account equity) / entry, aligned with `trader/portfolio.json` and `trader-risk` |

NSE cash equities trade in whole shares only (`fractional: false`). Note that
on NSE `MIS`, stop-loss (`SL`) and target (`LIMIT`) exit legs are separate
orders (not OCO): cancelling the opposite leg immediately on fill is
mandatory so you never accidentally go short.

## Steps

1. If `trader/config.json` does not exist, copy `config.example.json` and
   confirm INR budget, `max_loss_per_trade_inr`, `max_daily_loss_inr`, and
   `paper: true`.
2. Run `size.py --write`. Report the 4 limits, winning share count, INR cost,
   gross & net max loss, itemized Indian charges, breakeven price, and net R:R.
3. Hand off to `/trader-risk`.

## Rules & What it never does

- Proposals only. Never places orders, never raises limits, never shrinks a
  stop to fit more shares, and never sizes F&O or short trades.

## Safety

- Education and tooling, not financial advice. A PASS is a rules check, not a recommendation.
- Paper trading by default (`"paper": true`). Going live is the user's own decision, in their own config.
- Nothing in this pack places an order except trader-broker, and only when all three hold: trader-risk
  passed that exact order today, the user typed an explicit yes for that one order in the chat, and the
  user clicked Allow once on Claude's own card because the order tool is set to "Needs approval".
  Never set an order tool to "Always allow", and never place orders from loops or schedules.
- No options, margin, short selling or leverage unless the config allows it and the user confirms.
- Broker keys live in environment variables or the Claude Desktop config, never in the chat.
