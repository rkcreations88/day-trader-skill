#!/usr/bin/env python3
"""News & NSE Corporate Announcements monitor for trader-news (India). Standard
library only.

Watches Yahoo Finance India headlines and NSE official corporate filings
(Online Announcements + Board Meetings RSS) for the NSE stocks you watch or
hold, prints only what is new since the last check (newest first, in IST),
alongside today's % move and optional Nifty/Bank Nifty/India VIX Market Pulse.

    python3 news.py                                  # watchlist + plan + portfolio symbols
    python3 news.py --tickers RELIANCE TCS INFY
    python3 news.py --tickers RELIANCE --pulse       # include Nifty 50 / Bank Nifty / India VIX
    python3 news.py --tickers RELIANCE --all --hours 72
    python3 news.py --no-nse                         # headlines only
    python3 news.py --no-moves                       # skip the price line per symbol

Sources (all public, no API key):
  - Yahoo Finance India headline RSS:
    https://feeds.finance.yahoo.com/rss/2.0/headline?s=<SYM>.NS&region=IN&lang=en-IN
  - NSE Official Corporate Announcements RSS:
    https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml
  - NSE Official Board Meetings RSS (upcoming results/dividend/fundraise):
    https://nsearchives.nseindia.com/content/RSS/Board_Meetings.xml
  - Yahoo Finance chart (.NS) for today's move vs previous close
  - Optional --pulse: Yahoo spark for ^NSEI, ^NSEBANK, ^INDIAVIX

Times print in IST (UTC+05:30). State: trader/state/news.json remembers what
you have seen (30 days), so each item shows once. Offline: --offline DIR reads
yahoo-<SYM>.xml, chart-<SYM>.json, nse-announcements.xml, nse-board-meetings.xml
and pulse.json from DIR.

Headlines are leads, not facts: open the story or NSE PDF before acting, and
treat nothing here as advice.
"""

import argparse
import datetime as _dt
import email.utils
import gzip
import hashlib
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

YAHOO = "https://feeds.finance.yahoo.com/rss/2.0/headline?s=%s&region=IN&lang=en-IN"
CHART = "https://%s.finance.yahoo.com/v8/finance/chart/%s?range=1d&interval=5m"
SPARK = "https://%s.finance.yahoo.com/v7/finance/spark?symbols=%s&range=5d&interval=1d"
NSE_ANN_RSS = "https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml"
NSE_BM_RSS = "https://nsearchives.nseindia.com/content/RSS/Board_Meetings.xml"
BROWSER_UA = "Mozilla/5.0 (compatible; day-trader-skill/2.0-nse; +https://github.com/rkcreations88/day-trader-skill)"
# nsearchives.nseindia.com drops requests whose User-Agent is not a desktop browser.
NSE_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,text/csv,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
IST_OFFSET = _dt.timedelta(hours=5, minutes=30)
IST_TZ = _dt.timezone(IST_OFFSET)
KEEP_DAYS = 30
MOVE_PCT = 3.0  # a stock this far from yesterday's close is flagged as moving

PULSE_INDICES = [
    ("^NSEI", "Nifty 50"),
    ("^NSEBANK", "Bank Nifty"),
    ("^INDIAVIX", "India VIX"),
]

IMPORTANT_NSE_RX = re.compile(
    r"financial results|outcome of board meeting|board meeting|acquisition|merger|amalgamation|"
    r"resignation|change in management|key managerial|kmp|dividend|bonus|split|rights issue|"
    r"buyback|fund raising|qip|preferential|pledge|sebi|rbi|delisting|insolvency|cirp|"
    r"default|fraud|circuit|asm|gsm|trading window|order win|press release",
    re.I,
)

