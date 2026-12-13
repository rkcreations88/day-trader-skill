"""IssueAuditor event/issue logger and Markdown report renderer for replay.py."""

import json
import os

SEVERITY_ORDER = {"CRITICAL": 0, "HIGH": 1, "WARN": 2, "INFO": 3}


class IssueAuditor(object):
    def __init__(self, events_path):
        self.issues = []
        self.events_path = events_path
        d = os.path.dirname(events_path)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(events_path, "w", encoding="utf-8"):
            pass

    def log_event(self, at_ist, kind, skill="", symbol="", summary="", data=None):
        rec = {"at_ist": at_ist, "kind": kind, "skill": skill, "symbol": symbol, "summary": summary}
        if data is not None:
            rec["data"] = data
        with open(self.events_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")

    def add_issue(self, severity, category, at_ist, skill, title, detail, symbol="", repro_cmd=""):
        item = {
            "id": "ISS-%03d" % (len(self.issues) + 1), "severity": severity, "category": category,
            "at_ist": at_ist, "skill": skill, "symbol": symbol,
            "title": title, "detail": detail, "repro_cmd": repro_cmd,
        }
        self.issues.append(item)
        self.log_event(at_ist, "issue", skill=skill, symbol=symbol,
                       summary="[%s/%s] %s" % (severity, category, title), data={"id": item["id"]})
        return item

    def counts(self):
        out = {"CRITICAL": 0, "HIGH": 0, "WARN": 0, "INFO": 0}
        for it in self.issues:
            out[it["severity"]] = out.get(it["severity"], 0) + 1
        return out


def format_report_md(summary, issues):
    m, ic = summary["metrics"], summary["issue_counts"]
    lines = [
        "# 1-Week Historical Replay Report", "",
        "- **Sessions replayed**: %s (%d)" % (", ".join(summary["sessions"]), m["sessions_replayed"]),
        "- **Symbols**: %s" % ", ".join(summary["symbols"]),
        "- **Interval / Mode / Speed**: `%s` / `%s` / `%sx`" % (summary["interval"], summary["mode"], summary["speed"]),
        "- **Paper Cash**: INR %.2f -> INR %.2f (net P&L: %+.2f INR, charges: %.2f INR)" % (
            summary["initial_cash_inr"], summary["final_cash_inr"], summary["net_pnl_inr"], summary["total_charges_inr"]),
        "- **Pipeline Totals**: %d ticks | %d daily hits | %d ORB triggers | %d risk PASS / %d BLOCK | %d entered / %d exited" % (
            m["ticks_processed"], m["daily_hits"], m["orb_triggers"],
            m["risk_passed"], m["risk_blocked"], m["trades_entered"], m["trades_exited"]),
        "- **Filtered Out**: %s" % (", ".join("%s=%d" % (k, v) for k, v in sorted((m.get("filtered_out") or {}).items())) or "none"),
        "- **Issues Found**: %d total (CRITICAL: %d, HIGH: %d, WARN: %d, INFO: %d)" % (
            summary["total_issues"], ic.get("CRITICAL", 0), ic.get("HIGH", 0), ic.get("WARN", 0), ic.get("INFO", 0)),
        "", "## Daily Summary", "",
        "| Date | Trades | Net P&L (INR) | Charges (INR) | End Cash (INR) | Open EOD |",
        "| --- | ---: | ---: | ---: | ---: | --- |",
    ]
    for d in m.get("day_summaries") or []:
        open_str = ", ".join("%s:%d" % (k, v) for k, v in sorted((d.get("open_positions") or {}).items())) or "none"
        lines.append("| %s | %d | %+.2f | %.2f | %.2f | %s |" % (
            d["date"], d["trades"], d["net_pnl_inr"], d["charges_inr"], d["end_cash_inr"], open_str))
    lines.extend(["", "## Paper Trades", ""])
    if m.get("trades"):
        lines.extend(["| Date | Symbol | Qty | Entry | Exit | Reason | Gross P&L (INR) | Gross R |",
                      "| --- | --- | ---: | ---: | ---: | --- | ---: | ---: |"])
        for t in m["trades"]:
            lines.append("| %s | %s | %d | %.2f (%s) | %.2f (%s) | %s | %+.2f | %+.2fR |" % (
                t["date"], t["symbol"], t["qty"], t["entry_price"], t["entered_at"][11:],
                t["exit_price"], t["exited_at"][11:], t["exit_reason"], t["gross_pnl_inr"], t["gross_r"]))
    else:
        lines.append("No completed paper trades in this run.")
    lines.extend(["", "## Issues & Diagnostic Findings", ""])
    if not issues:
        lines.append("No issues detected.")
    else:
        ordered = sorted(issues, key=lambda it: (SEVERITY_ORDER.get(it["severity"], 9), it["at_ist"], it["id"]))
        for it in ordered:
            sym_tag = (" [%s]" % it["symbol"]) if it.get("symbol") else ""
            lines.append("- **%s [%s / %s]** `%s` (`%s`%s): %s" % (
                it["id"], it["severity"], it["category"], it["at_ist"], it["skill"], sym_tag, it["title"]))
            lines.append("  - %s" % it["detail"])
            if it.get("repro_cmd"):
                lines.append("  - Repro: `%s`" % it["repro_cmd"])
    lines.extend(["", "Paper-only historical replay for diagnostics. Education and tooling, not financial advice.", ""])
    return "\n".join(lines)
