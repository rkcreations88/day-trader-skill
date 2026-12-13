#!/usr/bin/env python3
"""Earnings & quarterly financials reader for trader-analyst (NSE India).
Standard library only, zero API keys.

Pulls an Indian NSE company's quarterly & annual reported financials from
Yahoo Finance's public fundamentals-timeseries endpoint (<SYMBOL>.NS) and
lays out what changed, quarter by quarter, in INR Crores (1 Cr = 10,000,000
INR) with Indian fiscal-year labels (April-March FY: Q1 Apr-Jun, Q2 Jul-Sep,
Q3 Oct-Dec, Q4 Jan-Mar). Also checks NSE's official RSS feeds for the latest
financial results filing, corporate announcements, and upcoming board meeting
dates.

    python3 facts.py RELIANCE
    python3 facts.py RELIANCE TCS HDFCBANK --quarters 6
    python3 facts.py RELIANCE --json
    python3 facts.py RELIANCE TCS HDFCBANK INFY ICICIBANK --metrics trader/metrics.json

Sources (public, no API key):
  - Yahoo Finance fundamentals timeseries (.NS):
    https://query2.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/<SYM>.NS
  - NSE Official Financial Results RSS:
    https://nsearchives.nseindia.com/content/RSS/Financial_Results.xml
  - NSE Official Board Meetings RSS (upcoming results/dividend meetings):
    https://nsearchives.nseindia.com/content/RSS/Board_Meetings.xml
  - NSE Official Corporate Announcements RSS:
    https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml

Notes on Indian financials:
  - Banks and NBFCs (e.g. HDFCBANK, ICICIBANK, SBIN) do not report gross
    profit or standard operating margin: those columns stay blank (-).
  - Yahoo's public timeseries occasionally omits EPS or older quarters for
    some NSE names; missing values are shown as '-' and never invented.
  - --offline DIR reads timeseries-<SYM>.json, nse-financial-results.xml,
    nse-board-meetings.xml and nse-announcements.xml from DIR.

Numbers only: this tool never says whether a stock is a buy or a sell.
"""

import argparse
import datetime as _dt
import gzip
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

HOSTS = ("query2", "query1")
TS_URL = ("https://%s.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/%s"
          "?type=%s&period1=%d&period2=%d")
NSE_FIN_RSS = "https://nsearchives.nseindia.com/content/RSS/Financial_Results.xml"
NSE_BM_RSS = "https://nsearchives.nseindia.com/content/RSS/Board_Meetings.xml"
NSE_ANN_RSS = "https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml"
UA = "Mozilla/5.0 (compatible; day-trader-skill/2.0-nse; +https://github.com/rkcreations88/day-trader-skill)"
# nsearchives.nseindia.com drops requests whose User-Agent is not a desktop browser.
NSE_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,text/csv,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
STALE_DAYS = 150
CRORE = 1e7  # 1 INR Crore = 10,000,000 INR

TS_TYPES = [
    "quarterlyOperatingRevenue",
    "quarterlyTotalRevenue",
    "quarterlyCostOfRevenue",
    "quarterlyGrossProfit",
    "quarterlyOperatingIncome",
    "quarterlyPretaxIncome",
    "quarterlyNetIncome",
    "quarterlyNetIncomeCommonStockholders",
    "quarterlyDilutedEPS",
    "quarterlyBasicEPS",
    "quarterlyDilutedAverageShares",
    "annualOperatingRevenue",
    "annualTotalRevenue",
    "annualNetIncome",
    "annualDilutedEPS",
]

LEGAL_WORDS = {"limited", "ltd", "pvt", "private", "the"}


class FactsError(Exception):
    pass


# ---------------------------------------------------------------- helpers

def normalize_symbol(sym):
    s = (sym or "").strip().upper()
    for pfx in ("NSE:", "BSE:", "NFO:", "BFO:"):
        if s.startswith(pfx):
            s = s[len(pfx):]
            break
    if s.endswith(".NS") or s.endswith(".BO"):
        s = s[:-3]
    return s