KEYWORDS = [
    ("earnings", r"\bearnings\b|\bresults\b|\bEPS\b|\bPAT\b|\bEBITDA\b|\bguidance\b|\bQ[1-4]\b|\bfinancial results\b"),
    ("board", r"\bboard meeting\b|\boutcome of board\b|\bAGM\b|\bEGM\b"),
    ("analyst", r"\bupgrade[sd]?\b|\bdowngrade[sd]?\b|price target|\btarget price\b|\boutperform\b|\bunderperform\b|\bbrokerage\b"),
    ("legal", r"\blawsuit\b|\bsued\b|\bprobe\b|\binvestigation\b|\bSEBI\b|\bED\b|\bNCLT\b|\bCCI\b|\bpenalt(?:y|ies)\b|\bcourt\b"),
    ("deal", r"\bacqui(?:re|res|red|sition)\b|\bmerger\b|\bamalgamation\b|\bbuyout\b|\btakeover\b|\bdeal\b|\bjoint venture\b|\border win\b"),
    ("capital", r"\bdividend\b|\bbuyback\b|\bbonus\b|\bstock split\b|\bsplit\b|\brights issue\b|\bQIP\b|\bfund ?rais"),
    ("people", r"\bCEO\b|\bCFO\b|\bMD\b|\bKMP\b|\bpromoter\b|\bresign|\bsteps down\b|\bappoint"),
    ("risk", r"\brecall\b|\bbankrupt|\bdefault\b|\bdelist|\binsolvenc|\bCIRP\b|\bfraud\b|\bpledge\b|\bhack\b|\bbreach\b"),
    ("circuit", r"\bcircuit\b|\bhalt(?:s|ed)?\b|\bsuspen|\bASM\b|\bGSM\b|\bF&O ban\b"),
    ("regulatory", r"\bRBI\b|\bSEBI\b|\bUSFDA\b|\bFDA\b|\bCDSCO\b|\bTRAI\b|\bapproval\b|\bapproves\b"),
    ("macro", r"\bRBI\b|\bMPC\b|\brepo rate\b|\bCPI\b|\binflation\b|\bGDP\b|\bGST\b|\bNifty\b|\bSensex\b|\bFII\b|\bDII\b|\brupee\b|\bcrude\b"),
]

LEGAL_WORDS = {"limited", "ltd", "pvt", "private", "the"}
CORP_SUFFIX = re.compile(
    r"\b(?:limited|ltd|private|pvt|india|indian|corporation|corp|enterprises?|industries|holdings?|company|co)\b\.?",
    re.I,
)


class NewsError(Exception):
    pass


# ---------------------------------------------------------------- time (IST, UTC+05:30)

def to_ist(utc):
    """Aware or naive UTC -> naive IST wall-clock time."""
    if utc.tzinfo is not None:
        utc = utc.astimezone(_dt.timezone.utc)
    return utc.replace(tzinfo=None) + IST_OFFSET


def parse_time(value):
    """RFC 822 (Yahoo RSS), ISO 8601, or NSE RSS IST date ('12-Dec-2026 16:03:29') -> aware UTC."""
    value = (value or "").strip()
    if not value:
        return None
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M", "%d-%B-%Y %H:%M:%S", "%d-%m-%Y %H:%M:%S"):
        try:
            d = _dt.datetime.strptime(value, fmt).replace(tzinfo=IST_TZ)
            return d.astimezone(_dt.timezone.utc)
        except ValueError:
            pass
    try:
        d = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        d = None
    if d is None:
        try:
            v = value
            if v.upper().endswith(" IST"):
                d = _dt.datetime.fromisoformat(v[:-4].strip()).replace(tzinfo=IST_TZ)
            else:
                d = _dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=IST_TZ)
    return d.astimezone(_dt.timezone.utc)


# ---------------------------------------------------------------- symbols & inputs

def normalize_symbol(sym):
    s = (sym or "").strip().upper()
    for pfx in ("NSE:", "BSE:", "NFO:", "BFO:"):
        if s.startswith(pfx):
            s = s[len(pfx):]
            break
    if s.endswith(".NS") or s.endswith(".BO"):
        s = s[:-3]
    return s


# Built-in NSE Nifty 50 + common-word symbol names so NSE RSS matching is accurate even before
# `scan.py universe` has created trader/universe.txt.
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


def yahoo_symbol(ticker):
    s = normalize_symbol(ticker)
    return s if s.startswith("^") else (s + ".NS")


def _q(ysym):
    return urllib.parse.quote(ysym, safe=".")


def load_json(path):
    if path and os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    return None


def universe_names(path="trader/universe.txt"):
    """{SYMBOL: Company Name} from trader/universe.txt (with built-in NSE blue-chip fallback)."""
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


