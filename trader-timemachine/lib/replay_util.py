"""Core constants, time/JSON/skill-runner helpers, and intrabar exit oracle for replay.py."""

import datetime
import gzip
import importlib.util
import io
import json
import os
import re
import time
from contextlib import redirect_stderr, redirect_stdout

from lib.nse_common import (
    CLOSE_TIME, EPOCH, OPEN_TIME, REPO_ROOT,
    ist_to_utc, normalize_symbol, to_ist, to_yahoo, utc_of,
)

PAUSE = 0.5
PREMARKET_TIME = datetime.time(9, 0)
PULSE_SYMBOLS = ("^NSEI", "^NSEBANK", "^INDIAVIX")
STEP_SECONDS = {"5m": 300, "1m": 60}
SESSION_SLOTS_5M = 75
NSE_SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9&-]{0,19}$")

NSE_HOLIDAYS = {
    "2026-01-15": "Municipal Corporation Election (Maharashtra)", "2026-01-26": "Republic Day",
    "2026-03-03": "Holi", "2026-03-26": "Shri Ram Navami", "2026-03-31": "Shri Mahavir Jayanti",
    "2026-04-03": "Good Friday", "2026-04-14": "Dr. Baba Saheb Ambedkar Jayanti",
    "2026-05-01": "Maharashtra Day", "2026-05-28": "Bakri Id", "2026-06-26": "Muharram",
    "2026-09-14": "Ganesh Chaturthi", "2026-10-02": "Mahatma Gandhi Jayanti",
    "2026-10-20": "Dussehra", "2026-11-10": "Diwali-Balipratipada",
    "2026-11-24": "Prakash Gurpurb Sri Guru Nanak Dev", "2026-12-25": "Christmas",
    "2027-01-26": "Republic Day", "2027-02-19": "Chhatrapati Shivaji Maharaj Jayanti",
    "2027-03-06": "Mahashivratri", "2027-03-22": "Holi", "2027-03-26": "Good Friday",
    "2027-04-14": "Dr. Baba Saheb Ambedkar Jayanti", "2027-04-15": "Shri Ram Navami",
    "2027-04-19": "Shri Mahavir Jayanti", "2027-05-01": "Maharashtra Day",
    "2027-05-18": "Bakri Id", "2027-06-16": "Muharram", "2027-08-15": "Independence Day",
    "2027-09-04": "Ganesh Chaturthi", "2027-10-02": "Mahatma Gandhi Jayanti",
    "2027-10-10": "Dussehra", "2027-10-29": "Diwali-Laxmi Pujan",
    "2027-11-14": "Gurunanak Jayanti", "2027-12-25": "Christmas",
}
SPECIAL_SESSIONS = {"2026-02-01": (datetime.time(9, 15), datetime.time(15, 30))}
SKILL_FILES = {
    "scanner": ("trader-scanner", "scan.py"), "entry": ("trader-entry", "entry.py"),
    "exit": ("trader-exit", "exit.py"), "timemachine": ("trader-timemachine", "timemachine.py"),
    "budget": ("trader-budget", "size.py"), "risk": ("trader-risk", "check.py"),
    "broker": ("trader-broker", "ticket.py"), "alerts": ("trader-alerts", "alerts.py"),
}
_MODULE_CACHE = {}


class ReplayError(Exception):
    pass


def ts_of(utc):
    return int((utc.replace(tzinfo=None) - EPOCH).total_seconds())


def parse_now(text):
    if not text:
        return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
    t = text.strip()
    if t.upper().endswith(" IST"):
        t = t[:-4].strip()
    t = t.replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        raise ReplayError('--now wants an IST time like "2026-12-11 10:00" (or ...Z for UTC)')
    return ist_to_utc(dt) if dt.tzinfo is None else (dt - dt.utcoffset()).replace(tzinfo=None)


def fmt_ist(utc):
    return to_ist(utc).strftime("%Y-%m-%d %H:%M")


def fmt_utc(utc):
    return utc.strftime("%Y-%m-%dT%H:%M:%SZ")


def is_trading_day(day):
    iso = day.isoformat()
    return True if iso in SPECIAL_SESSIONS else (day.weekday() < 5 and iso not in NSE_HOLIDAYS)


def safe_fname(sym):
    return normalize_symbol(sym).replace("^", "IDX_")


def read_json_maybe_gz(path):
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as fh:
        return json.load(fh)


def write_json(path, doc, compress=False):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    if compress or path.endswith(".gz"):
        with gzip.open(path, "wt", encoding="utf-8") as fh:
            json.dump(doc, fh, separators=(",", ":"))
    else:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=2)
            fh.write("\n")


def read_json_safe(path, default=None):
    if not path or not os.path.isfile(path):
        return default
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (ValueError, OSError):
        return default


def find_offline_file(folder, candidates):
    for name in candidates:
        p = os.path.join(folder, name)
        if os.path.isfile(p):
            return p
    return None


