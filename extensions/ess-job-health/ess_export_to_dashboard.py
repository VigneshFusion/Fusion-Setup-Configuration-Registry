#!/usr/bin/env python3
"""Turn an ESS job history CSV export into the ESS Job Health dashboard's data files.

Input: a CSV with these columns (an OTBI/BI Publisher extract of ESS request history):
  REQUESTID, PROCESS_START_DATE, SUBMITTED_BY, REQUEST_STATE, JOBNAME, SCHEDULE_WAIT_TIME,
  SUBMISSION_DATE, REQUESTED_START_DATE, DAYS, PARENT_REQUESTID, PRODUCT2, JOB_NAME2,
  PROCESS_END_DATE, EXECUTION_TIME

Output: summary.json, hourly.json, products.json, jobs.json and issues.json, each shaped
{"rows": [...], "meta": [...]}. Rows are aggregated so the dashboard never ships every
request. SUBMITTED_BY (people's names and emails) is read for nothing and never written.

Windows are anchored at the latest timestamp in the file and use PROCESS_START_DATE:
  "24h" = processes started in the last 24 hours, "72h" = every row in the file.

Usage:
  python3 -I ess_export_to_dashboard.py EXPORT.csv OUTPUT_DIR [--in-flight-minutes 60]
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

STATUS = {
    "SUCCEEDED": "Succeeded", "WARNING": "Warning", "ERROR": "Error", "CANCELLED": "Cancelled",
    "RUNNING": "Running", "PAUSED": "Paused", "WAIT": "Waiting", "READY": "Waiting",
    "BLOCKED": "Waiting", "HOLD": "Waiting", "ERROR_AUTO_RETRY": "Error", "ERROR_MANUAL_RECOVERY": "Error",
    "EXPIRED": "Error", "VALIDATION_FAILED": "Error", "FINISHED": "Succeeded", "COMPLETED": "Succeeded",
}
ORDER = ["Succeeded", "Warning", "Error", "Cancelled", "Running", "Paused", "Waiting", "Other"]
FINISHED = {"Succeeded", "Warning", "Error", "Cancelled"}
# Display time zones. Source timestamps carry their own offset (UTC in the export).
TIME_ZONES = {"CT": ZoneInfo("America/Chicago"), "IST": ZoneInfo("Asia/Kolkata")}
IN_FLIGHT = {"Running", "Paused", "Waiting"}


def ts(value: str | None) -> datetime | None:
    if not value or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        t = datetime.fromisoformat(text)
    except ValueError:
        return None
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def iso(t: datetime | None) -> str | None:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ") if t else None


def num(value: str | None) -> float | None:
    try:
        v = float(value) if value not in (None, "") else None
    except ValueError:
        return None
    return v if v is not None and math.isfinite(v) else None


def pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    i = (len(s) - 1) * p
    lo, hi = math.floor(i), math.ceil(i)
    return round(s[lo] + (s[hi] - s[lo]) * (i - lo), 2)


def rate(part: int, whole: int) -> float | None:
    return round(100 * part / whole, 2) if whole else None


def clean(value: str | None) -> str | None:
    """Blank and the export's literal "NA" both mean no value."""
    text = (value or "").strip()
    return None if not text or text.upper() in {"NA", "N/A", "NULL"} else text


def load(path: Path) -> list[dict]:
    rows = []
    with path.open(encoding="utf-8-sig", newline="") as fh:
        for r in csv.DictReader(fh):
            product = clean(r.get("PRODUCT2")) or "Unknown product"
            job = clean(r.get("JOBNAME")) or clean(r.get("JOB_NAME2")) or f"Unnamed job ({product})"
            state = (r.get("REQUEST_STATE") or "").strip().upper()
            parent = clean(r.get("PARENT_REQUESTID"))
            rows.append({
                "requestId": (r.get("REQUESTID") or "").strip(),
                "parentRequestId": parent,
                "job": job,
                "product": product,
                "state": state,
                "status": STATUS.get(state, "Other"),
                "submitted": ts(r.get("SUBMISSION_DATE")),
                "started": ts(r.get("PROCESS_START_DATE")),
                "ended": ts(r.get("PROCESS_END_DATE")),
                "run": num(r.get("EXECUTION_TIME")),
                "wait": num(r.get("SCHEDULE_WAIT_TIME")),
            })
    return rows