DEFAULT_NSE_NAMES = {
    "ADANIENT": "Adani Enterprises Limited",
    "ADANIPORTS": "Adani Ports and Special Economic Zone Limited",
    "APOLLOHOSP": "Apollo Hospitals Enterprise Limited",
    "ASIANPAINT": "Asian Paints Limited",
    "AXISBANK": "Axis Bank Limited",
    "BAJAJ-AUTO": "Bajaj Auto Limited",
    "BAJAJFINSV": "Bajaj Finserv Limited",
    "BAJFINANCE": "Bajaj Finance Limited",
    "BEL": "Bharat Electronics Limited",
    "BHARTIARTL": "Bharti Airtel Limited",
    "BPCL": "Bharat Petroleum Corporation Limited",
    "BRITANNIA": "Britannia Industries Limited",
    "CAMPUS": "Campus Activewear Limited",
    "CIPLA": "Cipla Limited",
    "CLEAN": "Clean Science and Technology Limited",
    "COALINDIA": "Coal India Limited",
    "DRREDDY": "Dr. Reddy's Laboratories Limited",
    "EICHERMOT": "Eicher Motors Limited",
    "FACT": "The Fertilisers and Chemicals Travancore Limited",
    "GRASIM": "Grasim Industries Limited",
    "HAL": "Hindustan Aeronautics Limited",
    "HCLTECH": "HCL Technologies Limited",
    "HDFCBANK": "HDFC Bank Limited",
    "HDFCLIFE": "HDFC Life Insurance Company Limited",
    "HEROMOTOCO": "Hero MotoCorp Limited",
    "HINDALCO": "Hindalco Industries Limited",
    "HINDUNILVR": "Hindustan Unilever Limited",
    "ICICIBANK": "ICICI Bank Limited",
    "IDEA": "Vodafone Idea Limited",
    "INDUSINDBK": "IndusInd Bank Limited",
    "INFY": "Infosys Limited",
    "ITC": "ITC Limited",
    "JSWSTEEL": "JSW Steel Limited",
    "KOTAKBANK": "Kotak Mahindra Bank Limited",
    "LT": "Larsen & Toubro Limited",
    "M&M": "Mahindra & Mahindra Limited",
    "MARUTI": "Maruti Suzuki India Limited",
    "NESTLEIND": "Nestle India Limited",
    "NTPC": "NTPC Limited",
    "OIL": "Oil India Limited",
    "ONGC": "Oil and Natural Gas Corporation Limited",
    "POWERGRID": "Power Grid Corporation of India Limited",
    "RELIANCE": "Reliance Industries Limited",
    "ROUTE": "Route Mobile Limited",
    "SBILIFE": "SBI Life Insurance Company Limited",
    "SBIN": "State Bank of India",
    "SHRIRAMFIN": "Shriram Finance Limited",
    "STAR": "Strides Pharma Science Limited",
    "SUNPHARMA": "Sun Pharmaceutical Industries Limited",
    "TATACONSUM": "Tata Consumer Products Limited",
    "TATAMOTORS": "Tata Motors Limited",
    "TATASTEEL": "Tata Steel Limited",
    "TCS": "Tata Consultancy Services Limited",
    "TECHM": "Tech Mahindra Limited",
    "TITAN": "Titan Company Limited",
    "TRENT": "Trent Limited",
    "ULTRACEMCO": "UltraTech Cement Limited",
    "WIPRO": "Wipro Limited",
}
_WORD_TICKERS = {
    "OIL", "IDEA", "FACT", "CLEAN", "STAR", "ROUTE", "CAMPUS", "FOCUS", "TRUST",
    "POWER", "GLOBAL", "UNITED", "FINE", "GREEN", "HAPPY", "HOME", "TEAM", "MARKS",
    "PAGE", "METRO", "INDIA", "BANK", "CORP", "CAPITAL",
}


def universe_names(path="trader/universe.txt"):
    out = dict(DEFAULT_NSE_NAMES)
    if path and os.path.isfile(path):
        with open(path, encoding="utf-8", errors="replace") as fh:
            for ln in fh:
                ln = ln.strip()
                if not ln or ln.startswith("#") or "|" not in ln:
                    continue
                sym, name = ln.split("|", 1)
                sym = normalize_symbol(sym)
                if sym and name.strip():
                    out[sym] = name.strip()
    return out


def indian_fiscal(date_str):
    """'2026-09-30' -> 'Q2 FY27' (Indian April-March financial year)."""
    d = _dt.date.fromisoformat(date_str)
    m = d.month
    if 4 <= m <= 6:
        q, fy = 1, d.year + 1
    elif 7 <= m <= 9:
        q, fy = 2, d.year + 1
    elif 10 <= m <= 12:
        q, fy = 3, d.year + 1
    else:
        q, fy = 4, d.year
    return "Q%d FY%02d" % (q, fy % 100)


