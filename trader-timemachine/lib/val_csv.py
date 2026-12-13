"""Flexible NSE CSV/TXT date parsing, 1m->5m resampling, and normalization for validate.py."""

import csv
import datetime
import gzip
import os
import re

from lib.nse_common import CLOSE_TIME, EPOCH, OPEN_TIME, SESSION_SLOTS, to_ist


class ValError(Exception):
    pass


def parse_ist_datetime(date_text, time_text=None, date_order="dmy"):
    """Parse ISO, epoch, or separate Date + Time strings -> naive IST datetime (or None)."""
    raw_d = str(date_text or "").strip()
    raw_t = str(time_text or "").strip() if time_text is not None else ""
    if not raw_d:
        return None
    if not raw_t and re.match(r"^\d{10,13}$", raw_d):
        sec = int(raw_d) // (1000 if len(raw_d) > 10 else 1)
        return to_ist(EPOCH + datetime.timedelta(seconds=sec))
    combo = ((raw_d + " " + raw_t) if raw_t else raw_d).replace("T", " ").strip()
    if combo.endswith("Z"):
        try:
            return to_ist(datetime.datetime.fromisoformat(combo[:-1]))
        except ValueError:
            pass
    m_off = re.match(r"^(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?)([+-]\d{2}:?\d{2})$", combo)
    if m_off:
        off_s = m_off.group(2)
        if ":" not in off_s:
            off_s = off_s[:3] + ":" + off_s[3:]
        try:
            dt = datetime.datetime.fromisoformat(m_off.group(1) + off_s)
            return to_ist((dt - dt.utcoffset()).replace(tzinfo=None))
        except ValueError:
            pass
    slash_fmts = (("%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M", "%m-%d-%Y %H:%M:%S", "%m-%d-%Y %H:%M")
                  if str(date_order).lower() == "mdy"
                  else ("%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M"))
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S",
                "%Y/%m/%d %H:%M", "%Y%m%d %H:%M:%S", "%Y%m%d %H:%M") + slash_fmts:
        try:
            return datetime.datetime.strptime(combo, fmt)
        except ValueError:
            pass
    return None