def watch_from_files(portfolio="trader/portfolio.json", watchlist="trader/watchlist.json",
                     plan="trader/plan.json", universe="trader/universe.txt"):
    """{SYMBOL: company_name or None}: scanner hits, planned trade and holdings."""
    names = universe_names(universe)
    out = {}
    wl = load_json(watchlist) or {}
    for h in wl.get("hits", []):
        sym = h.get("symbol") or h.get("ticker")
        if sym:
            ns = normalize_symbol(sym)
            out[ns] = h.get("name") or names.get(ns)
    pl = load_json(plan) or {}
    if pl.get("symbol"):
        ns = normalize_symbol(pl["symbol"])
        out.setdefault(ns, pl.get("name") or names.get(ns))
    pf = load_json(portfolio) or {}
    for p in pf.get("positions", []):
        sym = p.get("tradingsymbol") or p.get("ticker") or p.get("symbol")
        if sym:
            ns = normalize_symbol(sym)
            out[ns] = p.get("name") or out.get(ns) or names.get(ns)
    return out


# ---------------------------------------------------------------- fetching

class Fetcher(object):
    def __init__(self, offline=None, pause=0.15):
        self.offline = offline
        self.pause = pause
        self._last = 0.0

    def get(self, url, name):
        if self.offline:
            path = os.path.join(self.offline, name)
            if not os.path.isfile(path):
                raise NewsError("offline: no file %s" % path)
            with open(path, "rb") as fh:
                return fh.read()
        gap = time.time() - self._last
        if gap < self.pause:
            time.sleep(self.pause - gap)
        self._last = time.time()
        headers = dict(NSE_HEADERS) if "nseindia.com" in url else {"User-Agent": BROWSER_UA}
        headers["Accept-Encoding"] = "gzip"
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    data = gzip.decompress(data)
                return data
        except urllib.error.HTTPError as exc:
            raise NewsError("HTTP %s for %s" % (exc.code, url))
        except urllib.error.URLError as exc:
            raise NewsError("could not reach %s: %s" % (url, exc.reason))
        except (http.client.HTTPException, OSError) as exc:
            raise NewsError("could not read %s: %s" % (url, exc or type(exc).__name__))


# ---------------------------------------------------------------- parsing

def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _text(el, name):
    for c in el.iter():
        if _local(c.tag) == name:
            return (c.text or "").strip()
    return ""


def parse_rss(data, ticker):
    """Yahoo India headline RSS -> items."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise NewsError("RSS for %s is not valid XML: %s" % (ticker, exc))
    out = []
    for it in root.iter("item"):
        title = _text(it, "title")
        link = _text(it, "link")
        guid = _text(it, "guid") or link
        out.append({"id": "rss:" + guid, "source": "Yahoo India", "kind": "headline",
                    "ticker": ticker, "title": title, "summary": _text(it, "description"),
                    "link": link, "time": parse_time(_text(it, "pubDate"))})
    return out


def _short_name(text):
    """Loose name for spotting headline mentions ("Reliance" for Reliance Industries Ltd)."""
    s = CORP_SUFFIX.sub(" ", (text or "").lower())
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s).split())


def _norm_company(text):
    """Exact-match key for a company name: drop only legal-form words (Limited, Ltd, Pvt, The).

    Words like India, Indian, Bank or Industries are kept: "Bank of India", "State Bank of India"
    and "Indian Bank" are different companies.
    """
    s = (text or "").lower().replace("&", " and ")
    return " ".join(w for w in re.sub(r"[^a-z0-9]+", " ", s).split() if w not in LEGAL_WORDS)


def _match_nse_symbol(title, desc, link, watch):
    """Match an NSE RSS item strictly via PDF symbol prefix or issuing company <title> (never free-text desc)."""
    matched = []
    link_up = (link or "").upper()
    fname = os.path.basename(urllib.parse.urlparse(link or "").path).upper()
    title_norm = _norm_company(title)
    title_up = (title or "").upper()
    for sym, cname in watch.items():
        if fname.startswith(sym + "_") or ("/" + sym + "_") in link_up:
            matched.append(sym)
            continue
        eff_name = cname or DEFAULT_NSE_NAMES.get(sym)
        if eff_name:
            cn = _norm_company(eff_name)
            if cn and cn == title_norm:
                matched.append(sym)
            continue
        if title_norm and title_norm == sym.lower():
            matched.append(sym)
        elif len(sym) >= 4 and sym not in _WORD_TICKERS \
                and re.search(r"(?<![A-Z0-9&-])%s(?![A-Z0-9&-])" % re.escape(sym), title_up):
            matched.append(sym)
    return sorted(set(matched))


def parse_nse_rss(data, watch, source_label="NSE Filing", kind="filing"):
    """NSE Online_announcements.xml or Board_Meetings.xml -> matched items for watched symbols."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise NewsError("%s XML is not valid: %s" % (source_label, exc))
    out = []
    for it in root.iter("item"):
        title = _text(it, "title")
        desc = _text(it, "description")
        link = _text(it, "link")
        pub = _text(it, "pubDate")
        hits = _match_nse_symbol(title, desc, link, watch)
        if not hits:
            continue
        subject = ""
        m = re.search(r"\|\s*SUBJECT:\s*(.+)$", desc, re.I)
        if m:
            subject = m.group(1).strip()
        headline = "%s: %s" % (title, subject) if subject else ("%s - %s" % (title, desc[:120].strip()) if desc else title)
        guid = _text(it, "guid") or ("%s|%s|%s" % (link, title, pub))
        imp = bool(IMPORTANT_NSE_RX.search(subject + " " + desc)) or kind == "board_meeting"
        out.append({"id": "nse:" + guid, "source": source_label, "kind": kind,
                    "ticker": hits[0], "touches": hits, "title": headline, "summary": desc,
                    "important": imp, "link": link, "time": parse_time(pub)})
    return out