class Fetcher(object):
    def __init__(self, offline=None, pause=0.15):
        self.offline, self.pause, self._last = offline, pause, 0.0

    def get_bytes(self, url, name):
        if self.offline:
            path = os.path.join(self.offline, name)
            if not os.path.isfile(path):
                raise FactsError("offline: no file %s" % path)
            with open(path, "rb") as fh:
                return fh.read()
        gap = time.time() - self._last
        if gap < self.pause:
            time.sleep(self.pause - gap)
        self._last = time.time()
        headers = dict(NSE_HEADERS) if "nseindia.com" in url else {"User-Agent": UA}
        headers["Accept-Encoding"] = "gzip"
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    data = gzip.decompress(data)
                return data
        except urllib.error.HTTPError as exc:
            raise FactsError("HTTP %s for %s" % (exc.code, url))
        except urllib.error.URLError as exc:
            raise FactsError("could not reach %s: %s" % (url, exc.reason))
        except (http.client.HTTPException, OSError) as exc:
            raise FactsError("could not read %s: %s" % (url, exc or type(exc).__name__))

    def timeseries(self, sym):
        ns = normalize_symbol(sym)
        if self.offline:
            raw = self.get_bytes("", "timeseries-%s.json" % ns)
            return json.loads(raw.decode("utf-8"))
        now_ts = int(time.time()) + 86400
        start_ts = now_ts - 4 * 366 * 86400
        qsym = urllib.parse.quote(ns + ".NS", safe=".")
        types_s = ",".join(TS_TYPES)
        last_err = None
        for host in HOSTS:
            url = TS_URL % (host, qsym, types_s, start_ts, now_ts)
            try:
                raw = self.get_bytes(url, "timeseries-%s.json" % ns)
                return json.loads(raw.decode("utf-8"))
            except FactsError as exc:
                last_err = exc
                if not re.search(r"HTTP (429|5\d\d)", str(exc)):
                    raise
        raise last_err


# ---------------------------------------------------------------- fundamentals analysis

def _date(s):
    return _dt.date.fromisoformat(s)


def extract_series(doc):
    """Yahoo timeseries JSON -> {metric_key: {asOfDate: raw_float}}."""
    res = ((doc or {}).get("timeseries") or {}).get("result")
    if not res:
        err = ((doc or {}).get("timeseries") or {}).get("error") or {}
        raise FactsError("Yahoo timeseries has no data: %s" % (err.get("description") or "unknown symbol"))
    out = {}
    currency = "INR"
    for item in res:
        mtypes = (item.get("meta") or {}).get("type") or []
        if not mtypes:
            continue
        tname = mtypes[0]
        pts = {}
        for entry in item.get(tname) or []:
            if not isinstance(entry, dict):
                continue
            dt = entry.get("asOfDate")
            rv = (entry.get("reportedValue") or {}).get("raw")
            if entry.get("currencyCode"):
                currency = entry["currencyCode"]
            if dt and rv is not None:
                pts[str(dt)] = float(rv)
        if pts:
            out[tname] = pts
    return out, currency


def _pick_series(series_map, keys):
    merged = {}
    used = []
    for k in keys:
        pts = series_map.get(k) or {}
        if not pts:
            continue
        added = False
        for dt, val in pts.items():
            if dt not in merged:
                merged[dt] = val
                added = True
        if added:
            used.append(k)
    return merged, used


def _yoy_match(series_, end, days=365, slack=15):
    target = _date(end) - _dt.timedelta(days=days)
    best = None
    for e in series_:
        gap = abs((_date(e) - target).days)
        if gap <= slack and (best is None or gap < best[0]):
            best = (gap, e)
    return series_[best[1]] if best else None


def pct(a, b):
    if a is None or b in (None, 0):
        return None
    return round(100.0 * (a - b) / abs(b), 1)


def margin(part, whole):
    if part is None or not whole:
        return None
    return round(100.0 * part / whole, 1)


def _pick_series_with_source(series_map, keys):
    merged, src, used = {}, {}, []
    for k in keys:
        pts = series_map.get(k) or {}
        if not pts:
            continue
        added = False
        for dt, val in pts.items():
            if dt not in merged:
                merged[dt] = val
                src[dt] = k
                added = True
        if added:
            used.append(k)
    return merged, src, used


