---
name: trader-risk
description: >-
  NSE Risk Manager. Checks every proposed NSE / Zerodha Kite order against
  your INR limits, NSE market-structure rules, and SEBI 2026 compliance
  guardrails before it can reach trader-broker. Enforces required stop, max
  loss per trade in INR (plus warns on net max loss & net R:R after exact
  Indian MIS/CNC charges), daily loss limit, trades/orders per day, cash
  buffer, position cap, whole-share NSE format, IST trading window (09:30 to
  15:00 IST, 2026-2027 NSE holidays), and blocks NSE F&O contracts and short
  sales by default. Exits are never blocked by day limits. Writes fingerprinted
  PASS/BLOCK verdicts to trader/state/risk.json. Use when the user says "check
  my order", "is this safe", "risk check", "does this break my rules", "can I
  take this trade", "how much have I risked today", or before /trader-broker,
  always.
argument-hint: "[path to orders.json]"
---

# trader-risk

The Risk Manager is the gate between a proposal and `/trader-broker`. Every
order written by `trader-budget` or `trader-broker flatten` passes through
it. A BLOCK is final for that order: it does not go to the user for a yes,
and it does not go to the broker.

`${CLAUDE_SKILL_DIR}` below is this skill's folder (where this SKILL.md lives).

```bash
python3 "${CLAUDE_SKILL_DIR}/check.py"                           # writes trader/state/risk.json
python3 "${CLAUDE_SKILL_DIR}/check.py" --json
python3 "${CLAUDE_SKILL_DIR}/check.py" --no-write                # check without recording
python3 "${CLAUDE_SKILL_DIR}/check.py" --now "2026-12-11 10:00"  # pin the clock (IST)
```

## What it reads and writes

| file | what |
| --- | --- |
| `trader/orders.json` | proposed NSE / Kite orders from trader-budget or flatten |
| `trader/config.json` | INR limits and IST windows (`config.example.json`) |
| `trader/portfolio.json` | cash and holdings; if missing, fresh account funded with `budget` |
| `trader/prices.json` | fresh Yahoo `.NS` quotes (<15 min) for risk checks |
| `trader/state/broker.json` | orders placed today (duplicates, trades/day, daily loss) |
| `trader/state/risk.json` | PASS / BLOCK verdicts bound to `KITE_FIELDS` + `plan` fingerprint, mode/config, freshness, and account state |

## Entries vs. Exits

An **entry** opens or adds to a position (`BUY`, or `SELL` going short). An
**exit** reduces what you hold in the matching `exchange` and `product`
(`MIS` vs `CNC`). Getting out must always be possible: an exit
is checked for format, asset and short sales only. Every other rule turns
into a warning for an exit, never a BLOCK.

## The checks

| check | blocks when |
| --- | --- |
| format | non-NSE/BSE exchange (or `NFO`/`BFO` without `allow_options`), missing `tradingsymbol`, fractional/invalid `quantity`, invalid `product` (`MIS`/`CNC`/`NRML`), `order_type` (`MARKET`/`LIMIT`/`SL`/`SL-M`), `validity` (`DAY`/`IOC`/`TTL`), missing `price`/`trigger_price`, or off-tick NSE price/trigger (use `tick_sizes` in config when NSE's monthly tick differs) |
| asset | NSE F&O derivative symbols (`NIFTY26DEC25000CE`, `IDEA26D178CE`, `RELIANCE26DECFUT`) or `NFO`/`BFO` exchange while `allow_options` is false; non-NSE symbols |
| short | selling more than held (`allow_short` false); a `CNC` (delivery) short is always blocked, only `MIS` can short |
| blocked | (entries) symbol on `blocked` list |
| size | (entries) under `min_order_inr` or over `max_order_inr` |
| position | (entries) exceeds `max_position_pct` of account |
| cash | (entries) dips into `cash_buffer_pct` or requires margin (`allow_margin` false) |
| stop | (entries) missing stop while `require_stop` is true, stop on wrong side of entry, or SL limit on wrong side of trigger |
| loss | (entries) conditional worst-fill loss `qty x abs(entry - sl_limit)` over `max_loss_per_trade_inr` (also warns if net loss incl. Indian charges exceeds limit; notes non-fill risk on gaps/circuit locks) |
| price | (entries) `MARKET` entry without a fresh (<15m) quote or recent (<15m) same-day `plan.entry_time` (stale quotes and old morning triggers are never used to approve new market entries) |
| reward:risk | (entries) gross R:R under `min_reward_risk` (also warns if net R:R after exact Indian charges drops below minimum) |
| daily loss | (entries) remaining open entry risk + net realized intraday loss from fills + this order over `max_daily_loss_inr` |
| trades / orders | (entries) exceeds `max_trades_per_day` or `max_orders_per_day` (unfilled orders recorded `cancelled` release their slot) |
| window | (entries) outside `09:30-15:00 IST` (config), at or after `flat_by` (15:15 IST; warns in the 15 minutes before), or NSE closed (weekend unless `special_sessions` such as Union Budget Sunday `2026-02-01`, 2026-2027 NSE holidays incl. `2026-01-15`, or `extra_holidays`) |
| duplicate | (entries) same symbol + side twice in batch or already placed today |

## NSE Market-Structure & SEBI 2026 Compliance Guardrails

- **No US PDT rule.** India/SEBI has no $25,000 Pattern Day Trader rule.
- **MIS auto-square-off & closing VWAP.** Warns during `15:00-15:30 IST`
  (closing VWAP window, ahead of ~15:20 Indian broker MIS auto-square-off).
- **Non-OCO MIS exit legs.** Warns whenever both `stop_loss` and `take_profit`
  legs are attached to an `MIS` order so the opposite leg is always canceled
  upon fill.
- **Circuit limits & surveillance.** Before entering, verify the stock is
  not near its daily NSE circuit band (5%/10%/20%), in ASM/GSM surveillance,
  or in the F&O ban list. T+1 settlement applies to `CNC` delivery trades.
- **SEBI 2026 retail-algo rules.** Never execute orders from unattended loops
  or schedules; live API order placement requires a static IP (since 1 Apr 2026).

## Steps

1. Refresh the quote first if needed (`alerts.py quote SYMBOL --write`).
2. Run `check.py`. Report PASS/BLOCK, gross & net max loss, gross & net R:R
   after Indian charges, and any warnings.
3. Never edit an order or loosen a limit yourself. Hand PASSed orders to
   `/trader-broker`.

## What it never does

It never places an order, never loosens a limit, never blocks an exit that
closes a held position, and never treats a PASS as the user's yes.

## Safety

- Education and tooling, not financial advice. A PASS is a rules check, not a recommendation.
- Paper trading by default (`"paper": true`). Going live is the user's own decision, in their own config.
- Nothing in this pack places an order except trader-broker, and only when all three hold: trader-risk
  passed that exact order today, the user typed an explicit yes for that one order in the chat, and the
  user clicked Allow once on Claude's own card because the order tool is set to "Needs approval".
  Never set an order tool to "Always allow", and never place orders from loops or schedules.
- No options, margin, short selling or leverage unless the config allows it and the user confirms.
- Broker keys live in environment variables or the Claude Desktop config, never in the chat.