def parse_chart(data, ticker):
    """Yahoo chart JSON -> {"ticker", "price", "prev_close", "pct", "time"}."""
    try:
        doc = json.loads(data.decode("utf-8") if isinstance(data, bytes) else data)
        meta = doc["chart"]["result"][0]["meta"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise NewsError("chart for %s is not usable" % ticker)
    price = meta.get("regularMarketPrice")
    prev = meta.get("chartPreviousClose") or meta.get("previousClose")
    if not price or not prev:
        raise NewsError("chart for %s has no price" % ticker)
    when = meta.get("regularMarketTime")
    return {"ticker": ticker, "price": round(float(price), 2), "prev_close": round(float(prev), 2),
            "pct": round((float(price) / float(prev) - 1) * 100, 2),
            "time": _dt.datetime.fromtimestamp(when, _dt.timezone.utc) if when else None}


def collect_moves(fetcher, watch, errors=None):
    errors = [] if errors is None else errors
    out = []
    for t in sorted(watch):
        name = "chart-%s.json" % t
        try:
            try:
                data = fetcher.get(CHART % ("query2", _q(yahoo_symbol(t))), name)
            except NewsError as exc:
                if fetcher.offline or not re.search(r"HTTP (429|5\d\d)", str(exc)):
                    raise
                data = fetcher.get(CHART % ("query1", _q(yahoo_symbol(t))), name)
            out.append(parse_chart(data, t))
        except NewsError as exc:
            if not (fetcher.offline and "no file" in str(exc)):
                errors.append("price for %s: %s" % (t, exc))
    return out


def collect_pulse(fetcher, errors=None):
    """Fetch Nifty 50, Bank Nifty and India VIX via Yahoo spark."""
    errors = [] if errors is None else errors
    syms = [s for s, _ in PULSE_INDICES]
    qsyms = ",".join(_q(s) for s in syms)
    try:
        try:
            raw = fetcher.get(SPARK % ("query2", qsyms), "pulse.json")
        except NewsError as exc:
            if fetcher.offline or not re.search(r"HTTP (429|5\d\d)", str(exc)):
                raise
            raw = fetcher.get(SPARK % ("query1", qsyms), "pulse.json")
        doc = json.loads(raw.decode("utf-8"))
        by_sym = {}
        for item in (doc.get("spark") or {}).get("result") or []:
            resp = (item.get("response") or [{}])[0]
            meta = resp.get("meta") or {}
            sym = item.get("symbol") or meta.get("symbol")
            price = meta.get("regularMarketPrice")
            prev = meta.get("chartPreviousClose") or meta.get("previousClose")
            if sym and price is not None:
                chg = round((float(price) / float(prev) - 1) * 100, 2) if prev else None
                by_sym[sym.upper()] = {"price": round(float(price), 2), "pct": chg}
        out = []
        for sym, label in PULSE_INDICES:
            info = by_sym.get(sym, {})
            out.append({"symbol": sym, "name": label, "price": info.get("price"), "pct": info.get("pct")})
        return out
    except (NewsError, ValueError, KeyError, TypeError) as exc:
        if not (fetcher.offline and "no file" in str(exc)):
            errors.append("market pulse: %s" % exc)
        return []


def mention_patterns(watch):
    pats = {}
    for t, name in watch.items():
        alts = [r"\(%s\)" % re.escape(t), r"\bNSE\s*:\s*%s\b" % re.escape(t),
                r"\b%s\.NS\b" % re.escape(t)]
        if name:
            cn = _short_name(name)
            if len(cn) >= 4:
                alts.append(r"\b%s\b" % re.escape(cn).replace(r"\ ", r"[\s-]+"))
        pats[t] = re.compile("|".join(alts), re.I)
    return pats


def tag(items, watch):
    pats = mention_patterns(watch)
    for it in items:
        hay = "%s %s" % (it["title"], it.get("summary") or "")
        touches = set(it.get("touches") or [])
        if it.get("ticker") in watch:
            touches.add(it["ticker"])
        for t, rx in pats.items():
            if rx.search(hay):
                touches.add(t)
        it["touches"] = sorted(touches)
        it["tags"] = [label for label, rx in KEYWORDS if re.search(rx, hay, re.I)]
        if it["kind"] == "board_meeting" and "board" not in it["tags"]:
            it["tags"].insert(0, "board")
    return items


def dedupe(items):
    seen, out = {}, []
    for it in items:
        keys = [it["id"], it["link"],
                "%s|%s" % (re.sub(r"\W+", " ", it["title"].lower()).strip(),
                           it["time"].date() if it["time"] else "")]
        hit = next((seen[k] for k in keys if k and k in seen), None)
        if hit is not None:
            for t in it.get("touches", []):
                if t not in hit["touches"]:
                    hit["touches"].append(t)
            hit["touches"].sort()
            continue
        for k in keys:
            if k:
                seen[k] = it
        out.append(it)
    return out


def fingerprint(it):
    return hashlib.sha1(it["id"].encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------- the check

def collect(fetcher, watch, state, nse=True, errors=None):
    errors = [] if errors is None else errors
    items = []
    for t in sorted(watch):
        try:
            items += parse_rss(fetcher.get(YAHOO % _q(yahoo_symbol(t)), "yahoo-%s.xml" % t), t)
        except NewsError as exc:
            errors.append("headlines for %s: %s" % (t, exc))
    if nse:
        for url, fname, label, kind in (
            (NSE_ANN_RSS, "nse-announcements.xml", "NSE Filing", "filing"),
            (NSE_BM_RSS, "nse-board-meetings.xml", "NSE Board", "board_meeting"),
        ):
            try:
                data = fetcher.get(url, fname)
                items += parse_nse_rss(data, watch, label, kind)
            except NewsError as exc:
                if not (fetcher.offline and "no file" in str(exc)):
                    errors.append("%s feed: %s" % (label, exc))
    return items


def select(items, state, now, hours=48, show_all=False):
    seen = state.setdefault("seen", {})
    cutoff = now - _dt.timedelta(hours=hours)
    ahead = now + _dt.timedelta(minutes=10)
    out = []
    for it in items:
        if it["time"] is not None and (it["time"] < cutoff or it["time"] > ahead):
            continue
        fp = fingerprint(it)
        it["new"] = fp not in seen
        if it["new"] or show_all:
            out.append(it)
    out.sort(key=lambda i: (i["time"] or now), reverse=True)
    return out


def remember(items, state, now):
    seen = state.setdefault("seen", {})
    stamp = now.isoformat()
    for it in items:
        seen.setdefault(fingerprint(it), stamp)
    cutoff = (now - _dt.timedelta(days=KEEP_DAYS)).isoformat()
    state["seen"] = {k: v for k, v in seen.items() if v >= cutoff}
    state["last_check"] = stamp


def render_moves(moves, move_pct=MOVE_PCT):
    out = []
    for m in moves:
        flag = "MOVING" if abs(m["pct"]) >= move_pct else ""
        when = (" at %s IST" % to_ist(m["time"]).strftime("%H:%M")) if m.get("time") else ""
        out.append("%-12s \u20b9%s %+.2f%% vs prev close \u20b9%s%s  %s" % (
            m["ticker"], "{:,.2f}".format(m["price"]), m["pct"], "{:,.2f}".format(m["prev_close"]),
            when, flag))
    return out


def render_pulse(pulse):
    if not pulse:
        return []
    parts = []
    for p in pulse:
        if p.get("price") is None:
            continue
        chg = (" (%+.2f%%)" % p["pct"]) if p.get("pct") is not None else ""
        parts.append("%s %s%s" % (p["name"], "{:,.2f}".format(p["price"]), chg))
    return ["Market Pulse: " + " | ".join(parts)] if parts else []


def render(items, errors, now, moves=None, move_pct=MOVE_PCT, pulse=None):
    out = render_pulse(pulse or [])
    if out:
        out.append("")
    mv = render_moves(moves or [], move_pct)
    if mv:
        out += mv + [""]
    if not items:
        out.append("Nothing new.")
    for it in items:
        when = to_ist(it["time"]).strftime("%Y-%m-%d %H:%M IST") if it["time"] else "time unknown"
        mark = "!" if it.get("important") else " "
        who = ",".join(it["touches"]) or it["ticker"]
        out.append("%s %s  %-12s %-11s %s" % (mark, when, who, it["source"], it["title"]))
        extra = []
        if it["tags"]:
            extra.append("tags: " + ", ".join(it["tags"]))
        extra.append(it["link"])
        out.append("      " + "  ".join(extra))
    for e in errors:
        out.append("note: %s" % e)
    out.append("Checked %s. Headlines are leads, not facts; open the story or NSE PDF before acting. "
               "Not financial advice." % to_ist(now).strftime("%Y-%m-%d %H:%M IST"))
    return "\n".join(out) + "\n"


def _json_ready(items):
    out = []
    for it in items:
        d = dict(it)
        d["time"] = it["time"].isoformat() if it["time"] else None
        out.append(d)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--tickers", nargs="*", help="NSE symbols (default: watchlist + plan + portfolio)")
    ap.add_argument("--portfolio", default="trader/portfolio.json")
    ap.add_argument("--watchlist", default="trader/watchlist.json")
    ap.add_argument("--plan", default="trader/plan.json")
    ap.add_argument("--universe", default="trader/universe.txt", help="SYMBOL|Name list for NSE RSS matching")
    ap.add_argument("--state", default="trader/state/news.json")
    ap.add_argument("--hours", type=float, default=48, help="ignore items older than this")
    ap.add_argument("--all", action="store_true", help="show seen items too")
    ap.add_argument("--no-nse", action="store_true", help="Yahoo India headlines only (skip NSE RSS)")
    ap.add_argument("--no-moves", action="store_true", help="skip the price line per symbol")
    ap.add_argument("--pulse", action="store_true", help="include Nifty 50 / Bank Nifty / India VIX pulse")
    ap.add_argument("--move-pct", type=float, default=MOVE_PCT, help="flag a move this big (percent)")
    ap.add_argument("--offline", metavar="DIR")
    ap.add_argument("--now", help="ISO or IST time, for reproducible runs")
    ap.add_argument("--dry-run", action="store_true", help="do not update the state file")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    names = universe_names(args.universe)
    if args.tickers:
        watch = {normalize_symbol(t): names.get(normalize_symbol(t)) for t in args.tickers}
        known = watch_from_files(args.portfolio, args.watchlist, args.plan, args.universe)
        watch.update({t: known[t] for t in watch if known.get(t)})
    else:
        watch = watch_from_files(args.portfolio, args.watchlist, args.plan, args.universe)
    if not watch:
        print("news: no NSE symbols. Pass --tickers, or run /trader-scanner first (it writes "
              "trader/watchlist.json).", file=sys.stderr)
        return 2
    now = parse_time(args.now) if args.now else _dt.datetime.now(_dt.timezone.utc)
    state = load_json(args.state) or {}
    errors = []
    fetcher = Fetcher(offline=args.offline)
    items = collect(fetcher, watch, state, nse=not args.no_nse, errors=errors)
    items = dedupe(tag(items, watch))
    shown = select(items, state, now, hours=args.hours, show_all=args.all)
    moves = [] if args.no_moves else collect_moves(fetcher, watch, errors)
    pulse = collect_pulse(fetcher, errors) if args.pulse else []
    if args.json:
        mv = [dict(m, time=m["time"].isoformat() if m.get("time") else None,
                   moving=abs(m["pct"]) >= args.move_pct) for m in moves]
        print(json.dumps({"checked": now.isoformat(), "exchange": "NSE", "pulse": pulse,
                          "moves": mv, "items": _json_ready(shown), "notes": errors}, indent=2))
    else:
        sys.stdout.write(render(shown, errors, now, moves, args.move_pct, pulse))
    if not args.dry_run:
        remember(shown, state, now)
        folder = os.path.dirname(args.state)
        if folder:
            os.makedirs(folder, exist_ok=True)
        with open(args.state, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2)
            fh.write("\n")
    return 0 if any(i["new"] for i in shown) else 1


if __name__ == "__main__":
    sys.exit(main())