def _consistent_ttm(candidates, latest_end):
    """Return 4-quarter sum only when a single consistent series covers 4 quarters ending at latest_end."""
    for pts in candidates:
        if not pts:
            continue
        last4 = sorted(d for d in pts if d <= latest_end)[-4:]
        if len(last4) == 4 and last4[-1] == latest_end and (_date(last4[-1]) - _date(last4[0])).days < 320:
            return sum(pts[e] for e in last4)
    return None


def analyse(doc, symbol, quarters=6, name=None):
    """Build quarterly table, TTM totals, margins and YoY growth in INR."""
    series_map, currency = extract_series(doc)
    rev_keys = ("quarterlyOperatingRevenue", "quarterlyTotalRevenue")
    ni_keys = ("quarterlyNetIncome", "quarterlyNetIncomeCommonStockholders")
    rev, rev_src, rev_used = _pick_series_with_source(series_map, rev_keys)
    cor, _, _ = _pick_series_with_source(series_map, ("quarterlyCostOfRevenue",))
    gp_s, _, _ = _pick_series_with_source(series_map, ("quarterlyGrossProfit",))
    oi_s, _, _ = _pick_series_with_source(series_map, ("quarterlyOperatingIncome",))
    ni_s, ni_src, ni_used = _pick_series_with_source(series_map, ni_keys)
    dil_eps = dict(series_map.get("quarterlyDilutedEPS") or {})
    bas_eps = dict(series_map.get("quarterlyBasicEPS") or {})
    shares_s, _, _ = _pick_series_with_source(series_map, ("quarterlyDilutedAverageShares",))

    # Derive diluted EPS when net income and diluted share count exist (consistent with diluted EPS)
    for dt, ni in ni_s.items():
        if dt not in dil_eps and dt in shares_s and shares_s[dt] > 0:
            dil_eps[dt] = ni / shares_s[dt]
    eps_s, eps_src, _ = _pick_series_with_source(
        {"diluted": dil_eps, "basic": bas_eps}, ("diluted", "basic"))

    if not rev and not ni_s:
        raise FactsError("no quarterly revenue or net income found for %s" % symbol)

    ends = sorted(set(rev) | set(ni_s), reverse=True)[:quarters]
    rows = []
    for end in ends:
        r = rev.get(end)
        gp = gp_s.get(end)
        if gp is None and r is not None and end in cor:
            gp = r - cor[end]
        oi = oi_s.get(end)
        ni = ni_s.get(end)
        eps = eps_s.get(end)
        prior_r = _yoy_match(series_map.get(rev_src[end]) or {}, end) if end in rev_src else None
        prior_ni = _yoy_match(series_map.get(ni_src[end]) or {}, end) if end in ni_src else None
        eps_pool = dil_eps if eps_src.get(end) == "diluted" else (bas_eps if eps_src.get(end) == "basic" else {})
        prior_eps = _yoy_match(eps_pool, end) if eps is not None else None
        rows.append({
            "end": end,
            "fiscal": indian_fiscal(end),
            "revenue": r,
            "gross_profit": gp,
            "operating_income": oi,
            "net_income": ni,
            "eps_diluted": round(eps, 2) if eps is not None else None,
            "gross_margin": margin(gp, r),
            "operating_margin": margin(oi, r),
            "net_margin": margin(ni, r),
            "revenue_yoy": pct(r, prior_r),
            "net_income_yoy": pct(ni, prior_ni),
            "eps_yoy": pct(eps, prior_eps),
        })

    latest_end = ends[0]
    ttm = {}
    rev_ttm = _consistent_ttm([series_map.get(k) for k in rev_keys], latest_end)
    if rev_ttm is not None:
        ttm["revenue"] = rev_ttm
    ni_ttm = _consistent_ttm([series_map.get(k) for k in ni_keys], latest_end)
    if ni_ttm is not None:
        ttm["net_income"] = ni_ttm
    eps_ttm = _consistent_ttm([dil_eps, bas_eps], latest_end)
    if eps_ttm is not None:
        ttm["eps_diluted"] = round(eps_ttm, 2)

    # Also record latest annual figures if available (helpful when quarterly history is short, e.g. banks)
    ann_rev, _ = _pick_series(series_map, ("annualOperatingRevenue", "annualTotalRevenue"))
    ann_ni, _ = _pick_series(series_map, ("annualNetIncome",))
    annual = []
    for end in sorted(set(ann_rev) | set(ann_ni), reverse=True)[:3]:
        annual.append({"end": end, "fy": "FY%02d" % (_date(end).year % 100),
                       "revenue": ann_rev.get(end), "net_income": ann_ni.get(end)})

    return {
        "symbol": symbol,
        "exchange": "NSE",
        "entity": name or symbol,
        "currency": currency,
        "rows": rows,
        "ttm": ttm,
        "annual": annual,
        "fields_used": {"revenue": rev_used, "net_income": ni_used},
    }


