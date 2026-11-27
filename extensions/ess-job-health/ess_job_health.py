#!/usr/bin/env python3
"""Collect a read-only ESS (scheduled process) health snapshot from Oracle Fusion.

The snapshot lists every ESS request submitted in a recent window, with a
normalized status, run and wait times, and flags for long-running and stuck
requests. It is written as JSON shaped ``{"rows": [...], "meta": [...]}`` so
the ESS Job Health dashboard can load it directly.

Read-only: this script only issues GET requests to
``/ess/rest/scheduler/v1/requests``. It never submits, cancels or changes a job.
It reuses FSCR's core ESS helpers and OAuth flow, so the same
``core/auth/fusionEnv.properties`` and token cache apply.

Examples (run from the FSCR repository root):

    # Live: last 24 hours from the environment in fusionEnv.properties
    python3 extensions/ess-job-health/ess_job_health.py --project-id <project_id>

    # Sample data, no network
    python3 extensions/ess-job-health/ess_job_health.py --project-id <project_id> --demo
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import random
import sys
import urllib.parse
from pathlib import Path
from typing import Any

SCRIPT_PATH = Path(__file__).resolve()


def find_repo_root() -> Path:
    for candidate in SCRIPT_PATH.parents:
        if (candidate / "core").is_dir() and (candidate / "project").is_dir():
            return candidate
    raise SystemExit("Could not find the FSCR repository root above this script.")


REPO_ROOT = find_repo_root()
# FSCR keeps exports inside the implementation project workspace: project/<project_id>/exports/.
DEFAULT_PROPERTIES = REPO_ROOT / "core" / "auth" / "fusionEnv.properties"
ESS_SCRIPTS = REPO_ROOT / "core" / "fusion-api" / "ess-job-submitter" / "scripts"

ERROR_MESSAGE_LIMIT = 240

# Normalized status names shown on the dashboard.
SUCCEEDED, WARNING, ERROR, CANCELLED, RUNNING, WAITING, OTHER = (
    "Succeeded", "Warning", "Error", "Cancelled", "Running", "Waiting", "Other",
)
FINISHED_STATUSES = {SUCCEEDED, WARNING, ERROR, CANCELLED}

_STATE_MAP = [
    # (tokens found in state/cause, status). First match wins.
    ({"WARNING"}, WARNING),
    ({"ERROR", "FAILED", "VALIDATION_FAILED", "EXPIRED", "TIMEOUT", "TIMED_OUT"}, ERROR),
    ({"CANCELLED", "CANCELED", "CANCELLING", "CANCEL"}, CANCELLED),
    ({"SUCCEEDED", "SUCCESS", "PROCESS_SUCCESS", "COMPLETED", "FINISHED"}, SUCCEEDED),
    ({"RUNNING", "PAUSED"}, RUNNING),
    ({"WAIT", "WAITING", "READY", "BLOCKED", "HOLD", "PENDING", "PENDING_VALIDATION", "SCHEDULED"}, WAITING),
]


def _tokens(value: Any) -> set[str]:
    text = str(value or "").strip().upper()
    if not text:
        return set()
    normalized = "".join(ch if ch.isalnum() else "_" for ch in text)
    parts = {p for p in normalized.split("_") if p}
    return parts | {normalized}


def normalize_status(item: dict[str, Any]) -> str:
    """Map raw ESS state/cause/error fields to one dashboard status."""
    state_tokens = _tokens(item.get("state")) | _tokens(item.get("stateDescription"))
    cause_tokens = _tokens(item.get("cause"))
    for tokens in (state_tokens, cause_tokens):
        for keys, status in _STATE_MAP:
            if tokens & keys:
                return status
    if item.get("errorType") or item.get("errorWarningMessage"):
        return ERROR
    if item.get("completedTime") or item.get("processEndTime"):
        return SUCCEEDED
    return OTHER


def parse_time(value: Any) -> dt.datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def iso(value: dt.datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def minutes_between(start: dt.datetime | None, end: dt.datetime | None) -> float | None:
    if start is None or end is None:
        return None
    return round(max(0.0, (end - start).total_seconds()) / 60.0, 1)


def short_job_name(item: dict[str, Any]) -> str:
    name = str(item.get("jobDisplayName") or "").strip()
    if name:
        return name
    definition = str(item.get("jobDefinitionId") or "").strip()
    if not definition:
        return "Unknown job"
    # JobDefinition://oracle/apps/ess/.../JobName or a plain path
    return definition.rstrip("/").rsplit("/", 1)[-1] or definition


def trim_message(value: Any) -> str | None:
    if not value:
        return None
    text = " ".join(str(value).split())
    if len(text) > ERROR_MESSAGE_LIMIT:
        text = text[: ERROR_MESSAGE_LIMIT - 1] + "…"
    return text


def to_row(item: dict[str, Any], now: dt.datetime, long_running_min: float, stuck_min: float) -> dict[str, Any]:
    status = normalize_status(item)
    submitted = parse_time(item.get("submissionTime"))
    scheduled = parse_time(item.get("scheduledTime"))
    started = parse_time(item.get("processStartTime"))
    ended = parse_time(item.get("processEndTime")) or parse_time(item.get("completedTime"))
    if status in FINISHED_STATUSES and ended is None:
        ended = None  # finished without an end time; leave run time empty

    queued_from = max(filter(None, [submitted, scheduled]), default=None)
    if started is not None:
        wait_minutes = minutes_between(queued_from, started)
    elif status == WAITING:
        wait_minutes = minutes_between(queued_from, now)
    else:
        wait_minutes = None

    if status == RUNNING:
        run_minutes = minutes_between(started, now)
    else:
        run_minutes = minutes_between(started, ended)

    flag = None
    if status == RUNNING and run_minutes is not None and run_minutes >= long_running_min:
        flag = "Long-running"
    elif status == WAITING and wait_minutes is not None and wait_minutes >= stuck_min:
        flag = "Stuck waiting"

    message = None
    if status in {ERROR, WARNING}:
        message = trim_message(item.get("errorWarningMessage") or item.get("causeDescription"))

    return {
        "requestId": str(item.get("requestId") or item.get("id") or ""),
        "job": short_job_name(item),
        "jobDefinitionId": item.get("jobDefinitionId"),
        "application": item.get("application"),
        "status": status,
        "rawState": item.get("state"),
        "submitted": iso(submitted),
        "started": iso(started),
        "ended": iso(ended) if status in FINISHED_STATUSES else None,
        "waitMinutes": wait_minutes,
        "runMinutes": run_minutes,
        "flag": flag,
        "message": message,
    }


# --------------------------------------------------------------------------- live


def fetch_requests(props: dict[str, str], token: str, since: dt.datetime, page_size: int,
                   max_requests: int, timeout: int) -> tuple[list[dict[str, Any]], bool]:
    """Page through ESS requests submitted since ``since``. Returns (items, truncated)."""
    from ess_job_submitter import DEFAULT_STATUS_FIELDS, ESS_REQUESTS_RESOURCE, build_url, request_json

    query = f'submissionTime ge "{iso(since)}"'
    items: list[dict[str, Any]] = []
    offset = 0
    while True:
        params = {
            "q": query,
            "orderBy": "submissionTime:desc",
            "fields": ",".join(DEFAULT_STATUS_FIELDS),
            "limit": str(page_size),
            "offset": str(offset),
        }
        body = request_json(
            props,
            build_url(props, ESS_REQUESTS_RESOURCE, params),
            method="GET",
            access_token=token,
            timeout=timeout,
        ).body
        page = body.get("items", [])
        if not isinstance(page, list):
            raise RuntimeError("Expected an items array from the ESS requests list")
        items.extend(i for i in page if isinstance(i, dict))
        if len(items) >= max_requests:
            return items[:max_requests], True
        has_more = body.get("hasMore")
        if not page or has_more is False or (has_more is None and len(page) < page_size):
            return items, False
        offset += len(page)


def collect_live(args: argparse.Namespace) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    sys.path.insert(0, str(ESS_SCRIPTS))
    from ess_job_submitter import FusionHttpError, get_token, read_properties, require_props

    props = read_properties(Path(args.properties))
    require_props(props, ["environment", "restBaseUrl"])
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=args.hours)

    token = get_token(props, args)
    try:
        items, truncated = fetch_requests(props, token, since, args.page_size, args.max_requests, args.timeout)
    except FusionHttpError as exc:
        if exc.status_code not in {401, 403} or args.access_token:
            raise
        print("Cached access token was rejected by Fusion. Running login flow again.", file=sys.stderr)
        token = get_token(props, args, force_login=True)
        items, truncated = fetch_requests(props, token, since, args.page_size, args.max_requests, args.timeout)

    context = {
        "source": "Oracle Fusion Scheduler REST API (GET /ess/rest/scheduler/v1/requests)",
        "environment": props.get("environment"),
        "host": urllib.parse.urlparse(props.get("restBaseUrl", "")).netloc,
        "truncated": truncated,
    }
    return items, context


# --------------------------------------------------------------------------- demo

_DEMO_JOBS = [
    # (display name, definition, application, runs per day, mean run minutes, error rate)
    ("Import Payables Invoices", "/oracle/apps/ess/financials/payables/invoices/transactions/APXIIMPT", "FinancialsEss", 48, 6, 0.08),
    ("Create Accounting", "/oracle/apps/ess/financials/subledgerAccounting/shared/XLAACCPB", "FinancialsEss", 24, 14, 0.04),
    ("Import Journals", "/oracle/apps/ess/financials/generalLedger/programs/common/JournalImportLauncher", "FinancialsEss", 12, 9, 0.17),
    ("Load Interface File for Import", "/oracle/apps/ess/financials/commonModules/shared/common/interfaceLoader/InterfaceLoaderController", "FinancialsEss", 40, 2, 0.05),
    ("Synchronize Person Records", "/oracle/apps/ess/hcm/users/SyncPersonRecords", "HcmEss", 4, 22, 0.0),
    ("Refresh Manager Hierarchy", "/oracle/apps/ess/hcm/hr/RefreshManagerHierarchy", "HcmEss", 2, 35, 0.0),
    ("Send Pending LDAP Requests", "/oracle/apps/ess/hcm/users/SendPendingLDAPRequests", "HcmEss", 96, 1, 0.01),
    ("Update Person Search Keywords", "/oracle/apps/ess/hcm/search/UpdatePersonKeywords", "HcmEss", 1, 75, 0.0),
    ("Import Orders", "/oracle/apps/ess/scm/doo/orderImport/ImportSalesOrders", "ScmEss", 30, 4, 0.1),
    ("Plan Inventory Replenishment", "/oracle/apps/ess/scm/inventory/replenishment/MinMaxPlanning", "ScmEss", 6, 18, 0.0),
    ("Refresh Sales Forecast", "/oracle/apps/ess/cx/sales/forecast/RefreshForecast", "CrmEss", 3, 12, 0.0),
]

_DEMO_ERRORS = {
    "Import Payables Invoices": "Invoice import rejected 14 lines: supplier site is inactive for the invoicing business unit.",
    "Create Accounting": "Accounting not created for 3 events: the accounting period is closed for the ledger.",
    "Import Journals": "Journal import failed: the journal source and category combination is not defined for the data access set.",
    "Load Interface File for Import": "The uploaded ZIP file does not contain the expected CSV for the selected import process.",
    "Import Orders": "Order import error: the item is not enabled for the fulfillment organization.",
    "Send Pending LDAP Requests": "Request completed with warnings: 2 user accounts could not be synchronized.",
}


def demo_items(now: dt.datetime, hours: int, seed: int) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    start = now - dt.timedelta(hours=hours)
    items: list[dict[str, Any]] = []
    next_id = 812_400_000
    for name, definition, app, per_day, mean_run, error_rate in _DEMO_JOBS:
        count = max(1, round(per_day * hours / 24))
        for _ in range(count):
            next_id += rng.randint(1, 40)
            submitted = start + dt.timedelta(seconds=rng.uniform(0, hours * 3600))
            wait = dt.timedelta(minutes=rng.expovariate(1 / 1.5))
            started = submitted + wait
            run = dt.timedelta(minutes=max(0.2, rng.gauss(mean_run, mean_run * 0.35)))
            ended = started + run
            item: dict[str, Any] = {
                "requestId": next_id,
                "jobDefinitionId": f"JobDefinition:/{definition}",
                "jobDisplayName": name,
                "application": app,
                "submissionTime": iso(submitted),
                "scheduledTime": iso(submitted),
            }
            if started > now:
                item.update(state="WAIT")
            elif ended > now:
                item.update(state="RUNNING", processStartTime=iso(started))
            else:
                roll = rng.random()
                if roll < error_rate:
                    state = "WARNING" if name == "Send Pending LDAP Requests" else "ERROR"
                    item.update(state=state, errorWarningMessage=_DEMO_ERRORS.get(name, "Process failed."))
                elif roll < error_rate + 0.01:
                    item.update(state="CANCELLED")
                else:
                    item.update(state="SUCCEEDED", cause="PROCESS_SUCCESS")
                item.update(processStartTime=iso(started), processEndTime=iso(ended), completedTime=iso(ended))
            items.append(item)

    # A few situations worth seeing on the dashboard.
    next_id += 50
    items.append({  # a job stuck behind an incompatibility
        "requestId": next_id, "jobDisplayName": "Create Accounting", "application": "FinancialsEss",
        "jobDefinitionId": "JobDefinition://oracle/apps/ess/financials/subledgerAccounting/shared/XLAACCPB",
        "state": "BLOCKED", "submissionTime": iso(now - dt.timedelta(minutes=52)),
    })
    items.append({
        "requestId": next_id + 1, "jobDisplayName": "Import Orders", "application": "ScmEss",
        "jobDefinitionId": "JobDefinition://oracle/apps/ess/scm/doo/orderImport/ImportSalesOrders",
        "state": "WAIT", "submissionTime": iso(now - dt.timedelta(minutes=41)),
    })
    items.append({  # a long runner
        "requestId": next_id + 2, "jobDisplayName": "Update Person Search Keywords", "application": "HcmEss",
        "jobDefinitionId": "JobDefinition://oracle/apps/ess/hcm/search/UpdatePersonKeywords",
        "state": "RUNNING", "submissionTime": iso(now - dt.timedelta(minutes=140)),
        "processStartTime": iso(now - dt.timedelta(minutes=137)),
    })
    items.sort(key=lambda i: i["submissionTime"], reverse=True)
    return items


# --------------------------------------------------------------------------- output


def build_snapshot(items: list[dict[str, Any]], context: dict[str, Any], args: argparse.Namespace,
                   now: dt.datetime) -> dict[str, Any]:
    rows = [to_row(i, now, args.long_running_minutes, args.stuck_minutes) for i in items]
    rows.sort(key=lambda r: r["submitted"] or "", reverse=True)
    meta = [
        {"label": "Collected at (UTC)", "value": iso(now)},
        {"label": "Window", "value": f"Requests submitted in the last {args.hours} hours"},
        {"label": "Source", "value": context["source"]},
        {"label": "Environment", "value": str(context.get("environment") or "not recorded")},
        {"label": "Long-running threshold", "value": f"Running for {args.long_running_minutes:g} minutes or more"},
        {"label": "Stuck threshold", "value": f"Waiting for {args.stuck_minutes:g} minutes or more"},
        {"label": "Requests in snapshot", "value": str(len(rows))},
        {"label": "Truncated", "value": "yes - raise --max-requests" if context.get("truncated") else "no"},
        {"label": "ess_job_health.py", "value": SCRIPT_PATH.read_text(encoding="utf-8"), "type": "code", "lang": "python"},
    ]
    return {"rows": rows, "meta": meta}


def write_snapshot(snapshot: dict[str, Any], output_dir: Path, demo: bool, now: dt.datetime) -> list[Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    prefix = "ess-job-health-sample" if demo else "ess-job-health"
    rendered = json.dumps(snapshot, indent=1, ensure_ascii=False) + "\n"
    paths = [output_dir / f"{prefix}-{stamp}.json", output_dir / f"{prefix}-latest.json"]
    for path in paths:
        path.write_text(rendered, encoding="utf-8")
    return paths


def summarize(rows: list[dict[str, Any]]) -> str:
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    finished = sum(counts.get(s, 0) for s in FINISHED_STATUSES)
    ok = counts.get(SUCCEEDED, 0) + counts.get(WARNING, 0)
    rate = f"{100 * ok / finished:.1f}%" if finished else "n/a"
    flagged = sum(1 for r in rows if r["flag"])
    parts = ", ".join(f"{k}: {v}" for k, v in sorted(counts.items()))
    return f"{len(rows)} requests ({parts}). Success rate {rate}. Needs attention: {flagged}."


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Collect a read-only ESS job health snapshot from Oracle Fusion.")
    parser.add_argument("--hours", type=int, default=24, help="Look-back window in hours (default 24).")
    parser.add_argument("--long-running-minutes", type=float, default=60, help="Flag running requests at or above this (default 60).")
    parser.add_argument("--stuck-minutes", type=float, default=30, help="Flag waiting requests at or above this (default 30).")
    parser.add_argument("--page-size", type=int, default=200, help="Requests per REST page (default 200).")
    parser.add_argument("--max-requests", type=int, default=10000, help="Stop after this many requests (default 10000).")
    parser.add_argument("--project-id", default=os.environ.get("FSCR_PROJECT_ID"),
                        help="FSCR project workspace id; snapshots go to project/<id>/exports/ess-job-health/.")
    parser.add_argument("--output-dir", help="Write snapshots here instead of the project workspace.")
    parser.add_argument("--demo", action="store_true", help="Generate sample data instead of calling Fusion.")
    parser.add_argument("--seed", type=int, default=26, help="Random seed for --demo.")
    parser.add_argument("--properties", default=str(DEFAULT_PROPERTIES))
    parser.add_argument("--timeout", type=int, default=60, help="HTTP timeout in seconds.")
    # Passed through to FSCR's shared OAuth flow.
    parser.add_argument("--auth-code")
    parser.add_argument("--redirect-url")
    parser.add_argument("--callback-timeout", type=int, default=300)
    parser.add_argument("--token-cache", default="auto")
    parser.add_argument("--force-login", action="store_true")
    parser.add_argument("--access-token", help=argparse.SUPPRESS)
    parser.add_argument("--open-browser", action="store_true", default=True)
    parser.add_argument("--no-open-browser", action="store_false", dest="open_browser")
    args = parser.parse_args()
    if args.hours <= 0 or args.page_size <= 0 or args.max_requests <= 0:
        parser.error("--hours, --page-size and --max-requests must be positive")
    if not args.output_dir:
        if not args.project_id:
            parser.error("give --project-id (or set FSCR_PROJECT_ID) or --output-dir")
        if not all(ch.isalnum() or ch in "-_" for ch in args.project_id):
            parser.error("--project-id may contain only letters, digits, '-' and '_'")
        args.output_dir = str(REPO_ROOT / "project" / args.project_id / "exports" / "ess-job-health")
    return args


def main() -> int:
    args = parse_args()
    now = dt.datetime.now(dt.timezone.utc)
    if args.demo:
        items = demo_items(now, args.hours, args.seed)
        context = {"source": "SAMPLE DATA generated by ess_job_health.py --demo (not from Fusion)",
                   "environment": "sample", "truncated": False}
    else:
        items, context = collect_live(args)
    snapshot = build_snapshot(items, context, args, now)
    paths = write_snapshot(snapshot, Path(args.output_dir), args.demo, now)
    print(summarize(snapshot["rows"]))
    for path in paths:
        print(f"Wrote {path}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
    except Exception as exc:  # keep tokens and payloads out of the message
        print(f"Error ({type(exc).__name__}): {exc}", file=sys.stderr)
        raise SystemExit(1)
