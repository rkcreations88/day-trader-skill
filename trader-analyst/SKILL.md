---
name: trader-analyst
description: >-
  NSE Earnings & Quarterly Financials Analyst. Reads an Indian NSE company's
  reported quarterly and annual numbers from Yahoo Finance .NS fundamentals
  timeseries and pairs them with official NSE RSS feeds (Financial Results,
  Board Meetings, Corporate Announcements). Displays revenue, gross/operating/
  net margins, net profit (PAT) in INR Crores (₹ Cr), EPS and YoY/QoQ growth
  using Indian April-March fiscal quarters (Q1-Q4 FY). Reads an earnings call
  transcript or NSE results PDF when pasted. Use when the user says "how did
  Reliance's earnings look", "analyze TCS results", "what changed this
  quarter", "check Q2 results", "compare margins", "does it report this week",
  or before trading an NSE stock around its quarterly results.
argument-hint: "[symbols]"
---

# trader-analyst

Quarterly results move Indian stocks more than almost anything else on the
calendar. This skill reads an NSE company's reported financials in **INR
Crores (₹ Cr)** with Indian April-March fiscal labels (`Q1` Apr-Jun, `Q2`
Jul-Sep, `Q3` Oct-Dec, `Q4` Jan-Mar), pairs them with official NSE RSS filing
and board-meeting links, and sums up plainly what changed.

Tool in this folder (standard library Python, zero API keys):

```bash
python3 "${CLAUDE_SKILL_DIR}/facts.py" RELIANCE
python3 "${CLAUDE_SKILL_DIR}/facts.py" RELIANCE TCS HDFCBANK --quarters 6 --metrics trader/metrics.json
python3 "${CLAUDE_SKILL_DIR}/facts.py" INFY --json
```

## What it reads and writes

- **Yahoo Finance `.NS` fundamentals timeseries**: quarterly & annual
  operating revenue, cost of revenue, gross profit, operating income, net
  profit (PAT), and diluted EPS when published.
- **NSE Official RSS feeds**: `Financial_Results.xml`, `Board_Meetings.xml`
  (flags upcoming result dates!), and `Online_announcements.xml`, matched by
  both NSE symbol and `trader/universe.txt` company name.
- **Writes `trader/metrics.json`** with `--metrics`: one row per company
  (TTM revenue & PAT in INR and ₹ Cr, margins, YoY growth).
- **Con-call transcripts / NSE result PDFs**: if the user pastes a transcript
  or Ind-AS result filing, sum up management commentary (guidance, margins,
  demand, capex, one-offs).

## The rules

- **Reported numbers first, in ₹ Cr.** Never invent a number Yahoo's free
  timeseries does not have. When EPS or older bank quarters are missing, say
  `-` and point to the NSE financial results PDF.
- **Banks & NBFCs.** HDFC Bank, ICICI Bank, SBI and NBFCs report Net Interest
  Income rather than gross margin; blank (`-`) is normal, not zero.
- **Compare YoY first.** Indian sectors (autos, retail, cement, IT) are
  seasonal; always check same-quarter-last-year alongside QoQ.
- **Flag other income / one-offs.** When net profit (PAT) exceeds operating
  profit, non-core other income or tax credits are inside it.
- **Results-date risk.** If an NSE Board Meeting for financial results falls
  inside the trade window, flag gap risk before `/trader-exit`.

## Steps

1. Run `facts.py SYMBOL` (or multiple symbols from `trader/watchlist.json`).
2. Check any linked NSE Board Meeting or Financial Result PDF for context.
3. Summarize in plain words: latest Indian FY quarter (revenue & PAT in ₹ Cr,
   YoY growth), margin trend, unusual items, and upcoming results window.
   If the output has a `STALE:` line (Yahoo's newest quarter ended over 150
   days ago, so newer results are already filed under SEBI LODR), say so first
   and point to the NSE financial results instead of presenting it as latest.

## What it never does

- Never calls a stock cheap, expensive, a buy or a sell.
- Never fabricates missing EPS, margins or guidance.

## Safety

Education and tooling, not financial advice. This skill only reads public
financials and filings. Nothing places an order except `/trader-broker`,
after `/trader-risk` passes and the user types an explicit yes for that order.