def ist_today():
    return (_dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(hours=5, minutes=30)).date()


def stale_note(result, today=None):
    """A note when Yahoo's newest quarter is older than the next one SEBI LODR requires to be filed.

    Quarterly results are due within 45 days of quarter end (60 for Q4), so 150 days after a
    quarter ends the following quarter's results are always out.
    """
    if not result["rows"]:
        return None
    latest = result["rows"][0]
    age = ((today or ist_today()) - _date(latest["end"])).days
    if age <= STALE_DAYS:
        return None
    return ("Yahoo's figures stop at %s (ended %s, %d days ago): newer quarterly results are already filed "
            "under SEBI LODR (45 days, 60 for Q4). Read the latest NSE financial results before using these."
            % (latest["fiscal"], latest["end"], age))


def changes(result):
    """Plain sentences: what changed in the latest Indian fiscal quarter."""
    rows = result["rows"]
    if not rows:
        return []
    cur = rows[0]
    prev = rows[1] if len(rows) > 1 else None
    out = []

    def cr(v):
        return "n/a" if v is None else "\u20b9%s Cr" % "{:,.0f}".format(v / CRORE)

    line = "%s (ended %s): revenue %s" % (cur["fiscal"], cur["end"], cr(cur["revenue"]))
    if cur["revenue_yoy"] is not None:
        line += " (%+.1f%% YoY)" % cur["revenue_yoy"]
    line += ", net profit %s" % cr(cur["net_income"])
    if cur["net_income_yoy"] is not None:
        line += " (%+.1f%% YoY)" % cur["net_income_yoy"]
    if cur["eps_diluted"] is not None:
        line += ", EPS \u20b9%.2f" % cur["eps_diluted"]
        if cur["eps_yoy"] is not None:
            line += " (%+.1f%% YoY)" % cur["eps_yoy"]
    out.append(line + ".")
    for key, label in (("gross_margin", "Gross margin"), ("operating_margin", "Operating margin"),
                       ("net_margin", "Net margin")):
        if cur[key] is None:
            continue
        s = "%s %.1f%%" % (label, cur[key])
        if prev and prev[key] is not None:
            s += " (%+.1f pts QoQ)" % (cur[key] - prev[key])
        out.append(s + ".")
    if cur["net_income"] is not None and cur["operating_income"] is not None \
            and cur["net_income"] > cur["operating_income"]:
        out.append("Net profit is above operating profit: includes other income or one-off tax/mark items. "
                   "Check the NSE financial results PDF before reading it as core growth.")
    if prev and cur["revenue"] is not None and prev["revenue"]:
        out.append("Revenue %+.1f%% QoQ vs %s (compare YoY first for seasonal businesses)."
                   % (pct(cur["revenue"], prev["revenue"]), prev["fiscal"]))
    if cur["eps_diluted"] is None:
        out.append("Diluted EPS was not returned by Yahoo's free timeseries for %s: check the NSE results PDF."
                   % result["symbol"])
    return out


# ---------------------------------------------------------------- NSE official RSS filings

def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _text(el, name):
    for c in el.iter():
        if _local(c.tag) == name:
            return (c.text or "").strip()
    return ""


def _norm_company(text):
    """Exact-match key for a company name: drop only legal-form words (Limited, Ltd, Pvt, The).

    Words like India, Indian, Bank or Industries are kept: "Bank of India", "State Bank of India"
    and "Indian Bank" are different companies.
    """
    s = (text or "").lower().replace("&", " and ")
    return " ".join(w for w in re.sub(r"[^a-z0-9]+", " ", s).split() if w not in LEGAL_WORDS)


def _rss_matches(title, desc, link, sym, company_name):
    link_up = (link or "").upper()
    fname = os.path.basename(urllib.parse.urlparse(link or "").path).upper()
    if fname.startswith(sym + "_") or ("/" + sym + "_") in link_up:
        return True
    title_norm = _norm_company(title)
    eff_name = company_name or DEFAULT_NSE_NAMES.get(sym)
    if eff_name:
        cn = _norm_company(eff_name)
        return bool(cn and cn == title_norm)
    if title_norm and title_norm == sym.lower():
        return True
    return len(sym) >= 4 and sym not in _WORD_TICKERS and bool(
        re.search(r"(?<![A-Z0-9&-])%s(?![A-Z0-9&-])" % re.escape(sym), (title or "").upper()))


