---
name: trader-broker
description: >-
  NSE Order Executor & Local Paper-Trading Ledger (Zerodha Kite MCP). Sends
  approved NSE orders only after three gates: trader-risk PASS (matched by
  fingerprint today), explicit per-order "yes" from the user, and Claude's
  Allow once card. Defaults to local paper trading ("paper": true) because
  Zerodha Kite has no free paper sandbox API; live Kite MCP tools are blocked
  while paper mode is on. Shows INR cost, itemized Indian MIS/CNC charges,
  breakeven price, gross & net max loss, and exact Zerodha Kite place_order
  JSON plus separate SL and Target exit legs (with mandatory NSE MIS non-OCO
  cancel-opposite-leg safeguard). Covers hosted Zerodha Kite MCP
  (mcp.kite.trade/mcp, read-only + GTT only) vs self-hosted kite-mcp-server
  (full MIS orders, Kite Connect Personal + SEBI April 2026 static IP), and
  enforces SEBI 2026 retail-algo guardrails (never run orders from loops or
  schedules). Use when the user says "place the order", "buy it", "execute",
  "paper trade", "close my position", "flatten", "connect Zerodha Kite", or
  after /trader-risk passes.
argument-hint: "[order number]"
---

# trader-broker

The Order Executor is the only skill in this pack that can lead to an order,
so it is the strictest. Every order passes three separate gates:

1. **`trader-risk` passed this exact order today** (matched by fingerprint).
2. **The user typed an explicit `yes` for this one order** in the chat.
3. **In live mode, the user clicked Allow once** on Claude's permission card
   (every order tool set to "Needs approval", never "Always allow").

`${CLAUDE_SKILL_DIR}` below is this skill's folder (where this SKILL.md lives).

```bash
python3 "${CLAUDE_SKILL_DIR}/ticket.py" show                     # every NSE ticket, READY or not
python3 "${CLAUDE_SKILL_DIR}/ticket.py" approve --index 1 --reply "yes"
python3 "${CLAUDE_SKILL_DIR}/ticket.py" result --index 1 --status placed --filled-qty 50 --filled-price 1285.50
python3 "${CLAUDE_SKILL_DIR}/ticket.py" fill --symbol RELIANCE --side sell --qty 50 --price 1293.00
python3 "${CLAUDE_SKILL_DIR}/ticket.py" flatten --symbol RELIANCE --qty 50
python3 "${CLAUDE_SKILL_DIR}/ticket.py" log
```

`ticket.py` never calls a broker directly. It renders tickets, validates the
user's yes, records paper or live fills into `trader/portfolio.json`, builds
flatten tickets, and appends every decision to `trader/state/broker.json` in
IST.

## Default: Local Paper-Trading Ledger (`"paper": true`)

Zerodha Kite does not provide a free paper-trading API
sandbox. Therefore `"paper": true` is the default and runs a **local paper
ledger**:
- `ticket.py show` labels every order `LOCAL PAPER LEDGER (simulated)`.
- Live Kite MCP order tools are **never called** while `"paper": true`.
- After the user replies `yes`, `ticket.py approve` records the yes and
  `ticket.py result --status placed --filled-qty Q --filled-price P` updates
  `trader/portfolio.json` (INR cash net of per-leg Indian charges and
  product-isolated `MIS` / `CNC` lots) and `trader/state/broker.json` (use
  `--status cancelled` if an open order is cancelled unfilled).

## Zerodha Kite MCP Setup

### Safety first (both options)

- **Any Kite MCP is your LIVE account.** Both the hosted and the self-hosted
  server sign in to your real Zerodha account. `"paper": true` only stops this
  skill from calling order tools; it does not change what the MCP can do.
- **Tool permissions:** in Claude, set every order tool the server exposes
  (`place_order`, `modify_order`, `cancel_order`, `place_gtt_order`,
  `modify_gtt_order`, `delete_gtt_order`) to **Needs approval**, never "Always
  allow". In paper mode, deny any order tool call that appears.
- For a self-hosted server you can also start it read-only with
  `EXCLUDED_TOOLS=place_order,modify_order,cancel_order,place_gtt_order,modify_gtt_order,delete_gtt_order`.

### Option A: Zerodha Hosted Kite MCP (Free, OAuth 2FA, Read-Only + GTT only)

Zerodha's hosted server at `https://mcp.kite.trade/mcp` is free and signs in
via Kite OAuth + 2FA (never enter passwords or TOTP in chat):

