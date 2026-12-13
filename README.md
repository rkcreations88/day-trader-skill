# The Day Trader skill (NSE India)

11 Claude skills for NSE (India) day trading: scan thousands of Indian charts, check Nifty/India VIX pulse, track NSE filings and FII/DII flows, compute exact Indian charges, and replay 10,000 sessions before risking a rupee.

Free, MIT, no signup, no API key. Every tool is standard-library Python 3.8+
reading verified public data: Yahoo Finance `.NS` charts/fundamentals and
official NSE archives (`nsearchives.nseindia.com` equity lists, corporate
announcements, board meetings, financial results, bulk/block deals, SEBI PIT
& SAST Reg 29 RSS, and daily FII/DII participant OI).

No trade goes through until you say yes. Nothing in this pack can place an
order on its own. Local paper trading (`"paper": true`) is the default.

> Adapted for the Indian equity market (NSE) from
> [Jakeschincariol/day-trader-skill](https://github.com/Jakeschincariol/day-trader-skill) (MIT).

## Install

Paste this into Claude:

```
https://github.com/rkcreations88/day-trader-skill

install skill
```

Or as a plugin, in Claude Code:

```
/plugin marketplace add rkcreations88/day-trader-skill
/plugin install day-trader-skill@day-trader-skill
```

Copy the skill folders directly if you want plain `/trader-scanner` commands:

```bash
git clone https://github.com/rkcreations88/day-trader-skill.git
cp -r day-trader-skill/trader-* ~/.claude/skills/
```

The tools need Python 3.8 or newer. Nothing to `pip install`, and no API keys
are needed for scanning, news, earnings, institutional flows, or paper trading.

## The eleven

| command | job | what it does |
| --- | --- | --- |
| `/trader-scanner` | NSE Chart Scanner | Scans NSE `EQ` equities (or Nifty 50/500) for daily setups and 5-minute ORBs (`09:15-15:30 IST`), plus Nifty 50 / Bank Nifty / India VIX Market Pulse. |
| `/trader-news` | NSE News & Filings | Tracks Yahoo Finance India headlines (`.NS`), NSE Corporate Announcements & Board Meetings RSS, today's % move, and optional Market Pulse in IST. |
| `/trader-entry` | NSE Entry Timer | Watches an NSE setup bar by bar (`09:15-15:30 IST`) and calls the exact closed-bar trigger. |
| `/trader-exit` | NSE Exit Planner | Sets stop and target before entry, rounded to valid NSE ticks (price bands: `₹0.01` < ₹250, `₹0.05` to ₹1,000, `₹0.10` to ₹5,000, `₹0.50` to ₹10,000), with `flat_by: 15:15 IST`. |
| `/trader-timemachine` | Time Machine | Replays the rest of the 75-bar NSE session 10,000 times from the stock's last 60 days plus real history before you risk a rupee. |
| `/trader-budget` | Budget & Indian Charges | Sizes whole NSE shares to your INR budget and max loss, and computes exact 2026 MIS/CNC charges (STT, brokerage, NSE txn, SEBI, stamp, 18% GST), breakeven and net R:R. |
| `/trader-risk` | NSE Risk Manager | Checks INR limits, gross & net R:R after charges, NSE F&O blocking, IST entry window (`09:30-15:00`), NSE holidays, and SEBI 2026 guardrails. |
| `/trader-broker` | Order Executor (Kite + Paper) | Local paper-trading ledger by default (`"paper": true`); Zerodha Kite MCP support (hosted read-only+GTT vs self-hosted MIS) with strict 3-gate approval and MIS non-OCO safeguard. |
| `/trader-alerts` | NSE Price Alerts & Clock | IST NSE clock (2026-2027 holidays), delayed Yahoo `.NS` quotes, stop/target/15:15 flat-by and 09:15 opening bell alerts. |
| `/trader-analyst` | NSE Earnings Analyst | Quarterly & annual financials in **₹ Cr** with Indian FY quarters (`Q1-Q4 FY`) plus official NSE Financial Results & Board Meetings RSS. |
| `/trader-insiders` | Bulk/Block, SEBI & FII/DII Flows | Reads NSE daily Bulk/Block Deals, SEBI PIT Insider & SAST Reg 29 disclosures, and daily FII/DII/Pro/Client derivatives Participant OI. |

## How to use it

Everything lands in a `trader/` folder in your project, and each skill reads
what the previous one wrote:

```
scanner (pulse + daily/orb) -> news -> entry -> exit -> timemachine -> budget -> risk -> broker
alerts: stop, target, flat by 15:15 IST (ahead of ~15:20 broker MIS auto-square-off)
news / analyst / insiders (bulk/block deals, SEBI PIT/SAST, FII/DII participant OI)
```

## The tools

All standard-library Python 3.8+.

```bash
python3 trader-scanner/scan.py universe --index nifty500               # NSE EQ universe -> trader/universe.txt
python3 trader-scanner/scan.py pulse                                   # Nifty 50, Bank Nifty, India VIX regime
python3 trader-scanner/scan.py daily                                   # pre-market NSE setups
python3 trader-scanner/scan.py orb --at 10:00                          # opening-range breakouts (IST)
python3 trader-news/news.py --tickers RELIANCE TCS --hours 12 --pulse  # Yahoo IN + NSE RSS + moves
python3 trader-entry/entry.py check RELIANCE --setup orb               # waiting / triggered / expired
python3 trader-entry/entry.py watch RELIANCE --until 15:00             # bar by bar until trigger
python3 trader-exit/exit.py plan --stop or-mid --target 1R --write     # NSE tick-rounded -> trader/plan.json
python3 trader-timemachine/timemachine.py run --until 15:15 --write    # 10,000 75-bar replays + history
python3 trader-timemachine/replay.py fetch --symbols RELIANCE,TCS,INFY # 1-week offline NSE replay bundle
python3 trader-timemachine/replay.py run --speed 60 --mode interactive # real-time/accelerated 5-day pipeline audit
python3 trader-budget/size.py --write                                  # INR size + exact charges -> trader/orders.json
python3 trader-risk/check.py                                           # PASS / BLOCK per NSE order
python3 trader-broker/ticket.py show                                   # tickets (paper ledger or Kite JSON)
python3 trader-alerts/alerts.py clock                                  # NSE IST clock & next open
python3 trader-alerts/alerts.py add --from-plan                        # stop, target, 15:15 flat-by
python3 trader-analyst/facts.py RELIANCE TCS HDFCBANK                  # ₹ Cr quarters, Indian FY, NSE RSS
python3 trader-insiders/insiders.py deals --min-value-cr 10            # NSE Bulk & Block Deals
python3 trader-insiders/insiders.py flows                              # FII / DII / Pro / Client Participant OI
```

```bash
python3 -m unittest discover -s tests -v
```

All tests run 100% offline against real NSE fixtures.

## Fine print

**Not financial advice.** This is educational software that reads public NSE
and Yahoo data and does arithmetic. It is not SEBI-registered investment
advice. Most retail day traders lose money (SEBI's study found ~91% of
individual F&O traders lost money). Decide for yourself and consult a
SEBI-registered advisor or Chartered Accountant where needed.

**No trade goes through until you say yes (SEBI 2026 retail-algo guardrails).**
Only `/trader-broker` can lead to an order, and only after `/trader-risk`
passes that exact order today, you type an explicit `yes` for that single
order in chat, and (in live mode) you click Allow once on Claude's permission
card. Never set broker order tools to "Always allow", and **never run order
placement from loops, cron, or unattended schedules**.

**Local paper trading first.** `"paper": true` is the default in
`trader-budget/config.example.json`. Because Zerodha Kite has no free paper
sandbox API, paper mode uses a local simulated ledger and never calls live
Kite MCP tools. For live Zerodha Kite MCP, hosted `https://mcp.kite.trade/mcp`
is read-only plus `CNC` GTT orders only; live regular `MIS` orders require
self-hosting `zerodha/kite-mcp-server` with Kite Connect Personal and a
registered static IP (SEBI April 2026 rule).

**NSE MIS exit safeguard.** Zerodha Kite does not offer atomic MIS Bracket
Orders (BO/CO). When both an `SL` stop-loss and a `LIMIT` target are open in
`MIS`, they are **not** OCO: cancel the opposite leg immediately on fill so
you never open an unintended short. Flatten by `15:15 IST` ahead of broker
MIS auto-square-off (~15:20 IST) and mind NSE's 15:00-15:30 closing VWAP
window, `T+1` settlement, ASM/GSM surveillance, and daily circuit bands
(5%/10%/20%) where a stop order cannot fill.

**The data is free and unofficial.** Yahoo Finance `.NS` endpoints can lag or
rate-limit; `nsearchives.nseindia.com` CSV/RSS feeds are end-of-day or
periodic snapshots. Always verify live prices and positions in your broker
before acting.

**Indian taxes.** Intraday equity trading profit/loss is treated as
speculative business income (ITR-3), while equity delivery falls under
STCG/LTCG. Nothing here is tax advice; confirm with a CA.

## Files

```
trader-scanner/     SKILL.md, scan.py
trader-news/        SKILL.md, news.py
trader-entry/       SKILL.md, entry.py
trader-exit/        SKILL.md, exit.py
trader-timemachine/ SKILL.md, timemachine.py, replay.py, index_momentum.py, stocks_in_play.py, validate.py, momentum_core.py
trader-risk/        SKILL.md, check.py
trader-budget/      SKILL.md, size.py, config.example.json, targets.example.json
trader-broker/      SKILL.md, ticket.py, claude_desktop_config.example.json
trader-alerts/      SKILL.md, alerts.py, alerts.example.json
trader-analyst/     SKILL.md, facts.py, metrics.example.json
trader-insiders/    SKILL.md, insiders.py
tests/              unittest suite + offline NSE fixtures
```

MIT. Adapted for NSE India from [Jake Schincariol](https://opusjake.ai)'s `day-trader-skill`.
