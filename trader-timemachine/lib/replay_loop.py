"""Main multi-session replay orchestrator (pre-market -> bar-by-bar loop -> EOD audit)."""

import datetime
import json
import os
import time

from lib.nse_common import OPEN_TIME, to_ist
from lib.replay_audit import IssueAuditor, format_report_md
from lib.replay_entry import evaluate_and_enter_candidate
from lib.replay_exit import manage_open_trade
from lib.replay_feed import SnapshotFeed
from lib.replay_scan import run_premarket as _run_premarket, scan_orb_candidates as _scan_orb_candidates
from lib.replay_util import (
    SESSION_SLOTS_5M, STEP_SECONDS, ReplayError, call_skill, fmt_ist,
    load_or_init_config, open_positions, pace_sleep, parse_hhmm_default, read_json_safe,
    session_ticks, write_json,
)

_FACADE = None


def bind_facade(d):
    global _FACADE
    _FACADE = d


def _audit_bundle_quality(feed, sessions, auditor):
    for ns, q in sorted((feed.manifest.get("quality") or {}).items()):
        if q.get("prior_full_5m_sessions", 0) < 20:
            auditor.add_issue("WARN", "data_quality", sessions[0] + " 09:00", "trader-timemachine",
                              "Fewer than 20 prior full 5m sessions for %s" % ns,
                              "%s has only %d prior full 5m sessions; timemachine.py requires >=20." % (ns, q.get("prior_full_5m_sessions", 0)), symbol=ns)
        if q.get("daily_bars", 0) < 30:
            auditor.add_issue("WARN", "data_quality", sessions[0] + " 09:00", "trader-scanner",
                              "Fewer than 30 daily bars for %s" % ns,
                              "%s has %d daily bars; scan.py daily requires >=30." % (ns, q.get("daily_bars", 0)), symbol=ns)
        for day_iso, ginfo in sorted((q.get("replay_day_gaps") or {}).items()):
            if day_iso in sessions:
                auditor.add_issue("INFO", "data_quality", day_iso + " 09:15", "trader-scanner",
                                  "Yahoo 5m bar gap on %s for %s" % (day_iso, ns),
                                  "%s is missing %d of %d regular-session 5m bars (%d present)." % (
                                      ns, ginfo["missing"], SESSION_SLOTS_5M, ginfo["present"]), symbol=ns)