```bash
claude mcp add --transport http kite https://mcp.kite.trade/mcp
```

Or in `claude_desktop_config.json` (also in `claude_desktop_config.example.json`):

```json
{
  "mcpServers": {
    "kite": {
      "command": "npx",
      "args": ["mcp-remote", "https://mcp.kite.trade/mcp"]
    }
  }
}
```

**Important capability limit:** Zerodha's hosted Kite MCP is **read-only
plus GTT orders only** (`CNC` delivery triggers). It does **not** execute
regular `MIS` intraday `place_order` calls. Use it to inspect live holdings,
positions, margins, quotes, and place `CNC` GTT OCO orders.

### Option B: Self-Hosted `zerodha/kite-mcp-server` (Full Live MIS Orders)

To place live regular `MIS` orders via MCP (`"paper": false`), you must
self-host Zerodha's open-source `github.com/zerodha/kite-mcp-server` with
your own Kite Connect Personal app (`₹0/month` for orders/GTT, `₹500/month`
if you also want live streaming/historical candles).

- **SEBI April 2026 Static IP Rule:** Zerodha requires a registered static IP
  for API order placement from April 1, 2026.
- **Tool permissions:** as above, every order tool on **Needs approval**.
- **Keys never go in chat:** Store Kite API keys only in environment
  variables or local MCP server config.

## Critical NSE MIS Safeguard (Separate SL and Target Legs)

Zerodha discontinued Bracket Orders (BO), and Kite GTT OCO supports `CNC`
delivery only. Cover Orders (CO, `variety: "co"`, NSE equity intraday only)
are still offered: they attach a compulsory SL-M stop to the entry atomically,
but carry no target leg and an SL-M can fill anywhere past the trigger. This
pack's tickets use regular `MIS` orders instead, so the stop is a stop-limit
with a known worst price and a target can sit alongside it (trader-risk does
not check CO tickets). If you would rather have no unprotected moment between
the fill and the stop, place the entry as a CO in Kite yourself. For an NSE
`MIS` trade from this pack:

1. Place the `BUY` entry (`MARKET` or `LIMIT`, `MIS`, `DAY`).
2. Once filled, place the protective `SELL` `SL` stop-loss order (with
   `trigger_price` and slightly lower `price` on valid NSE tick).
3. If you also place a `SELL` `LIMIT` target order in `MIS`, **the two exit
   orders are NOT OCO**. The instant either one fills, **cancel the opposite
   leg immediately** or a second fill will open an unintended short position.

## Steps: Entry & Flatten Before 15:15 IST

1. Run `ticket.py show`. Show ONE `READY` ticket with INR cost, itemized
   Indian charges, breakeven, gross & net max loss, and ask: "Approve this
   order? Reply yes or no."
2. Run `ticket.py approve --index N --reply "<user's exact reply>"`.
3. In paper mode (`"paper": true`), record the simulated fill with
   `ticket.py result --status placed --filled-qty Q --filled-price P`.
   In live mode (`"paper": false`), call Kite `place_order` with exact ticket
   JSON (Allow once / Deny card appears), then run `ticket.py result`.
4. **Flatten by `15:15 IST`** (ahead of ~15:20 broker MIS auto-square-off
   penalties):
   - Cancel any pending SL and Target `SELL` orders for that symbol first.
   - Run `ticket.py flatten --symbol SYMBOL --qty Q`.
   - Run `/trader-risk` (exits are never blocked by daily limits or entry
     window), then `ticket.py show` and get the user's explicit yes.

## What it never does

- Never places an order without all three gates, and never two orders on one yes.
- Never places orders from `/loop`, cron, or any unattended background task
  (SEBI 2026 retail-algo compliance).
- Never calls live Kite MCP order tools while `"paper": true`.
- Never asks for, reads, stores or repeats Kite API keys, passwords or TOTP.

## Safety

- Education and tooling, not financial advice. A PASS is a rules check, not a recommendation.
- Paper trading by default (`"paper": true`). Going live is the user's own decision, in their own config.
- Nothing in this pack places an order except trader-broker, and only when all three hold: trader-risk
  passed that exact order today, the user typed an explicit yes for that one order in the chat, and the
  user clicked Allow once on Claude's own card because the order tool is set to "Needs approval".
  Never set an order tool to "Always allow", and never place orders from loops or schedules.
- No options, margin, short selling or leverage unless the config allows it and the user confirms.
- Broker keys live in environment variables or the Claude Desktop config, never in the chat.
