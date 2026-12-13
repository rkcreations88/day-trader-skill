"""Pre-market pulse/daily scan and intraday ORB candidate ranking for replay.py."""

import datetime
import json

from lib.nse_common import OPEN_TIME, ist_to_utc, normalize_symbol
from lib.replay_util import PREMARKET_TIME, call_skill, fmt_ist


def run_premarket(day, feed, feed_dir, paths, auditor, metrics, min_price, min_volume, max_vix, min_nifty_pct, say):
    pre_utc = ist_to_utc(datetime.datetime.combine(day, PREMARKET_TIME))
    pre_str = fmt_ist(pre_utc)
    pre_snap = feed.materialize_premarket(pre_utc, feed_dir)
    blocked, daily_hit_syms = False, set()
    fo = metrics["filtered_out"]

    if pre_snap["pulse_path"]:
        rc, out, err, exc, cmd = call_skill("scanner", ["pulse", "--offline", pre_snap["pulse_path"], "--now", pre_str, "--json"])
        auditor.log_event(pre_str, "pulse", skill="trader-scanner", summary="rc=%d" % rc)
        if exc or rc not in (0, 1):
            auditor.add_issue("HIGH", "pipeline", pre_str, "trader-scanner", "scan.py pulse crashed", exc or err or out, repro_cmd=cmd)
        elif out.strip():
            try:
                pdoc = json.loads(out)
                vix_v = pdoc.get("india_vix")
                if max_vix is not None and vix_v is not None and float(vix_v) > float(max_vix):
                    blocked = True; fo["pulse_vix"] = fo.get("pulse_vix", 0) + 1
                    say("  [09:00 IST] Pulse filter: India VIX %.2f > %.2f (entries paused today)." % (float(vix_v), float(max_vix)))
                if min_nifty_pct is not None:
                    for row in pdoc.get("indices") or []:
                        if row.get("symbol") == "^NSEI" and row.get("change_pct") is not None and float(row["change_pct"]) < float(min_nifty_pct):
                            blocked = True; fo["pulse_nifty"] = fo.get("pulse_nifty", 0) + 1
                            say("  [09:00 IST] Pulse filter: Nifty %+.2f%% < %+.2f%% (entries paused today)." % (float(row["change_pct"]), float(min_nifty_pct)))
            except ValueError:
                pass

    if pre_snap["daily_count"] > 0:
        rc, out, err, exc, cmd = call_skill("scanner", [
            "daily", "--offline", pre_snap["daily_dir"], "--now", pre_str, "--min-price", str(min_price),
            "--min-volume", str(min_volume), "--out", paths["watchlist"], "--config", paths["config"], "--json"])
        if exc or rc not in (0, 1):
            auditor.add_issue("HIGH", "pipeline", pre_str, "trader-scanner", "scan.py daily failed unexpectedly", exc or err or out, repro_cmd=cmd)
        else:
            try:
                dhits_list = (json.loads(out) if out.strip() else {}).get("hits") or []
                for h in dhits_list:
                    s_h = normalize_symbol(h.get("symbol") or "")
                    if s_h:
                        daily_hit_syms.add(s_h)
                metrics["daily_hits"] += len(dhits_list)
                auditor.log_event(pre_str, "daily_scan", skill="trader-scanner", summary="%d daily setup hit(s)" % len(dhits_list))
                say("  [09:00 IST] Pre-market daily scan: %d hit(s)." % len(dhits_list))
            except ValueError:
                auditor.add_issue("HIGH", "pipeline", pre_str, "trader-scanner", "scan.py daily returned invalid JSON", out[:300], repro_cmd=cmd)

    open_str = fmt_ist(ist_to_utc(datetime.datetime.combine(day, OPEN_TIME)))
    rc_clk, out_clk, err_clk, exc_clk, cmd_clk = call_skill("alerts", ["clock", "--now", open_str, "--json"])
    if exc_clk or rc_clk != 0:
        auditor.add_issue("HIGH", "pipeline", open_str, "trader-alerts",
                          "alerts.py clock reported closed at 09:15 on a trading day", exc_clk or err_clk or out_clk, repro_cmd=cmd_clk)
    return blocked, daily_hit_syms


def scan_orb_candidates(tick_utc, tick_str, feed, snap, paths, auditor, metrics, interval,
                        or_minutes, min_price, min_volume, tried_today, rank_by, require_nifty_green):
    if require_nifty_green:
        is_g, n_detail = feed.intraday_nifty_green(tick_utc)
        if is_g is False:
            fo = metrics["filtered_out"]
            fo["nifty_red"] = fo.get("nifty_red", 0) + 1
            auditor.log_event(tick_str, "filtered_out", skill="trader-scanner", summary="Intraday Nifty red: " + n_detail)
            return []
    if interval != "5m":
        return [s for s in feed.symbols if s not in tried_today]
    rc_o, out_o, err_o, exc_o, cmd_o = call_skill("scanner", [
        "orb", "--offline", snap["intraday_dir"], "--now", tick_str, "--or-minutes", str(or_minutes),
        "--min-price", str(min_price), "--min-volume", str(min_volume),
        "--out", paths["watchlist"], "--config", paths["config"], "--json"])
    if exc_o or rc_o not in (0, 1):
        auditor.add_issue("HIGH", "pipeline", tick_str, "trader-scanner", "scan.py orb failed", exc_o or err_o or out_o, repro_cmd=cmd_o)
        return []
    if not out_o.strip():
        return []
    try:
        hit_rows = [h for h in (json.loads(out_o).get("hits") or []) if normalize_symbol(h.get("symbol") or "") not in tried_today]
    except ValueError:
        auditor.add_issue("HIGH", "pipeline", tick_str, "trader-scanner", "scan.py orb invalid JSON", out_o[:300], repro_cmd=cmd_o)
        return []
    if rank_by == "turnover":
        hit_rows.sort(key=lambda h: (-(float(h.get("price") or 0.0) * float(h.get("volume") or 0.0)),
                                     -float(h.get("pct_over") or 0.0), normalize_symbol(h.get("symbol") or "")))
    elif rank_by == "pct-over":
        hit_rows.sort(key=lambda h: (-float(h.get("pct_over") or 0.0),
                                     -(float(h.get("price") or 0.0) * float(h.get("volume") or 0.0)), normalize_symbol(h.get("symbol") or "")))
    out = []
    for h in hit_rows:
        s = normalize_symbol(h.get("symbol") or "")
        if s and s not in out:
            out.append(s)
    return out
