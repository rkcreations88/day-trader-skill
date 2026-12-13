---
name: trader-entry
description: >-
  NSE Entry Timer. Watches an NSE setup bar by bar and tells you the moment to
  get in. Reads free Yahoo .NS 1-minute or 5-minute bars (09:15-15:30 IST),
  builds the opening range (first 15 minutes: 09:15, 09:20, 09:25 by default)
  and calls the entry on the first completed bar that CLOSES above the range
  high, or above a level you give it (like a 20-day high from the scanner),
  with an optional volume check. Says waiting and how far, triggered with the
  IST time and INR price, expired, or not open yet, and writes trader/entry.json
  for /trader-exit. Long side only. It never places an order. Use when the user
  says "tell me when to get in", "watch RELIANCE", "has it broken out", "did it
  break the opening range", "entry signal", "time my entry", "check my
  watchlist", or after /trader-scanner and /trader-news, before /trader-exit.
argument-hint: "[SYMBOL] [--setup orb|level] [--interval 5m|1m]"
---

# trader-entry

The Entry Timer turns an NSE setup into one moment: the bar that confirms it.
It reads 1-minute or 5-minute bars and waits for each one to finish. A price
that pokes above the high in the middle of a bar is not an entry. A bar that
CLOSES above it is. Then it says the IST time and the INR price, writes them
down for the Exit Planner, and stops. It never buys anything. Day trading
loses most people money, and a clean signal does not change that.

`${CLAUDE_SKILL_DIR}` below is this skill's folder (where this SKILL.md lives).

```bash
python3 "${CLAUDE_SKILL_DIR}/entry.py" check RELIANCE              # 15-minute opening range, 5-minute bars
python3 "${CLAUDE_SKILL_DIR}/entry.py" check RELIANCE --write      # also save trader/entry.json
python3 "${CLAUDE_SKILL_DIR}/entry.py" check RELIANCE --setup level --level 1320.00
python3 "${CLAUDE_SKILL_DIR}/entry.py" check RELIANCE --interval 1m --min-volume-x 1.5
python3 "${CLAUDE_SKILL_DIR}/entry.py" watch RELIANCE --until 15:00
python3 "${CLAUDE_SKILL_DIR}/entry.py" watchlist                   # every hit in trader/watchlist.json
```

Other flags: `--or-minutes N` (default 15), `--json`, `--offline FILE` (a
saved Yahoo `.NS` chart JSON, `.json` or `.json.gz`, or a folder of
`<SYMBOL>.json`), `--now "2026-12-11 10:00"` (IST) to replay a day.

## What it reads and writes

| file | what |
| --- | --- |
| `trader/watchlist.json` | the scanner's hits (`hits[].symbol`), for `watchlist` |
| `trader/config.json` | `no_entries_before` (09:30) and `no_entries_after` (15:00), IST. Optional |
| Yahoo chart API (`.NS`) | today's bars, `range=1d&interval=5m` (or `1m`): free, unofficial, can lag |
| `trader/entry.json` | with `check --write`, or when `watch` triggers: exchange (`NSE`), symbol, setup, status, time, bar, price, level, opening range |

## The rule

- **Opening range (orb).** The high and low of the first 15 minutes of NSE
  continuous trading: the 09:15, 09:20 and 09:25 five-minute bars, or fifteen
  1-minute bars. The level to beat is the range high.
- **Level.** A price you give, like a 20-day high from `/trader-scanner`.
- **The trigger** is the first completed bar after the range that CLOSES
  above the level. A wick above is not a trigger. A close exactly at the
  level is not above it.
- **The time** is that bar's close time in IST (the 09:55 bar closes at
  10:00 AM IST). The price is its close.
- **Only closed bars count.** A bar is closed when the clock passes its start
  plus 5 (or 1) minutes and Yahoo has caught up. Live off-grid ticks are
  dropped.
- **Volume, if you want it.** `--min-volume-x 1.5` also needs the trigger
  bar's volume at 1.5 times the range bars' average.
- **Time limits.** No entries before 09:30 IST or after 15:00 IST (config).
  NSE regular trading closes at 15:30 IST (with the last 30 minutes forming
  the closing VWAP). Weekends and NSE holidays: market closed.

## Steps

1. Get the NSE symbol from the user, or run `entry.py watchlist` after
   `/trader-scanner`. Check `/trader-news` for it first.
2. Run `entry.py check SYMBOL`. Report the status in one line: waiting and
   how far, triggered at what IST time and ₹ price, or expired.
3. To wait for it, run `entry.py watch SYMBOL --until 15:00` in the
   background, or `entry.py check SYMBOL --write` on a `/loop` every 5
   minutes. `watch` never places orders (SEBI 2026 retail-algo rules prohibit
   unattended auto-ordering from loops or schedules).
4. When it triggers, say the time and the price, and that nothing was placed.
   If the trigger is more than a bar old, note that a late entry is a
   different trade.
5. Hand off to `/trader-exit` to set the stop and target BEFORE buying.

## Rules

- Bar by bar on free Yahoo `.NS` 1-minute or 5-minute bars. They are
  unofficial and can lag. Say so when a minute matters.
- A signal is information, not an order, and not a promise.
- Long side only. If the user wants a short, say so explicitly.
- One trigger per setup per day: the first close above.

## What it never does

It never places an order, never sizes a position, never sets the stop (that
is `/trader-exit`), never moves the level after the fact, and never runs
`/trader-broker` from a background watch: nobody is there to say yes.

## Safety

- Education and tooling, not financial advice. A PASS is a rules check, not a recommendation.
- Paper trading by default (`"paper": true`). Going live is the user's own decision, in their own config.
- Nothing in this pack places an order except trader-broker, and only when all three hold: trader-risk
  passed that exact order today, the user typed an explicit yes for that one order in the chat, and the
  user clicked Allow once on Claude's own card because the order tool is set to "Needs approval".
  Never set an order tool to "Always allow", and never place orders from loops or schedules.
- No options, margin, short selling or leverage unless the config allows it and the user confirms.
- Broker keys live in environment variables or the Claude Desktop config, never in the chat.
