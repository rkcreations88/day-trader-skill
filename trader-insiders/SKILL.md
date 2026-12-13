---
name: trader-insiders
description: >-
  NSE Bulk/Block Deals, SEBI Insider Disclosures & FII/DII Flows Tracker.
  Reads official public NSE archives (zero API keys): daily Bulk Deals (>0.5%
  equity), Block Deals (institutional block window, min order ₹25 Cr), SEBI PIT
  Insider Trading disclosures (promoters, directors, KMP), SEBI SAST Reg 29
  substantial acquisition filings, and daily NSE Participant-wise Open
  Interest (FII, DII, Pro, Client index-futures long/short % and net
  positioning). Flags deals in stocks you hold or watch, accumulates rolling
  deal history in trader/state/insiders.json, and alerts once per new filing.
  Use when the user says "bulk deals today", "block deals", "insider trades",
  "promoter buying", "SAST filings", "FII DII data", "FII long short ratio",
  "institutional flows", or "run the insiders skill".
argument-hint: "[deals | filings | flows | new] [--symbol SYM]"
---

# trader-insiders

Big institutional and promoter moves leave public footprints on NSE every
day. This skill reads five official public feeds from
`nsearchives.nseindia.com`, flags anything touching your holdings or
watchlist, and summarizes FII/DII positioning so you see the institutional
backdrop before trading.

Everything here is a **public post-trade disclosure**, never inside
information. Bulk and block deals are published after the close (or after
the block window); under SEBI PIT the insider tells the company within 2
trading days and the company tells NSE within 2 more, so a filing can appear
up to ~4 trading days after the trade. Say that plainly every time.

Tool in this folder (standard library Python, zero API keys):

```bash
python3 "${CLAUDE_SKILL_DIR}/insiders.py" deals                          # today's bulk & block deals
python3 "${CLAUDE_SKILL_DIR}/insiders.py" deals --min-value-cr 10        # deals >= ₹10 Cr
python3 "${CLAUDE_SKILL_DIR}/insiders.py" deals --symbol RELIANCE --client GOLDMAN
python3 "${CLAUDE_SKILL_DIR}/insiders.py" filings                        # SEBI PIT + SAST Reg 29
python3 "${CLAUDE_SKILL_DIR}/insiders.py" flows                          # latest FII/DII/Pro/Client OI
python3 "${CLAUDE_SKILL_DIR}/insiders.py" new                            # only unseen items since last check
```

## What it reads and writes

| feed / file | what |
| --- | --- |
| `nsearchives.nseindia.com/content/equities/bulk.csv` | NSE daily Bulk Deals (>0.5% of equity shares) |
| `nsearchives.nseindia.com/content/equities/block.csv` | NSE daily Block Deals (institutional block window, min order ₹25 Cr since Dec 2025) |
| `nsearchives.nseindia.com/content/RSS/Insider_Trading.xml` | SEBI PIT promoter/director/KMP disclosures |
| `nsearchives.nseindia.com/content/RSS/Sast_Regulation29.xml` | SEBI SAST Reg 29 (>=5% or +-2% change) disclosures |
| `nsearchives.nseindia.com/content/nsccl/fao_participant_oi_<DDMMYYYY>.csv` | Daily FII / DII / Pro / Client derivatives open interest |
| `trader/universe.txt` | maps NSE company titles in RSS feeds to canonical NSE symbols |
| `trader/portfolio.json` & `trader/watchlist.json` | flags deals/filings touching stocks you hold or watch (`*`) |
| `trader/state/insiders.json` | seen IDs + rolling history of daily bulk/block CSV snapshots |

## The rules

- **Quote the exchange archive, not rumors.** Report exact deal date,
  symbol, client name, side (`BUY`/`SELL`), quantity, weighted average price,
  and deal value in ₹ Cr.
- **Distinguish deal types.** A `BULK` deal can be an intraday algorithmic
  flip (same client buying and selling the same day); check both sides before
  calling it institutional accumulation. A `BLOCK` deal is a pre-matched
  institutional transfer.
- **FII Index-Futures Long % context.** `flows` prints FII index-futures
  long % alongside net stock futures and index options:
  - `>= 70%`: crowded long (strong trend, watch exhaustion)
  - `55-70%`: net long (constructive)
  - `45-55%`: neutral
  - `25-45%`: net short (cautious / sell-on-rise)
  - `< 25%`: heavily short (elevated short-covering squeeze risk)
- **Daily snapshots accumulate.** Because NSE's `bulk.csv` and `block.csv`
  hold only the latest trading day, running `insiders.py new` daily builds a
  rolling history in `trader/state/insiders.json`.

## Steps

1. Before the 09:15 IST open: run `insiders.py flows` to check yesterday's
   EOD FII/DII positioning, and `insiders.py new` for overnight bulk/block
   deals and SEBI PIT/SAST filings.
2. Highlight any `*`-marked hits touching `trader/watchlist.json` or
   `trader/portfolio.json`, and check whether a bulk buyer also sold the same
   day.
3. A disclosure is a research lead, never an entry signal. If the user wants
   to trade a name, run `/trader-scanner`, `/trader-news`, `/trader-entry`,
   `/trader-exit`, `/trader-timemachine`, `/trader-budget`, `/trader-risk`,
   and `/trader-broker` with their explicit yes.

## What it never does

- Never claims or implies inside information or guaranteed outperformance.
- Never places an order or tells the user to copy an institution or promoter.

## Safety

- Education and tooling, not financial advice. Nothing in this pack is a
  recommendation to buy or sell anything.
- Paper trading by default (`"paper": true` in `trader/config.json`).
- Nothing places an order except `/trader-broker`, and only when all three
  hold: `/trader-risk` passed that exact order today, the user typed an
  explicit yes for that order in the chat, and the broker order tool is set
  to "Needs approval" (never "Always allow", never from loops or schedules
  per SEBI 2026 retail-algo rules).
- No options, margin, shorting or leverage unless the config allows it and
  the user confirms.
- All NSE/SEBI data here is public post-trade disclosure, never inside
  information.