def run_replay(bundle_dir, run_dir, config_path=None, days=None, dates=None, interval="5m",
               speed=0.0, mode="auto", or_minutes=15, stop_rule="or-mid", target_rule="2R",
               min_price=20.0, min_volume=0, skip_timemachine=False, tm_replays=1000,
               no_entries_after=None, max_trades_per_day=None, min_volume_x=None,
               min_stop_pct=None, min_net_rr=None, gate_timemachine=False,
               max_vix=None, min_nifty_pct=None, require_daily_hit=False,
               max_trigger_age=0, rank_by="turnover", require_nifty_green=False,
               breakeven_at=None, quiet=False, input_fn=None, sleep_fn=None):
    """Execute the end-to-end historical replay and return the summary dict."""
    if interval not in STEP_SECONDS:
        raise ReplayError("--interval must be 5m or 1m")
    if mode not in ("auto", "interactive"):
        raise ReplayError("--mode must be auto or interactive")
    if rank_by not in ("turnover", "pct-over", "alpha"):
        raise ReplayError("--rank-by must be turnover, pct-over, or alpha")
    sleep_fn = sleep_fn or ((_FACADE.get("_sleep") if isinstance(_FACADE, dict) else None) or time.sleep)

    feed = SnapshotFeed(bundle_dir)
    if interval == "1m" and not feed.bars_1m:
        raise ReplayError("bundle %s has no 1m charts: re-run fetch with --with-1m or use --interval 5m" % bundle_dir)

    all_sessions = list(feed.manifest.get("sessions") or [])
    if dates:
        want = [d.strip() for d in dates if d.strip()]
        missing = [d for d in want if d not in all_sessions]
        if missing:
            raise ReplayError("requested date(s) not in bundle: %s (available: %s)" % (", ".join(missing), ", ".join(all_sessions)))
        sessions = [d for d in want if d in all_sessions]
    else:
        sessions = all_sessions[-int(days):] if days else all_sessions
    if not sessions:
        raise ReplayError("no trading sessions found in bundle %s" % bundle_dir)

    trader_dir, feed_dir = os.path.join(run_dir, "trader"), os.path.join(run_dir, "feed")
    state_dir = os.path.join(trader_dir, "state")
    os.makedirs(state_dir, exist_ok=True); os.makedirs(feed_dir, exist_ok=True)
    cfg_path = os.path.join(trader_dir, "config.json")
    cfg = load_or_init_config(config_path, cfg_path)
    if no_entries_after:
        cfg["no_entries_after"] = str(no_entries_after).strip()
    if max_trades_per_day is not None:
        cfg["max_trades_per_day"] = int(max_trades_per_day)
    if no_entries_after or max_trades_per_day is not None:
        write_json(cfg_path, cfg)

    paths = {
        "config": cfg_path, "watchlist": os.path.join(trader_dir, "watchlist.json"),
        "entry": os.path.join(trader_dir, "entry.json"), "plan": os.path.join(trader_dir, "plan.json"),
        "timemachine": os.path.join(trader_dir, "timemachine.json"), "orders": os.path.join(trader_dir, "orders.json"),
        "prices": os.path.join(trader_dir, "prices.json"), "portfolio": os.path.join(trader_dir, "portfolio.json"),
        "alerts": os.path.join(trader_dir, "alerts.json"), "alerts_state": os.path.join(state_dir, "alerts.json"),
        "risk": os.path.join(state_dir, "risk.json"), "broker": os.path.join(state_dir, "broker.json"),
    }
    for k in ("watchlist", "entry", "plan", "timemachine", "orders", "prices", "alerts", "alerts_state", "risk", "broker"):
        if os.path.isfile(paths[k]):
            os.remove(paths[k])
    init_budget = float(cfg.get("budget", 100000))
    write_json(paths["portfolio"], {"exchange": cfg.get("exchange", "NSE"), "currency": "INR",
                                    "cash": init_budget, "charges_paid": 0.0, "positions": []})

    auditor = IssueAuditor(os.path.join(run_dir, "events.jsonl"))
    _audit_bundle_quality(feed, sessions, auditor)
    flat_by_t = parse_hhmm_default(cfg.get("flat_by"), 15, 15)
    no_after_t = parse_hhmm_default(cfg.get("no_entries_after"), 15, 0)
    or_first_close = (datetime.datetime.combine(datetime.date(2026, 1, 1), OPEN_TIME)
                      + datetime.timedelta(minutes=or_minutes + (1 if interval == "1m" else 5))).time()
    max_trades_day = int(3 if cfg.get("max_trades_per_day") is None else cfg["max_trades_per_day"])
    min_rr = float(1.0 if cfg.get("min_reward_risk") is None else cfg["min_reward_risk"])

    metrics = {
        "sessions_replayed": 0, "ticks_processed": 0, "daily_hits": 0, "orb_triggers": 0,
        "risk_passed": 0, "risk_blocked": 0, "trades_entered": 0, "trades_exited": 0,
        "exits_by_reason": {"target": 0, "stop": 0, "breakeven": 0, "flat_by": 0, "eod_force": 0},
        "filtered_out": {}, "trades": [], "day_summaries": [],
    }
    filters_applied = {
        "stop": stop_rule, "target": target_rule, "or_minutes": or_minutes,
        "no_entries_after": cfg.get("no_entries_after"), "max_trades_per_day": max_trades_day,
        "min_volume_x": min_volume_x, "min_stop_pct": min_stop_pct, "min_net_rr": min_net_rr,
        "gate_timemachine": bool(gate_timemachine), "max_vix": max_vix, "min_nifty_pct": min_nifty_pct,
        "require_daily_hit": bool(require_daily_hit), "max_trigger_age": int(max_trigger_age),
        "rank_by": rank_by, "require_nifty_green": bool(require_nifty_green), "breakeven_at": breakeven_at,
    }
    cur_mode, aborted = mode, False
    say = (lambda _m: None) if quiet else print

    for day_iso in sessions:
        if aborted:
            break
        day = datetime.date.fromisoformat(day_iso)
        metrics["sessions_replayed"] += 1
        pf_st = read_json_safe(paths["portfolio"], {}) or {}
        day_start_cash, day_start_ch = float(pf_st.get("cash", init_budget)), float(pf_st.get("charges_paid", 0.0))
        prev_plan = read_json_safe(paths["plan"])
        if prev_plan and prev_plan.get("date") and prev_plan.get("date") != day_iso:
            auditor.log_event(day_iso + " 09:00", "state_note", skill="replay",
                              summary="Prior-day plan.json (%s) on disk at new session open" % prev_plan.get("date"))

        say("\n=== SESSION %s (%s) | mode=%s speed=%sx ===" % (day_iso, day.strftime("%A"), cur_mode, speed))
        day_pulse_blocked, daily_hit_syms = _run_premarket(
            day, feed, feed_dir, paths, auditor, metrics, min_price, min_volume, max_vix, min_nifty_pct, say)

        active_trade, tried_today, day_trades_done = None, set(), 0
        for tick_utc in session_ticks(day, interval):
            if aborted:
                break
            metrics["ticks_processed"] += 1
            tick_ist, tick_str = to_ist(tick_utc), fmt_ist(tick_utc)
            snap = feed.materialize_tick(tick_utc, feed_dir, interval=interval)
            violations = feed.verify_no_lookahead(snap["written"], tick_utc)
            if violations:
                auditor.add_issue("CRITICAL", "lookahead", tick_str, "replay",
                                  "Look-ahead violation in materialized feed", "; ".join(violations))
            _, _, _, exc_q, cmd_q = call_skill("alerts", ["quote"] + list(feed.symbols) + [
                "--offline", snap["alerts_dir"], "--now", tick_str, "--write", paths["prices"], "--json"])
            if exc_q:
                auditor.add_issue("HIGH", "pipeline", tick_str, "trader-alerts", "alerts.py quote raised exception", exc_q, repro_cmd=cmd_q)

            if active_trade is not None:
                active_trade, cur_mode, aborted = manage_open_trade(
                    active_trade, tick_utc, tick_ist, tick_str, feed, snap, paths, auditor,
                    metrics, interval, flat_by_t, breakeven_at, cur_mode, input_fn, say)
                if aborted:
                    break

            if (active_trade is None and not day_pulse_blocked and day_trades_done < max_trades_day
                    and or_first_close <= tick_ist.time() <= no_after_t):
                for cand in _scan_orb_candidates(tick_utc, tick_str, feed, snap, paths, auditor, metrics,
                                                 interval, or_minutes, min_price, min_volume, tried_today, rank_by, require_nifty_green):
                    if active_trade is not None or day_trades_done >= max_trades_day or aborted:
                        break
                    if require_daily_hit and cand not in daily_hit_syms:
                        tried_today.add(cand)
                        metrics["filtered_out"]["no_daily_setup"] = metrics["filtered_out"].get("no_daily_setup", 0) + 1
                        continue
                    kw = dict(interval=interval, or_minutes=or_minutes, stop_rule=stop_rule, target_rule=target_rule,
                              min_rr=min_rr, skip_timemachine=skip_timemachine, tm_replays=tm_replays,
                              min_volume_x=min_volume_x, min_stop_pct=min_stop_pct, min_net_rr=min_net_rr,
                              gate_timemachine=gate_timemachine, max_trigger_age=max_trigger_age, input_fn=input_fn, say_fn=say)
                    entry_res = evaluate_and_enter_candidate(cand, tick_utc, tick_str, feed, snap, paths, cfg, auditor, metrics, mode=cur_mode, **kw)
                    if entry_res == "quit":
                        aborted = True; break
                    if entry_res == "auto":
                        cur_mode = "auto"
                        entry_res = evaluate_and_enter_candidate(cand, tick_utc, tick_str, feed, snap, paths, cfg, auditor, metrics, mode="auto", **kw)
                    if entry_res == "waiting":
                        continue
                    tried_today.add(cand)
                    if isinstance(entry_res, dict):
                        active_trade = entry_res; day_trades_done += 1
            pace_sleep(STEP_SECONDS[interval], speed, sleep_fn)

        still_open = open_positions(paths["portfolio"])
        if still_open and str(cfg.get("product", "MIS")).upper() == "MIS":
            auditor.add_issue("CRITICAL", "execution", day_iso + " 15:30", "trader-broker",
                              "Open MIS position left past 15:15 IST flat_by / EOD",
                              "Open MIS shares at EOD %s: %s (risk of broker ~15:20 auto-square-off penalty)." % (day_iso, json.dumps(still_open)))
        pf_end = read_json_safe(paths["portfolio"], {}) or {}
        end_cash, end_ch = float(pf_end.get("cash", day_start_cash)), float(pf_end.get("charges_paid", day_start_ch))
        metrics["day_summaries"].append({
            "date": day_iso, "trades": day_trades_done, "net_pnl_inr": round(end_cash - day_start_cash, 2),
            "charges_inr": round(end_ch - day_start_ch, 2), "end_cash_inr": round(end_cash, 2), "open_positions": still_open,
        })
        say("  [15:30 IST] EOD %s: trades=%d, net P&L=%.2f INR (charges %.2f INR), cash=%.2f INR." % (
            day_iso, day_trades_done, round(end_cash - day_start_cash, 2), round(end_ch - day_start_ch, 2), end_cash))

    pf_final = read_json_safe(paths["portfolio"], {}) or {}
    final_cash = float(pf_final.get("cash", init_budget))
    summary = {
        "schema": "day-trader-replay-run/v1", "bundle": os.path.abspath(bundle_dir),
        "run_dir": os.path.abspath(run_dir), "mode": mode, "interval": interval, "speed": speed,
        "filters": filters_applied, "sessions": sessions, "symbols": feed.symbols,
        "initial_cash_inr": round(init_budget, 2), "final_cash_inr": round(final_cash, 2),
        "net_pnl_inr": round(final_cash - init_budget, 2),
        "total_charges_inr": round(float(pf_final.get("charges_paid", 0.0)), 2),
        "aborted": aborted, "metrics": metrics, "issue_counts": auditor.counts(),
        "total_issues": len(auditor.issues),
    }
    write_json(os.path.join(run_dir, "summary.json"), summary)
    write_json(os.path.join(run_dir, "issues.json"), {"counts": auditor.counts(), "issues": auditor.issues})
    with open(os.path.join(run_dir, "report.md"), "w", encoding="utf-8") as fh:
        fh.write(format_report_md(summary, auditor.issues))
    return summary
