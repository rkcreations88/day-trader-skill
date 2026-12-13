---
name: trader-news
description: >-
  NSE News & Corporate Filings Monitor. Tracks breaking news and official NSE
  filings on every Indian stock you watch: Yahoo Finance India headlines (.NS),
  NSE Corporate Announcements RSS (Online_announcements.xml), NSE Board
  Meetings RSS (upcoming results, dividends, fundraising), today's INR price
  move vs previous close, and optional Nifty 50 / Bank Nifty / India VIX
  Market Pulse. Shows only what is new since the last check, newest first, in
  IST, tags each item (earnings, board, analyst, legal, deal, capital, people,
  risk, circuit, regulatory, macro) and never repeats one. Use when the user
  says "any news on RELIANCE", "why is this moving", "what's the news on my
  watchlist", "morning briefing", "pre-market news", "check NSE filings",
  "check board meetings", or after /trader-scanner finds setups.
argument-hint: "[symbols]"
---

# trader-news

A chart can look perfect and still be about to gap on quarterly results, an
NSE board meeting, a SEBI/RBI action or a circuit lock. Before a setup
becomes a trade, this skill reads Yahoo Finance India headlines and official
NSE exchange RSS feeds for every stock on your watchlist and tells you only
what is new, in IST, alongside today's move and optional Nifty/VIX pulse.

Tool in this folder (standard library Python, zero API keys):

```bash
python3 "${CLAUDE_SKILL_DIR}/news.py"                         # watchlist + plan + portfolio
python3 "${CLAUDE_SKILL_DIR}/news.py" --tickers RELIANCE TCS --hours 12 --pulse
python3 "${CLAUDE_SKILL_DIR}/news.py" --no-nse --json
```

## What it reads and writes

| file / feed | what |
| --- | --- |
| `--tickers`, else `trader/watchlist.json` | the scanner's hits (trader-scanner) |
| `trader/universe.txt` | `SYMBOL\|Company Name` mapping so NSE RSS company titles match accurately |
| `trader/plan.json` & `trader/portfolio.json` | planned trade and open holdings |
| Yahoo Finance India RSS | `https://feeds.finance.yahoo.com/rss/2.0/headline?s=<SYM>.NS&region=IN&lang=en-IN` |
| NSE Corporate Announcements RSS | `https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml` |
| NSE Board Meetings RSS | `https://nsearchives.nseindia.com/content/RSS/Board_Meetings.xml` |
| Yahoo Finance `.NS` chart & spark | today's % move from previous close + `--pulse` (`^NSEI`, `^NSEBANK`, `^INDIAVIX`) |
| `trader/state/news.json` | what has been shown (kept 30 days) |

## The rules

- **Headlines are leads, not facts.** Open the story or NSE PDF link before
  reporting it as fact. Quote the source and link it.
- **Exchange filings beat headlines.** If an NSE corporate announcement PDF
  and a media headline disagree, the NSE filing wins.
- **Say what it touches.** Every item lists matched NSE symbols and tags:
  `earnings`, `board`, `analyst`, `legal`, `deal`, `capital`, `people`,
  `risk`, `circuit`, `regulatory` (SEBI, RBI, USFDA, CCI), `macro` (RBI MPC,
  repo rate, FII/DII, Nifty, GST, rupee, crude). Items marked `!` are
  material NSE disclosures or board meetings.
- **MOVING** flags a stock 3% or more from previous close (`--move-pct`).
- **No predictions.** Report what was published and today's move only.

## Steps

1. Run `python3 "${CLAUDE_SKILL_DIR}/news.py" --pulse`. Exit code 1 means
   nothing new.
2. Read `!` NSE filings, board meetings, and any `earnings`, `circuit`,
   `legal`, `regulatory` or `risk` items first.
3. Write a concise brief per symbol: Market Pulse backdrop, what broke with
   source + link, today's INR move, and why it matters to an intraday setup
   (e.g., results board meeting today, ASM/GSM notice, or upper/lower circuit
   risk).
4. Hand off to `/trader-entry` or `/trader-analyst` as needed.

## What it never does

- Never invents headlines, quotes or numbers.
- Never trades on news or tells the user to buy or sell.

## Safety

Education and tooling, not financial advice. This skill only reads and
reports. Nothing places an order except `/trader-broker`, after
`/trader-risk` passes and the user types an explicit yes for that order.
