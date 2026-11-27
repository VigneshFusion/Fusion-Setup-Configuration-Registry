# ESS Job Health

Tools for a health dashboard of Oracle Fusion scheduled processes (ESS jobs):
success and error rates, hourly volume in Central Time and India Standard
Time, the jobs with the most errors, the slowest jobs, and requests to review.

This folder is an extension to FSCR. It is not part of Oracle's canonical
`router`, `core`, `shared` or `pillars` layers, and it changes none of them.

| File | What it does |
| --- | --- |
| `ess_export_to_dashboard.py` | Turns a CSV export of ESS job history (OTBI or BI Publisher) into the dashboard's data files. No Fusion connection needed. |
| `ess_job_health.py` | Reads ESS requests live from Fusion, read-only, using FSCR's OAuth login and ESS helpers. |
| `dashboard/index.html` | The dashboard page. It runs inside a Claude dashboard artifact and reads the data files as datasets. |

## Data handling

- Everything both scripts write goes to `project/<project_id>/exports/`, as
  FSCR's `AGENTS.md` requires. Keep those files out of version control: they
  hold your instance's job data.
- `ess_export_to_dashboard.py` never writes the `SUBMITTED_BY` column, which
  holds people's names and email addresses.
- No credentials are stored here. The live collector uses FSCR's sign-in and
  `core/auth/fusionEnv.properties`.

## From a CSV export

The export needs these columns:

```text
REQUESTID, PROCESS_START_DATE, SUBMITTED_BY, REQUEST_STATE, JOBNAME, SCHEDULE_WAIT_TIME,
SUBMISSION_DATE, REQUESTED_START_DATE, DAYS, PARENT_REQUESTID, PRODUCT2, JOB_NAME2,
PROCESS_END_DATE, EXECUTION_TIME
```

Run from the repository root:

```bash
python3 -I extensions/ess-job-health/ess_export_to_dashboard.py "ESS Job Report.csv" project/<project_id>/exports/ess-job-health/export-<date>
```

It writes `summary.json`, `hourly.json`, `products.json`, `jobs.json` and
`issues.json`. Each one is `{"rows": [...], "meta": [...]}`, and `meta` includes
the script's own code so the dashboard's Sources panel can show how the figures
were made. Upload them to the dashboard's datasets of the same names.

Notes on the export:

- Timestamps are read with their own offset. The sample export used `+00:00`
  (UTC). Job names that state a time, such as "6 p.m. CST", confirmed this.
- The literal text `NA` counts as empty. Rows with no job name are grouped as
  "Unnamed job (product)".
- Windows are anchored at the latest time in the file: the last 24 hours, and
  the whole file. The 24-hour view compares its error rate with the hours
  before it.

## Live from Fusion

1. Complete FSCR onboarding and OAuth setup (`core/getting-started/onboarding/SKILL.md`).
2. Sign in as a user who can view all scheduled processes.
3. Run:

```bash
python3 extensions/ess-job-health/ess_job_health.py --project-id <project_id>
```

The first run opens a browser for Fusion sign-in. It only calls
`GET /ess/rest/scheduler/v1/requests`; it never submits, cancels or changes a
job. Add `--demo` for sample data with no network calls.

Options: `--hours` (default 24), `--long-running-minutes` (60),
`--stuck-minutes` (30), `--page-size` (200), `--max-requests` (10000), and
`--output-dir` to write somewhere other than the project workspace.

Paging assumes `limit`, `offset` and `hasMore`. On the first run, compare the
request count with the Scheduled Processes page.

FSCR's login is interactive and its token lasts about an hour, so it cannot run
unattended on a schedule as it stands. Daily automation needs a
non-interactive sign-in, such as a JWT assertion for an integration user.

## Health rules

These are this extension's choices, not Oracle guidance:

- **Critical:** error rate of 10% or more.
- **Needs attention:** error rate of 2% or more, or any request running or
  paused for 60 minutes or more.
- **Healthy:** otherwise.

Success rate is Succeeded plus Warning over finished requests (Succeeded,
Warning, Error, Cancelled).