def parse_v8_bars(doc):
    chart = doc.get("chart") if isinstance(doc, dict) else None
    res = (chart.get("result") or []) if isinstance(chart, dict) else []
    if not res:
        return {"meta": {}, "bars": [], "granularity": ""}
    r0 = res[0] or {}
    meta, stamps = dict(r0.get("meta") or {}), r0.get("timestamp") or []
    q = ((r0.get("indicators") or {}).get("quote") or [{}])[0] or {}
    o_a, h_a, l_a, c_a, v_a = (q.get(k) or [] for k in ("open", "high", "low", "close", "volume"))
    bars, null_bars = [], 0
    for i, ts in enumerate(stamps):
        if ts is None:
            continue
        c_val = c_a[i] if i < len(c_a) else None
        if c_val is None:
            null_bars += 1
            continue
        c_f = float(c_val)
        bars.append({
            "t": int(ts),
            "o": float(o_a[i]) if i < len(o_a) and o_a[i] is not None else c_f,
            "h": float(h_a[i]) if i < len(h_a) and h_a[i] is not None else c_f,
            "l": float(l_a[i]) if i < len(l_a) and l_a[i] is not None else c_f,
            "c": c_f, "v": int(v_a[i]) if i < len(v_a) and v_a[i] is not None else 0,
        })
    bars.sort(key=lambda b: b["t"])
    return {"meta": meta, "bars": bars, "null_bars": null_bars,
            "granularity": str(meta.get("dataGranularity") or "").lower()}


def load_skill(key):
    if key in _MODULE_CACHE:
        return _MODULE_CACHE[key]
    folder, fname = SKILL_FILES[key]
    path = os.path.join(REPO_ROOT, folder, fname)
    if not os.path.isfile(path):
        raise ReplayError("missing skill script %s" % path)
    spec = importlib.util.spec_from_file_location("replay_skill_" + key, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _MODULE_CACHE[key] = mod
    return mod


def _sh_quote(s):
    s = str(s)
    return ('"%s"' % s.replace('"', '\\"')) if (not s or any(ch in s for ch in " \t\"'$&;|<>()")) else s


def call_skill(key, argv):
    folder, fname = SKILL_FILES[key]
    repro = "python3 %s/%s %s" % (folder, fname, " ".join(_sh_quote(x) for x in argv))
    mod = load_skill(key)
    out, err, exc_text, rc = io.StringIO(), io.StringIO(), None, 1
    try:
        with redirect_stdout(out), redirect_stderr(err):
            rc = mod.main(argv)
    except SystemExit as exc:
        rc = exc.code if isinstance(exc.code, int) else 1
    except Exception as exc:
        exc_text = "%s: %s" % (type(exc).__name__, exc)
        rc = 2
    return rc, out.getvalue(), err.getvalue(), exc_text, repro


def pace_sleep(interval_sec, speed, sleep_fn):
    if speed and speed > 0:
        delay = float(interval_sec) / float(speed)
        if delay > 0:
            (sleep_fn or time.sleep)(delay)


def prompt_interactive(prompt_text, input_fn=None):
    try:
        return ((input_fn or input)(prompt_text) or "").strip().lower()
    except EOFError:
        return "q"


def load_or_init_config(config_path, out_config_path):
    src = config_path or os.path.join(REPO_ROOT, "trader-budget", "config.example.json")
    if not os.path.isfile(src):
        raise ReplayError("config file not found: %s" % src)
    with open(src, encoding="utf-8") as fh:
        cfg = json.load(fh)
    if not isinstance(cfg, dict):
        raise ReplayError("config must be a JSON object: %s" % src)
    if cfg.get("paper") is not True:
        raise ReplayError('Refusing to run replay: config has "paper": %r. Historical replay is strictly paper-only ("paper": true) and must never target a live broker account.' % (cfg.get("paper"),))
    write_json(out_config_path, cfg)
    return cfg


def open_positions(portfolio_path):
    pf = read_json_safe(portfolio_path, {}) or {}
    out = {}
    for pos in pf.get("positions", []) or []:
        sym = normalize_symbol(str(pos.get("tradingsymbol") or pos.get("ticker") or pos.get("symbol") or ""))
        sh = int(round(float(pos.get("shares", 0) or 0)))
        if sym and sh > 0:
            out[sym] = sh
    return out


def bar_exit_check(bar, stop, target, sub_1m=None):
    """Conservative intrabar stop/target check (stop before target)."""
    bars = sub_1m if sub_1m else ([bar] if bar else [])
    pfx = "1m " if sub_1m else ""
    for b in bars:
        hit_s, hit_t = b["l"] <= stop, b["h"] >= target
        if hit_s and hit_t:
            return "stop", (min(stop, b["o"]) if b["o"] < stop else stop), "%sbar touched both stop and target (conservative stop-first)" % pfx
        if hit_s:
            gap = " (gap open below stop)" if b["o"] < stop else ""
            return "stop", (min(stop, b["o"]) if b["o"] < stop else stop), "%sintrabar stop hit%s" % (pfx, gap)
        if hit_t:
            return "target", (max(target, b["o"]) if b["o"] > target else target), "%sintrabar target hit" % pfx
    return None, None, ""


def parse_hhmm_default(text, default_h, default_m):
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(text or ""))
    return datetime.time(int(m.group(1)), int(m.group(2))) if m else datetime.time(default_h, default_m)


def session_ticks(day, interval):
    step_min = 1 if interval == "1m" else 5
    t = datetime.datetime.combine(day, OPEN_TIME) + datetime.timedelta(minutes=step_min)
    end = datetime.datetime.combine(day, CLOSE_TIME)
    out = []
    while t <= end:
        out.append(ist_to_utc(t))
        t += datetime.timedelta(minutes=step_min)
    return out