def parse_nse_feed(data, sym, company_name):
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return []
    hits = []
    for it in root.iter("item"):
        title = _text(it, "title")
        desc = _text(it, "description")
        link = _text(it, "link")
        pub = _text(it, "pubDate")
        if _rss_matches(title, desc, link, sym, company_name):
            hits.append({"title": title, "description": desc, "pub_date": pub, "link": link})
    return hits


def fetch_nse_filings(fetcher, sym, company_name, cache):
    """Fetch & match NSE Financial Results, Board Meetings and Corporate Announcements RSS."""
    feeds = (
        ("financial_results", NSE_FIN_RSS, "nse-financial-results.xml"),
        ("board_meetings", NSE_BM_RSS, "nse-board-meetings.xml"),
        ("announcements", NSE_ANN_RSS, "nse-announcements.xml"),
    )
    out = {}
    for key, url, fname in feeds:
        if key not in cache:
            try:
                cache[key] = fetcher.get_bytes(url, fname)
            except FactsError:
                cache[key] = None
        raw = cache[key]
        out[key] = parse_nse_feed(raw, sym, company_name)[:3] if raw else []
    return out


# ---------------------------------------------------------------- output

def _cr(v):
    if v is None:
        return "-"
    return "{:,.0f}".format(v / CRORE)


def _p(v):
    return "-" if v is None else "%+.1f%%" % v if v < 0 or v > 0 else "0.0%"


def _pm(v):
    return "-" if v is None else "%.1f%%" % v


def render(symbol, result, filings):
    out = ["%s (NSE: %s). INR Crores (\u20b9 Cr) except EPS (\u20b9). Source: Yahoo Finance .NS fundamentals." % (
        result["entity"], symbol), ""]
    out.append("%-11s %-9s %10s %8s %7s %7s %7s %10s %8s %7s" % (
        "quarter end", "fiscal", "rev (Cr)", "rev yoy", "gross", "oper", "net",
        "PAT (Cr)", "EPS", "EPS yoy"))
    for r in result["rows"]:
        out.append("%-11s %-9s %10s %8s %7s %7s %7s %10s %8s %7s" % (
            r["end"], r["fiscal"][:9], _cr(r["revenue"]), _p(r["revenue_yoy"]),
            _pm(r["gross_margin"]), _pm(r["operating_margin"]), _pm(r["net_margin"]),
            _cr(r["net_income"]), "-" if r["eps_diluted"] is None else "%.2f" % r["eps_diluted"],
            _p(r["eps_yoy"])))
    t = result["ttm"]
    if t:
        out.append("")
        out.append("Last 4 quarters (TTM): revenue %s, net profit %s, EPS %s." % (
            ("\u20b9" + _cr(t.get("revenue")) + " Cr") if t.get("revenue") is not None else "-",
            ("\u20b9" + _cr(t.get("net_income")) + " Cr") if t.get("net_income") is not None else "-",
            ("\u20b9%.2f" % t["eps_diluted"]) if t.get("eps_diluted") is not None else "-"))
    elif result.get("annual"):
        a0 = result["annual"][0]
        out.append("")
        out.append("Latest full year (%s ended %s): revenue %s, net profit %s." % (
            a0["fy"], a0["end"],
            ("\u20b9" + _cr(a0.get("revenue")) + " Cr") if a0.get("revenue") is not None else "-",
            ("\u20b9" + _cr(a0.get("net_income")) + " Cr") if a0.get("net_income") is not None else "-"))
    if result.get("stale_note"):
        out.append("")
        out.append("STALE: " + result["stale_note"])
    out.append("")
    out.append("What changed:")
    for line in changes(result):
        out.append("  - " + line)
    if filings:
        bm = filings.get("board_meetings") or []
        fr = filings.get("financial_results") or []
        an = filings.get("announcements") or []
        if bm or fr or an:
            out.append("")
        for m in bm:
            out.append("NSE Board Meeting: %s (%s)  %s" % (m["description"][:140], m["pub_date"], m["link"]))
        for f in fr:
            out.append("NSE Financial Result filing: %s (%s)  %s" % (f["description"][:140], f["pub_date"], f["link"]))
        for a in an[:2]:
            out.append("NSE Announcement: %s (%s)  %s" % (a["description"][:140], a["pub_date"], a["link"]))
    out.append("")
    out.append("Numbers only, not financial advice. Confirm latest results against the NSE corporate filing PDF.")
    return "\n".join(out) + "\n"