def summarize(rows: list[dict], window: str, now: datetime, in_flight_min: float) -> dict:
    c = Counter(r["status"] for r in rows)
    finished = sum(c[s] for s in FINISHED)
    runs = [r["run"] for r in rows if r["status"] in FINISHED and r["run"] is not None]
    waits = [r["wait"] for r in rows if r["wait"] is not None]
    long_in_flight = sum(1 for r in rows if r["status"] in IN_FLIGHT and r["started"]
                         and (now - r["started"]).total_seconds() / 60 >= in_flight_min)
    long_runs = sum(1 for v in runs if v >= in_flight_min)
    return {
        "window": window, "total": len(rows), "finished": finished,
        "succeeded": c["Succeeded"], "warnings": c["Warning"], "errors": c["Error"], "cancelled": c["Cancelled"],
        "running": c["Running"], "paused": c["Paused"], "waiting": c["Waiting"],
        "inFlight": c["Running"] + c["Paused"] + c["Waiting"], "longInFlight": long_in_flight,
        "ok": c["Succeeded"] + c["Warning"],
        "successRate": rate(c["Succeeded"] + c["Warning"], finished),
        "errorRate": rate(c["Error"], finished), "warningRate": rate(c["Warning"], finished),
        "medianRunMin": pct(runs, 0.5), "p95RunMin": pct(runs, 0.95), "longRuns": long_runs,
        "medianWaitMin": pct(waits, 0.5), "p95WaitMin": pct(waits, 0.95),
        "jobs": len({r["job"] for r in rows}),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("csv", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--in-flight-minutes", type=float, default=60)
    args = ap.parse_args()

    rows = load(args.csv)
    stamps = [t for r in rows for t in (r["started"], r["ended"], r["submitted"]) if t]
    if not rows or not stamps:
        sys.exit("No usable rows in the export.")
    now = max(stamps)
    cut24 = now - timedelta(hours=24)
    windows = {
        "24h": [r for r in rows if r["started"] and r["started"] >= cut24],
        "72h": rows,
    }
    prior = [r for r in rows if r["started"] and r["started"] < cut24]

    summary = []
    for name, subset in windows.items():
        s = summarize(subset, name, now, args.in_flight_minutes)
        if name == "24h":
            p = summarize(prior, "prior", now, args.in_flight_minutes)
            s["errorRatePrior"] = p["errorRate"]
            s["warningRatePrior"] = p["warningRate"]
            s["successRatePrior"] = p["successRate"]
            s["priorHours"] = round((cut24 - min(r["started"] for r in prior)).total_seconds() / 3600) if prior else None
        summary.append(s)

    # Requests per hour by outcome, bucketed on each display time zone's own clock hours.
    # IST is UTC+5:30, so its hours start at :30 UTC; CT follows US daylight saving.
    hourly = []
    for tz_name, zone in TIME_ZONES.items():
        counts = Counter()
        for r in rows:
            if r["started"]:
                local = r["started"].astimezone(zone).replace(minute=0, second=0, microsecond=0)
                counts[(local.astimezone(timezone.utc), r["status"])] += 1
        hours = sorted({h for h, _ in counts})
        if not hours:
            continue
        h = hours[0]
        while h <= hours[-1]:
            local = h.astimezone(zone)
            for s in ORDER:
                n = counts.get((h, s), 0)
                if n or s in FINISHED:
                    hourly.append({"key": f"{tz_name}|{iso(h)}|{s}", "tz": tz_name, "hour": iso(h),
                                   "localHour": local.strftime("%Y-%m-%d %H:%M"), "status": s, "count": n})
            h += timedelta(hours=1)

    products, jobs = [], []
    for name, subset in windows.items():
        by_product, by_job = defaultdict(list), defaultdict(list)
        for r in subset:
            by_product[r["product"]].append(r)
            by_job[(r["job"], r["product"])].append(r)
        for product, rs in by_product.items():
            c = Counter(r["status"] for r in rs)
            fin = sum(c[s] for s in FINISHED)
            products.append({"key": f"{name}|{product}", "window": name, "product": product, "total": len(rs),
                             "errors": c["Error"], "warnings": c["Warning"], "cancelled": c["Cancelled"],
                             "errorRate": rate(c["Error"], fin)})
        for (job, product), rs in by_job.items():
            c = Counter(r["status"] for r in rs)
            fin = sum(c[s] for s in FINISHED)
            runs = [r["run"] for r in rs if r["status"] in FINISHED and r["run"] is not None]
            waits = [r["wait"] for r in rs if r["wait"] is not None]
            errs = [r["ended"] or r["started"] for r in rs if r["status"] == "Error" and (r["ended"] or r["started"])]
            jobs.append({"key": f"{name}|{product}|{job}", "window": name, "job": job, "product": product,
                         "total": len(rs), "finished": fin, "errors": c["Error"], "warnings": c["Warning"],
                         "errorRate": rate(c["Error"], fin),
                         "medianRunMin": pct(runs, 0.5), "p95RunMin": pct(runs, 0.95),
                         "maxRunMin": round(max(runs), 2) if runs else None,
                         "medianWaitMin": pct(waits, 0.5), "p95WaitMin": pct(waits, 0.95),
                         "lastError": iso(max(errs)) if errs else None})

    # Individual requests worth looking at: errors, cancellations, in-flight, long runs.
    issues = []
    for r in rows:
        in_flight_min = (now - r["started"]).total_seconds() / 60 if r["started"] and r["status"] in IN_FLIGHT else None
        if r["status"] in {"Error", "Cancelled"}:
            reason = r["status"]
        elif r["status"] in IN_FLIGHT:
            reason = f"Still {r['status'].lower()}"
        elif r["run"] is not None and r["run"] >= args.in_flight_minutes:
            reason = "Long run"
        else:
            continue
        issues.append({"requestId": r["requestId"], "parentRequestId": r["parentRequestId"], "job": r["job"],
                       "product": r["product"], "status": r["status"], "reason": reason,
                       "in24h": bool(r["started"] and r["started"] >= cut24),
                       "submitted": iso(r["submitted"]), "started": iso(r["started"]), "ended": iso(r["ended"]),
                       "runMin": round(in_flight_min, 2) if in_flight_min is not None else r["run"],
                       "waitMin": r["wait"]})
    issues.sort(key=lambda i: i["ended"] or i["started"] or "", reverse=True)

    code = Path(__file__).read_text(encoding="utf-8")
    meta = [
        {"label": "Input", "value": args.csv.name},
        {"label": "Rows read", "value": str(len(rows))},
        {"label": "Data ends (UTC)", "value": iso(now)},
        {"label": "Data starts (UTC)", "value": iso(min(r["started"] for r in rows if r["started"]))},
        {"label": "Long-run limit", "value": f"{args.in_flight_minutes:g} minutes"},
        {"label": "Left out", "value": "SUBMITTED_BY (people's names and emails)"},
        {"label": "ess_export_to_dashboard.py", "value": code, "type": "code", "lang": "python"},
    ]
    args.out.mkdir(parents=True, exist_ok=True)
    for name, data in {"summary": summary, "hourly": hourly, "products": products, "jobs": jobs, "issues": issues}.items():
        (args.out / f"{name}.json").write_text(json.dumps({"rows": data, "meta": meta}, ensure_ascii=False), encoding="utf-8")
        print(f"{name}: {len(data)} rows")
    print(json.dumps(summary, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
