# Recurring Scheduler - Posit Connect Deployment Guide

## Prerequisites

- Python 3.11+
- Posit Connect server with Streamlit support
- `rsconnect-python` CLI tool

## Security Model

**Credentials are NEVER stored on disk or in the database.**

When a user logs in, the app authenticates with CLUWE using HTTP Basic Auth and
receives session cookies (`JSESSIONID` + `XSRF-TOKEN`). Only these opaque session
cookies are held in server memory for background scheduling. A keepalive thread
pings CLUWE every 10 minutes to prevent session timeout.

**Trade-off**: If the Posit Connect process restarts (redeploy, crash, server
reboot), all in-memory sessions are lost. Users must log in again for their
recurring schedules to resume.

## Environment Variables (set in Posit Connect Admin Panel)

| Variable | Required | Description |
|----------|----------|-------------|
| `SCHEDULER_DATA_DIR` | Optional | Directory for SQLite database. Default: `./data/`. Must be writable and persistent across deploys. `~` means the home of the account the app runs as (e.g. `~/.scheduler_data_test` for a test copy); your own `/home/<id>` is usually not writable by Connect. |
| `SCHEDULER_BACKUP_API_KEY` | Recommended | Posit Connect API key. Every schedule change is backed up (keyed by Lilly ID) to a private Connect content item "recurring-scheduler-backup"; if the app starts with an empty database it restores automatically. |
| `SCHEDULER_ADMINS` | Optional | Comma-separated Lilly IDs that see the Admin tab. Default: `L041175`. |
| `SCHEDULER_CLUWE_BASE` | Optional | Override CLUWE base URL. Default: `https://cluwe.am.lilly.com` |
| `SCHEDULER_BRAINIAC_USERS` | Optional | Lilly IDs who may switch their schedules to Brainiac cron (comma-separated, or `*` for everyone). Default: admins only. |
| `SCHEDULER_BRAINIAC_HOST` | Optional | Brainiac cron host. Default: `brainiac-cron-03` |
| `SCHEDULER_BRAINIAC_APPSERVER` | Optional | `--appServer` passed to the SAS launcher. Default: `SASApp94L` (same as CLUWE's cron entries) |
| `SCHEDULER_BRAINIAC_SAS_OPTIONS` | Optional | Extra SAS options added after the program on Brainiac runs. Default: `-log /dev/null` (no default SAS log; PROC PRINTTO logs are unaffected). Set to empty to restore the default log |
| `SCHEDULER_EXECUTION` | Optional | `brainiac` (default): log in with Brainiac SSH and run every user's schedules from their own crontab on Brainiac. `cluwe`: original behaviour (app submits to CLUWE) |
| `SCHEDULER_CRON_BLOCK` | **Required for a second copy** | Name of the app's block in users' crontabs and of its folder on Brainiac. Default `RecurringScheduler`. A test copy MUST use another name (e.g. `RecurringSchedulerTest`) so it never overwrites the live app's entries |

## Time zones

A time zone picker sits at the top of the app (IST, US Eastern -
Indianapolis, UTC). It is saved per Lilly ID (and in the backup), so it stays
the same across logins. Every schedule stores the zone it was entered in; the
crontab block contains one `CRON_TZ=<zone>` group per zone, so cron applies
the zone, its daylight-saving changes and the days of the week itself.
Schedules saved before this existed are treated as IST.

## Frequencies (Brainiac execution)

| Frequency | Extra fields | Crontab |
|---|---|---|
| Daily | -- | `M H * * 1-5` |
| Weekly | Days_of_Week | `M H * * <days>` |
| Biweekly (every other week) | First_Run_Date | `M H * * <weekday of that date>`; run_job.sh runs only when today is a multiple of 14 days after First_Run_Date (25-Dec, 08-Jan, 22-Jan ...) |
| Monthly | Day_of_Month (e.g. `5` or `1,15`) | `M H <day> * *` (day-of-week left `*`, since cron ORs the two fields) |

Any schedule can name a **second program** (Add Task: "Run a second program
after this one succeeds"; Excel: File_Path_2 / File_Name_2). It is joined to
the same crontab line with `&&`. run_job.sh exits 0 on success/warnings, 1 on
failure and 3 when it skipped (end date passed, off-week), so the second
program never runs after a failed or skipped first one. Old "Sequence"
schedules are converted to Weekly (if they had days) or Daily on start-up.

## Brainiac Cron (optional, per user)

By default the app submits recurring jobs through CLUWE. Users allowed by
`SCHEDULER_BRAINIAC_USERS` can instead **switch to Brainiac cron** in the panel
above the tabs. The app then SSHes to Brainiac as that user and writes a
`# BEGIN RecurringScheduler` ... `# END RecurringScheduler` block at the end of
their crontab (times in IST via `CRON_TZ`). Nothing outside that block —
including CLUWE's own `CLUWE_JOB_SCHEDULER` block — is changed; the crontab is
backed up to `~/.recurring_scheduler/backups` before every write and verified
after. Each run goes through `~/.recurring_scheduler/run_job.sh`, which calls
`/lrlhps/apps/sas/sas --appServer SASApp94L <file>`, checks the SAS log, emails
the user and records the result for the app's history.

The crontab syncs when the user logs in, or when they click *Update Brainiac
crontab* after changing schedules. For Brainiac (SSH) actions the login
password is kept **in server memory only** (encrypted with a per-process key,
never on disk, database or backup) so users are not asked again; it is cleared
at logout, after 24 hours idle, on an app restart, or if Brainiac rejects it. While a user is
on Brainiac, the app's CLUWE scheduler skips their schedules so nothing runs
twice; *Switch back to CLUWE* removes the block and resumes CLUWE submission.

## Deployment Steps

### 1. Install rsconnect-python

```bash
pip install rsconnect-python
```

### 2. Configure Posit Connect server

```bash
rsconnect add --name myserver --server https://your-posit-server.com --api-key YOUR_API_KEY
```

### 3. Deploy

```bash
cd sas_scheduler_streamlit/
rsconnect deploy streamlit --name myserver --title "Recurring Scheduler" .
```

### 4. Post-deploy Configuration

1. Go to Posit Connect Admin → Content → Recurring Scheduler → Settings
2. Set environment variables (if any overrides needed)
3. Under "Runtime": set min processes = 1 (keeps scheduler alive)
4. Under "Access": configure user access permissions

## Important Notes

- **No Credential Storage**: Passwords are never stored. The app holds only CLUWE session cookies in server memory.
- **Data Directory**: Ensure `SCHEDULER_DATA_DIR` points to persistent storage that survives redeployments
- **Min Processes = 1**: This keeps the background scheduler thread and session pool alive even when no users are actively using the app
- **Server Restart**: After a restart, all sessions are lost. Users must log in again for recurring schedules to resume.
- **First Run**: On first deployment, the app auto-creates the SQLite database and migrates any existing `schedules.json`

## Local Development

```bash
pip install -r requirements.txt
streamlit run app.py
```

The app auto-generates a local encryption key at `data/.encryption_key` for development.