def metrics_row(symbol, result):
    rows = result["rows"]
    cur = rows[0] if rows else {}
    t = result["ttm"]
    return {
        "symbol": symbol, "exchange": "NSE", "name": result["entity"],
        "period_end": cur.get("end"), "fiscal": cur.get("fiscal"),
        "revenue_ttm_inr": t.get("revenue"),
        "revenue_ttm_cr": round(t["revenue"] / CRORE, 1) if t.get("revenue") is not None else None,
        "net_income_ttm_inr": t.get("net_income"),
        "net_income_ttm_cr": round(t["net_income"] / CRORE, 1) if t.get("net_income") is not None else None,
        "eps_ttm": t.get("eps_diluted"),
        "revenue_growth_yoy": cur.get("revenue_yoy"),
        "net_income_growth_yoy": cur.get("net_income_yoy"),
        "eps_growth_yoy": cur.get("eps_yoy"),
        "gross_margin": cur.get("gross_margin"),
        "operating_margin": cur.get("operating_margin"),
        "net_margin": cur.get("net_margin"),
        "source": "Yahoo Finance .NS fundamentals + NSE RSS",
        "stale_note": result.get("stale_note"),
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("tickers", nargs="*", help="NSE symbols, e.g. RELIANCE TCS HDFCBANK")
    ap.add_argument("--quarters", type=int, default=6)
    ap.add_argument("--universe", default="trader/universe.txt", help="SYMBOL|Name list for NSE RSS matching")
    ap.add_argument("--no-filings", action="store_true", help="skip NSE RSS filing links")
    ap.add_argument("--metrics", metavar="FILE", help="merge a row per symbol into this JSON")
    ap.add_argument("--offline", metavar="DIR")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--today", help="YYYY-MM-DD IST date for the staleness check (default: today IST)")
    args = ap.parse_args(argv)
    if not args.tickers:
        ap.print_help()
        return 2
    try:
        today = _dt.date.fromisoformat(args.today) if args.today else ist_today()
    except ValueError:
        ap.error("--today wants YYYY-MM-DD")
    names = universe_names(args.universe)
    fetcher = Fetcher(offline=args.offline)
    rss_cache = {}
    results, rows, failed = [], [], 0
    for t in args.tickers:
        sym = normalize_symbol(t)
        cname = names.get(sym)
        try:
            doc = fetcher.timeseries(sym)
            result = analyse(doc, sym, quarters=args.quarters, name=cname)
            result["stale_note"] = stale_note(result, today)
            filings = None if args.no_filings else fetch_nse_filings(fetcher, sym, cname, rss_cache)
        except FactsError as exc:
            print("facts: %s: %s" % (sym, exc), file=sys.stderr)
            failed += 1
            continue
        results.append({"symbol": sym, "result": result, "filings": filings, "changes": changes(result)})
        rows.append(metrics_row(sym, result))
        if not args.json:
            sys.stdout.write(render(sym, result, filings))
            sys.stdout.write("\n")
    if args.json:
        print(json.dumps(results, indent=2))
    if args.metrics and rows:
        existing = {}
        if os.path.isfile(args.metrics):
            with open(args.metrics, encoding="utf-8") as fh:
                for r in json.load(fh).get("companies", []):
                    key = r.get("symbol") or r.get("ticker")
                    if key:
                        existing[key] = r
        for r in rows:
            existing[r["symbol"]] = r
        folder = os.path.dirname(args.metrics)
        if folder:
            os.makedirs(folder, exist_ok=True)
        with open(args.metrics, "w", encoding="utf-8") as fh:
            json.dump({"as_of": today.isoformat(), "exchange": "NSE", "currency": "INR",
                       "companies": sorted(existing.values(), key=lambda r: r.get("symbol") or r.get("ticker") or "")},
                      fh, indent=2)
            fh.write("\n")
        if not args.json:
            print("wrote %s (%d companies)" % (args.metrics, len(existing)))
    return 0 if results and not failed else (1 if results else 2)


if __name__ == "__main__":
    sys.exit(main())