def infer_file_date_order(path):
    """Inspect slash/dash NN/NN/YYYY dates across a file to pick 'dmy' vs 'mdy' consistently."""
    opener = gzip.open if path.endswith(".gz") else open
    dmy_votes = mdy_votes = 0
    pat = re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{4})\b")
    try:
        with opener(path, "rt", encoding="utf-8-sig", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if idx >= 5000:
                    break
                for m in pat.finditer(line):
                    a, b = int(m.group(1)), int(m.group(2))
                    if a > 12 and b <= 12:
                        dmy_votes += 1
                    elif b > 12 and a <= 12:
                        mdy_votes += 1
    except OSError:
        return "dmy"
    return "mdy" if (mdy_votes > 0 and dmy_votes == 0) else "dmy"


def resample_to_5m(bars_dict, shift_minutes=0):
    """{ist_dt: (o, h, l, c, v)} -> (sorted 5m bars list, resampled_from_sub5m)."""
    buckets, sub5_count = {}, 0
    shift_td = datetime.timedelta(minutes=int(shift_minutes or 0))
    for raw_ist in sorted(bars_dict):
        ist = raw_ist + shift_td
        if ist.time() < OPEN_TIME or ist.time() >= CLOSE_TIME:
            continue
        mins = (ist.hour * 60 + ist.minute) - (9 * 60 + 15)
        if mins < 0 or mins >= SESSION_SLOTS * 5:
            continue
        if mins % 5 != 0 or ist.second != 0:
            sub5_count += 1
        buckets.setdefault((ist.date(), mins // 5), []).append((ist,) + bars_dict[raw_ist])

    out = []
    for (day, slot) in sorted(buckets):
        items = sorted(buckets[(day, slot)], key=lambda x: x[0])
        st = datetime.datetime.combine(day, OPEN_TIME) + datetime.timedelta(minutes=5 * slot)
        out.append((st, items[0][1], max(x[2] for x in items), min(x[3] for x in items),
                    items[-1][4], sum(x[5] for x in items)))
    return out, (sub5_count > 0)


def write_normalized_csv(path, bars_5m):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "wt", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["timestamp", "open", "high", "low", "close", "volume"])
        for st, o_v, h_v, l_v, c_v, v_v in bars_5m:
            w.writerow([st.strftime("%Y-%m-%d %H:%M:%S+05:30"),
                        "%.4f" % o_v, "%.4f" % h_v, "%.4f" % l_v, "%.4f" % c_v, int(v_v)])


def read_any_csv_bars(path, symbol_filter=None, date_order="auto"):
    """Read flexible CSV/TXT OHLCV file -> {ist_dt: (o, h, l, c, v)}."""
    resolved = infer_file_date_order(path) if str(date_order).lower() == "auto" else str(date_order).lower()
    opener = gzip.open if path.endswith(".gz") else open
    bars = {}
    with opener(path, "rt", encoding="utf-8-sig", errors="replace") as fh:
        sample = fh.read(4096)
        fh.seek(0)
        if not sample.strip():
            return bars
        first_tokens = {tok.strip().lower() for tok in next(csv.reader([sample.splitlines()[0]]), [])}
        want_sym = symbol_filter.strip().upper() if symbol_filter else None
        if "open" in first_tokens and "close" in first_tokens:
            reader = csv.DictReader(fh)
            cols = {c.strip().lower(): c for c in (reader.fieldnames or []) if c}
            sym_col = cols.get("symbol") or cols.get("ticker") or cols.get("tradingsymbol")
            dt_col = cols.get("timestamp") or cols.get("datetime") or cols.get("date") or cols.get("time")
            tm_col = cols.get("time") if (dt_col and dt_col.lower() != "time") else None
            o_c, h_c, l_c, c_c = cols.get("open"), cols.get("high"), cols.get("low"), cols.get("close")
            v_c = cols.get("volume") or cols.get("vol")
            if not (dt_col and o_c and h_c and l_c and c_c):
                return bars
            for row in reader:
                if want_sym and sym_col and str(row.get(sym_col) or "").strip().upper() != want_sym:
                    continue
                ist = parse_ist_datetime(row.get(dt_col), row.get(tm_col) if tm_col else None, date_order=resolved)
                if ist is None:
                    continue
                try:
                    bars[ist] = (float(row[o_c]), float(row[h_c]), float(row[l_c]), float(row[c_c]),
                                 max(0, int(float(row[v_c])) if (v_c and row.get(v_c) not in (None, "")) else 0))
                except (ValueError, TypeError):
                    continue
        else:
            for row in csv.reader(fh):
                if len(row) < 7 or (want_sym and row[0].strip().upper() != want_sym):
                    continue
                ist = parse_ist_datetime(row[1], row[2], date_order=resolved)
                if ist is None:
                    continue
                try:
                    bars[ist] = (float(row[3]), float(row[4]), float(row[5]), float(row[6]),
                                 max(0, int(float(row[7])) if len(row) >= 8 and row[7].strip() else 0))
                except (ValueError, TypeError):
                    continue
    return bars


def import_csv_source(in_path, out_path, symbol_filter=None, shift_minutes=0, date_order="auto"):
    """Import one CSV/TXT or recursively walk a folder, normalize + resample to 5m, write CSV(.gz)."""
    files = []
    if os.path.isfile(in_path):
        files.append(in_path)
    elif os.path.isdir(in_path):
        for root, _, fnames in os.walk(in_path):
            for fn in sorted(fnames):
                if fn.lower().endswith((".csv", ".txt", ".csv.gz")):
                    files.append(os.path.join(root, fn))
    else:
        raise ValError("input path not found: %s" % in_path)
    if not files:
        raise ValError("no .csv / .txt files found under %s" % in_path)
    merged = {}
    for fp in files:
        merged.update(read_any_csv_bars(fp, symbol_filter=symbol_filter, date_order=date_order))
    if not merged:
        raise ValError("no valid NSE OHLCV rows parsed from %s" % in_path)
    bars_5m, resampled = resample_to_5m(merged, shift_minutes=shift_minutes)
    if not bars_5m:
        raise ValError("no regular-session (09:15-15:30 IST) bars found in %s" % in_path)
    write_normalized_csv(out_path, bars_5m)
    days = sorted({b[0].date().isoformat() for b in bars_5m})
    return {
        "files_read": len(files), "raw_rows": len(merged), "bars_5m": len(bars_5m),
        "resampled_from_sub5m": resampled, "sessions": len(days), "date_range": [days[0], days[-1]],
        "bars_with_volume": sum(1 for b in bars_5m if b[5] > 0), "out": out_path,
    }
