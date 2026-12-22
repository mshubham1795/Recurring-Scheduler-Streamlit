"""
Run recurring schedules from the user's own crontab on Brainiac instead of
submitting them through CLUWE from this app.

How it works
  * Each user chooses how their schedules run: "cluwe" (default, unchanged)
    or "brainiac". The choice lives in user_settings.run_via.
  * For "brainiac" users, the app writes ONE managed block at the end of the
    user's crontab, rebuilt from the database on every sync:

        # BEGIN RecurringScheduler -- managed by the Recurring Scheduler app ...
        CRON_TZ=Asia/Kolkata
        30 9 * * 1-5 /bin/bash -l "$HOME/.recurring_scheduler/run_job.sh" 12 '/lillyce/.../x.sas' -
        CRON_TZ=<zone in effect before the block>
        # END RecurringScheduler

    Everything outside the block (e.g. CLUWE's own CLUWE_JOB_SCHEDULER block)
    is never modified; the crontab is backed up before every change and the
    result is read back and verified.
  * run_job.sh (installed in ~/.recurring_scheduler) launches SAS exactly like
    CLUWE's cron entries do, checks the SAS log, emails the result with mailx
    and appends a line to history.log, which the app imports on each sync.
  * Syncing needs an SSH login, so it happens when the user logs in to the
    app (password already in hand) or when they confirm with their password
    after changing schedules. Passwords are never stored.
"""
import re
import json
import shlex
import hashlib
import logging
import threading
from datetime import datetime, timedelta, timezone

from config.constants import (BRAINIAC_SAS_LAUNCHER, BRAINIAC_APP_SERVER, CRON_TZ, BRAINIAC_SAS_OPTIONS,
                              TZ_OFFSET_HOURS, BRAINIAC_USERS, BRAINIAC_ALL_USERS,
                              EXECUTION_MODE, CRON_BLOCK_TAG)
from core.database import get_connection
from core.paths import to_linux
from core.brainiac import BrainiacSSH, BrainiacError, describe_error

log = logging.getLogger("SASBackend")

if not re.fullmatch(r"[A-Za-z0-9_]+", CRON_BLOCK_TAG):
    raise ValueError("SCHEDULER_CRON_BLOCK may only contain letters, digits and _")
BLOCK_TAG = CRON_BLOCK_TAG                    # "RecurringScheduler" unless overridden
TEST_TAG = f"{BLOCK_TAG}-TEST"
CUSTOM_TAG = f"{BLOCK_TAG}-CUSTOM"            # hand-added jobs (Admin tab)
# Each app copy (block name) gets its own folder: helper, history, run output
APP_DIR = ("$HOME/.recurring_scheduler" if BLOCK_TAG == "RecurringScheduler"
           else f"$HOME/.recurring_scheduler_{BLOCK_TAG}")   # expanded by the remote shell
HELPER = f"{APP_DIR}/run_job.sh"
_USER_TZ = timezone(timedelta(hours=TZ_OFFSET_HOURS))

_DAY_NUM = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}

_user_locks = {}
_locks_guard = threading.Lock()
_syncing = set()          # user_ids with a sync in progress (for the UI)


def _now_ist():
    return datetime.now(_USER_TZ)


def brainiac_only() -> bool:
    """True when every user's jobs run on Brainiac (SCHEDULER_EXECUTION=brainiac)."""
    return EXECUTION_MODE == "brainiac"


def can_use_brainiac(username: str) -> bool:
    """Everyone in Brainiac mode; otherwise the pilot gate (admins by default,
    SCHEDULER_BRAINIAC_USERS to widen)."""
    return (brainiac_only() or BRAINIAC_ALL_USERS
            or (username or "").strip().lower() in BRAINIAC_USERS)


def _lock_for(user_id):
    with _locks_guard:
        return _user_locks.setdefault(user_id, threading.Lock())


def is_syncing(user_id) -> bool:
    return user_id in _syncing


# ============================================================================
# SETTINGS
# ============================================================================

_DEFAULTS = {"run_via": "cluwe", "synced_entries": "[]", "last_sync_at": "",
             "last_sync_ok": 0, "last_sync_msg": "", "history_until": "", "time_zone": ""}


def get_settings(user_id) -> dict:
    if not user_id:
        st = dict(_DEFAULTS)
    else:
        row = get_connection().execute(
            "SELECT * FROM user_settings WHERE user_id = ?", (user_id,)).fetchone()
        st = {**_DEFAULTS, **(dict(row) if row else {})}
    if brainiac_only():
        st["run_via"] = "brainiac"
    st["time_zone"] = st.get("time_zone") or CRON_TZ
    return st


# ---- time zone chosen at the top of the app (kept per user) ----------------

def get_user_tz(user_id) -> str:
    return get_settings(user_id)["time_zone"]


def set_user_tz(user_id, tz: str):
    if tz not in TIME_ZONES.values():
        raise ValueError(f"unsupported time zone {tz}")
    _save_settings(user_id, time_zone=tz)
    from core.backup import request_backup
    request_backup()


def user_time_zones() -> dict:
    """{Lilly ID: zone} for the backup."""
    rows = get_connection().execute("""
        SELECT u.username, us.time_zone FROM user_settings us JOIN users u ON u.id = us.user_id
        WHERE COALESCE(us.time_zone, '') != ''""").fetchall()
    return {r[0]: r[1] for r in rows}


def restore_user_time_zones(zones: dict):
    conn = get_connection()
    for name, tz in (zones or {}).items():
        if tz not in TIME_ZONES.values():
            continue
        conn.execute("INSERT OR IGNORE INTO users (username, created_at) VALUES (?, ?)",
                     (name, datetime.now().isoformat()))
        uid = conn.execute("SELECT id FROM users WHERE username = ?", (name,)).fetchone()[0]
        conn.execute("INSERT OR IGNORE INTO user_settings (user_id) VALUES (?)", (uid,))
        conn.execute("UPDATE user_settings SET time_zone = ? WHERE user_id = ?", (tz, uid))
    conn.commit()


def _save_settings(user_id, **fields):
    conn = get_connection()
    conn.execute("INSERT OR IGNORE INTO user_settings (user_id) VALUES (?)", (user_id,))
    cols = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE user_settings SET {cols} WHERE user_id = ?",
                 (*fields.values(), user_id))
    conn.commit()


def brainiac_usernames() -> list:
    """Lilly IDs whose schedules run via Brainiac (included in the backup)."""
    rows = get_connection().execute("""
        SELECT u.username FROM user_settings us JOIN users u ON u.id = us.user_id
        WHERE us.run_via = 'brainiac'""").fetchall()
    return [r[0] for r in rows]


def restore_brainiac_users(usernames):
    """After a database wipe: re-mark users as Brainiac so CLUWE does not
    double-submit jobs their crontab still runs."""
    conn = get_connection()
    for name in usernames or []:
        conn.execute("INSERT OR IGNORE INTO users (username, created_at) VALUES (?, ?)",
                     (name, datetime.now().isoformat()))
        uid = conn.execute("SELECT id FROM users WHERE username = ?", (name,)).fetchone()[0]
        conn.execute("INSERT OR IGNORE INTO user_settings (user_id) VALUES (?)", (uid,))
        conn.execute("UPDATE user_settings SET run_via = 'brainiac' WHERE user_id = ?", (uid,))
    conn.commit()
    if usernames:
        log.info(f"[BRAINIAC] Restored run-via-Brainiac for {len(usernames)} user(s)")


# ============================================================================
# CRON ENTRIES (pure functions -- no SSH)
# ============================================================================

FREQUENCIES = ("Daily", "Weekly", "Biweekly", "Monthly", "After")


def _day_nums(days: str) -> str:
    nums = set()
    for d in (days or "").split(","):
        if not d.strip():
            continue
        key = d.strip().lower()[:3]
        if key not in _DAY_NUM:
            raise ValueError(f"unknown day '{d.strip()}'")
        nums.add(_DAY_NUM[key])
    return ",".join(str(n) for n in sorted(nums))


def _cron_days(sched) -> str:
    """Mirror scheduler.should_run_today: Daily = Mon-Fri; Weekly = listed days."""
    freq = (sched.get("freq") or "Daily").lower()
    days = (sched.get("days") or "").strip()
    if freq in ("weekly", "custom", "biweekly") and days:
        return _day_nums(days)
    return "1-5"


def parse_month_days(value) -> str:
    """'5' / '1, 15' / '31' -> '5' / '1,15' / '31'. Raises ValueError."""
    nums = []
    for part in str(value or "").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if part.endswith(".0"):
            part = part[:-2]
        if not part.isdigit() or not 1 <= int(part) <= 31:
            raise ValueError(f"day of month must be 1-31 (got '{part}')")
        nums.append(int(part))
    if not nums:
        raise ValueError("Monthly needs a day of month (1-31)")
    return ",".join(str(n) for n in sorted(set(nums)))


def cron_fields(sched) -> tuple:
    """(day_of_month, day_of_week, week_parity) for a schedule.
    Monthly leaves day-of-week as * -- cron would otherwise run when EITHER
    field matches. Biweekly runs on the listed days in alternate ISO weeks."""
    freq = (sched.get("freq") or "Daily").lower()
    if freq == "monthly":
        return parse_month_days(sched.get("month_day")), "*", ""
    if freq == "biweekly":
        parity = str(sched.get("week_parity") or "").strip()
        if parity not in ("0", "1"):
            raise ValueError("Every-other-week needs a starting week")
        return "*", _cron_days(sched), parity
    return "*", _cron_days(sched), ""


def week_parity_for(start_date) -> str:
    """Parity of the ISO week containing start_date ('0' even, '1' odd),
    the same number cron's  date +%V  gives on Brainiac."""
    from datetime import date as _date
    if isinstance(start_date, str):
        start_date = datetime.strptime(start_date[:10], "%Y-%m-%d").date()
    if not isinstance(start_date, _date):
        raise ValueError("start week must be a date")
    return str(start_date.isocalendar()[1] % 2)


def program_key(sched) -> str:
    """Full Linux path of a schedule's program (used to link 'After' jobs)."""
    return sas_path(sched)


def describe_when(sched) -> str:
    """Human description of when a schedule runs, for the UI."""
    freq = sched.get("freq") or "Daily"
    days = (sched.get("days") or "").strip()
    if freq == "Monthly":
        md = sched.get("month_day") or "?"
        return f"Monthly on day {md}"
    if freq == "Biweekly":
        wk = "even" if str(sched.get("week_parity")) == "0" else "odd"
        return f"Every other week ({days or 'Mon-Fri'}; {wk} weeks)"
    if freq == "After":
        return f"After {(sched.get('run_after') or '?').rsplit('/', 1)[-1]} succeeds"
    if freq == "Weekly":
        return f"Weekly ({days})" if days else "Weekly (Mon-Fri)"
    return "Daily (Mon-Fri)"


def _cron_time(t: str):
    parts = (t or "").strip().split(":")
    hour, minute = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"invalid time '{t}'")
    return hour, minute


def sas_path(sched) -> str:
    name = sched.get("file") or ""
    if name and not name.lower().endswith(".sas"):
        name += ".sas"
    return to_linux(sched.get("path") or "").rstrip("/") + "/" + name


def _helper_call(sched_id, path, end_date, tz, parity="") -> str:
    if "\n" in path or "\r" in path:
        raise ValueError("path contains a line break")
    return (f'/bin/bash -l "{HELPER}" {sched_id} {shlex.quote(path)} '
            f'{shlex.quote(end_date or "-")} {shlex.quote(tz)}'
            + (f" {parity}" if parity else ""))


def _command(sched_id, path, end_date, tz=CRON_TZ, parity="", chain=()) -> str:
    """One crontab command. chain = [(id, path, end_date)] run in order after
    this one, each only if the previous succeeded (&&). A program that is
    skipped (past its end date, off-week) exits 3, which also stops the chain."""
    calls = [_helper_call(sched_id, path, end_date, tz, parity)]
    calls += [_helper_call(cid, cpath, cend, tz) for cid, cpath, cend in chain]
    ids = ",".join([str(sched_id)] + [str(c[0]) for c in chain])
    cmd = " && ".join(calls) + f" # {BLOCK_TAG} id={ids} tz={tz}"
    return cmd.replace("%", r"\%")          # '%' means newline to cron


def schedule_tz(sched) -> str:
    """Zone a schedule's time is in ('' in old rows = CRON_TZ, i.e. IST)."""
    return (sched.get("tz") or "").strip() or CRON_TZ


def desired_entries(user_id):
    """Cron lines for the user's active, not-yet-ended schedules, grouped by
    time zone: each group starts with CRON_TZ=<zone>, so cron itself applies
    the zone (including daylight-saving changes) and the days of the week.
    Returns (entries, problems): entries = [(line, end_date)], problems = [text]."""
    rows = get_connection().execute(
        "SELECT * FROM schedules WHERE owner_id = ? AND active = 1 ORDER BY time, id",
        (user_id,)).fetchall()
    groups, problems = {}, []
    scheds = [dict(r) for r in rows]
    chains, problems = _build_chains(scheds)
    for root_id, items in chains.items():
        root = next((x for x in scheds if x["id"] == root_id), None)
        if root and (root.get("freq") or "") == "After":
            problems += [f"{c.get('file', '?')}: not scheduled because "
                         f"{root.get('file', '?')} is not scheduled" for c in items]
    for s in scheds:
        if (s.get("freq") or "") == "After":
            continue
        tz = schedule_tz(s)
        end = (s.get("end_date") or "").strip()
        try:
            zone = _zone(tz)
            if end and end < datetime.now(zone).strftime("%Y-%m-%d"):
                continue
            hour, minute = _cron_time(s.get("time"))
            dom, dow, parity = cron_fields(s)
            chain = [(c["id"], sas_path(c), (c.get("end_date") or "").strip())
                     for c in chains.get(s["id"], [])]
            line = (f"{minute} {hour} {dom} * {dow} "
                    f"{_command(s['id'], sas_path(s), end, tz, parity, chain)}")
            groups.setdefault(tz, []).append((line, end))
        except Exception as e:
            problems.append(f"{s.get('file', '?')} at {s.get('time', '?')}: {e}")
    entries = []
    for tz in sorted(groups):
        entries.append((f"CRON_TZ={tz}", ""))
        entries += groups[tz]
    return entries, problems


def _build_chains(scheds):
    """For each timed schedule id: the 'After' schedules that follow it, in
    order (A -> B -> C). Returns ({root_id: [sched, ...]}, problems)."""
    by_prog = {}
    for s in scheds:
        by_prog.setdefault(program_key(s), s)
    problems, parent = [], {}
    for s in scheds:
        if (s.get("freq") or "") != "After":
            continue
        target = to_linux((s.get("run_after") or "").strip())
        if target and not target.lower().endswith(".sas"):
            target += ".sas"
        p = by_prog.get(target)
        if not p or p["id"] == s["id"]:
            problems.append(f"{s.get('file', '?')}: runs after '{target or '?'}', which is not "
                            f"an active schedule of yours -- not scheduled")
            continue
        parent[s["id"]] = p
    chains = {}
    for s in scheds:
        if s["id"] not in parent:
            continue
        seen, node = {s["id"]}, parent[s["id"]]
        path = [s]
        while node["id"] in parent:                 # walk up to the timed root
            if node["id"] in seen:
                problems.append(f"{s.get('file', '?')}: 'runs after' links form a loop -- not scheduled")
                path = None
                break
            seen.add(node["id"])
            path.insert(0, node)
            node = parent[node["id"]]
        if path is None:
            continue
        chains.setdefault(node["id"], [])
        for item in path:
            if item not in chains[node["id"]]:
                chains[node["id"]].append(item)
    # order each chain by dependency (parents before children)
    for root, items in chains.items():
        ordered, done = [], {root}
        while items:
            nxt = [i for i in items if parent[i["id"]]["id"] in done]
            if not nxt:
                break
            for i in nxt:
                ordered.append(i)
                done.add(i["id"])
                items.remove(i)
        chains[root] = ordered
    return chains, problems


def job_count(entries) -> int:
    return sum(1 for line, _ in entries if not line.startswith("CRON_TZ="))


def needs_sync(user_id) -> bool:
    """True if a Brainiac user's crontab no longer matches their schedules.
    Entries that are still on Brainiac but have passed their end date are
    harmless (run_job.sh skips them), so they alone do not require a sync."""
    st = get_settings(user_id)
    if st["run_via"] != "brainiac":
        return False
    want = {line for line, _ in desired_entries(user_id)[0] if not line.startswith("CRON_TZ=")}
    have = {line: end for line, end in json.loads(st["synced_entries"] or "[]")
            if not line.startswith("CRON_TZ=")}
    if not st["last_sync_ok"]:
        return bool(want or have)
    if want - set(have):
        return True
    today = _now_ist().strftime("%Y-%m-%d")
    return any(not (end and end < today) for line, end in have.items() if line not in want)


# ============================================================================
# CRONTAB TEXT
# ============================================================================

def _begin(tag):
    return f"# BEGIN {tag} --"


def _end(tag):
    return f"# END {tag}"


def _split_block(text, tag):
    """Return (outside_lines, had_block). Refuses damaged/unbalanced markers."""
    lines = text.splitlines()
    out, inside, had = [], False, False
    for line in lines:
        s = line.strip()
        if s.startswith(_begin(tag)):
            if inside:
                raise BrainiacError(f"Crontab has a damaged {tag} block (BEGIN twice). "
                                    f"Fix it with 'crontab -e' on Brainiac.")
            inside, had = True, True
            continue
        if s == _end(tag):
            if not inside:
                raise BrainiacError(f"Crontab has a damaged {tag} block (END without BEGIN).")
            inside = False
            continue
        if not inside:
            out.append(line)
    if inside:
        raise BrainiacError(f"Crontab has a damaged {tag} block (BEGIN without END).")
    while out and not out[-1].strip():
        out.pop()
    return out, had


def _tz_before(lines, system_tz):
    """CRON_TZ in effect at the end of the given lines (what to reset to)."""
    tz = system_tz
    for line in lines:
        m = re.match(r"\s*CRON_TZ\s*=\s*(\S+)", line)
        if m:
            tz = m.group(1).strip("'\"")
    return tz


def build_crontab(current: str, tag: str, entries: list, system_tz: str, title: str,
                  block_tz: str = CRON_TZ) -> str:
    """Replace (or remove, if no entries) the managed block; keep all else.
    block_tz=None: the entries carry their own CRON_TZ lines."""
    outside, _ = _split_block(current, tag)
    new = list(outside)
    if entries:
        reset_tz = _tz_before(outside, system_tz)
        if new:
            new.append("")
        new += [f"{_begin(tag)} {title}", *([f"CRON_TZ={block_tz}"] if block_tz else []),
                *entries, f"CRON_TZ={reset_tz}", _end(tag)]
    return ("\n".join(new) + "\n") if new else ""


def _outside_all(text):
    """Lines outside every app-managed block -- must never change."""
    lines = text.splitlines()
    for tag in (BLOCK_TAG, TEST_TAG, CUSTOM_TAG):
        lines, _ = _split_block("\n".join(lines), tag)
    return lines


def _fingerprint(text) -> str:
    return hashlib.sha256("\n".join(_outside_all(text)).encode()).hexdigest()[:12]


# ============================================================================
# REMOTE HELPER SCRIPT
# ============================================================================

_HELPER_TEMPLATE = r"""#!/bin/bash
# Installed by the Recurring Scheduler app (overwritten on every sync -- do not edit).
# Runs one scheduled SAS program the same way CLUWE's cron entries do, checks the
# SAS log, emails the result and appends a line to history.log.
# Usage: run_job.sh <schedule_id> <sas_file> <end_date YYYY-MM-DD | -> [time zone] [week parity 0|1]
# Exit codes: 0 = ran and succeeded (SUCCESS/WARNING), 1 = failed, 3 = skipped
# (past end date / off-week / already claimed). Programs chained with && after
# this one therefore only run when it really ran and did not fail.
SCHED_ID="$1"; SAS_FILE="$2"; END_DATE="${3:--}"; JOB_TZ="${4:-__TZ__}"; PARITY="${5:-}"
BASE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"; HIST="$BASE/history.log"; RUNS="$BASE/runs"
mkdir -p "$RUNS"
ist() { TZ=__TZ__ date "$@"; }

# Past its end date (in the schedule's own zone): do nothing; the app
# removes the entry at the next sync
if [ "$END_DATE" != "-" ] && [[ "$(TZ="$JOB_TZ" date +%F)" > "$END_DATE" ]]; then exit 3; fi

# Every other week: run only in ISO weeks with the chosen parity (10# = no octal)
if [ -n "$PARITY" ] && [ $(( 10#$(TZ="$JOB_TZ" date +%V) % 2 )) -ne "$PARITY" ]; then exit 3; fi

# One-time jobs (ids C...) may be started by cron AND by the app (when the entry
# was written too close to its minute); mkdir is atomic, so only one run goes ahead.
case "$SCHED_ID" in C*)
    mkdir -p "$BASE/claims"; mkdir "$BASE/claims/$SCHED_ID" 2>/dev/null || exit 3 ;;
esac

STAMP=$(ist +%Y-%m-%dT%H:%M:%S); START=$(date +%s)
NAME=$(basename "$SAS_FILE" .sas); DIR=$(dirname "$SAS_FILE")
OUT="$RUNS/${SCHED_ID}_$(ist +%Y%m%d_%H%M%S).out"; MARK="$OUT.start"
ME=$(id -un)

record() {   # status exit_code detail
    local dur detail
    dur=$(( $(date +%s) - START ))
    detail=$(printf '%s' "$3" | tr '\t\r\n' '   ' | cut -c1-400)
    printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$STAMP" "$SCHED_ID" "$1" "$2" "$dur" "$SAS_FILE" "$detail" >> "$HIST"
}

notify() {   # subject body
    command -v mailx >/dev/null 2>&1 || return 0
    printf '%s\n' "$2" | mailx -s "[Recurring Scheduler] $NAME.sas - $1" "$ME@lilly.com" >/dev/null 2>&1
}

if [ ! -r "$SAS_FILE" ]; then
    record FAILED 127 "Program not found or not readable"
    notify "Execution Failed" "$SAS_FILE was not run: the file is missing or not readable on $(hostname -s)."
    exit 1
fi

touch "$MARK"
# sas.pl waits for the Grid job to finish (its default). Start in the program's
# folder so relative paths in the code resolve as usual; fall back to $HOME.
if [ -w "$DIR" ]; then RUNDIR="$DIR"; else RUNDIR="$HOME"; fi
cd "$RUNDIR" || cd "$HOME"
# Extra SAS options. Default "-log /dev/null": SAS writes no default log, so
# programs that use PROC PRINTTO keep only their own log at their own path.
SAS_OPTS=(__SASOPTS__)
NOLOG=0; [[ " ${SAS_OPTS[*]} " == *" /dev/null "* ]] && NOLOG=1
echo "# run_job.sh: cwd=$(pwd) started=$STAMP sas_opts=${SAS_OPTS[*]:-none}" > "$OUT"
__LAUNCHER__ ${RS_VERBOSE:+--verbose} --appServer __APPSERVER__ "$SAS_FILE" "${SAS_OPTS[@]}" >> "$OUT" 2>&1
RC=$?

# Find the SAS log written by this run. Files on different NFS servers can
# have skewed clocks, so accept anything modified since 2 minutes before start.
LOG=""
for cand in "$RUNDIR/$NAME.log" "$DIR/$NAME.log" "$HOME/$NAME.log" \
            $(grep -oE '/[^ "'"'"']+\.log' "$OUT" 2>/dev/null | sort -u); do
    if [ -f "$cand" ] && [ "$(stat -c %Y "$cand" 2>/dev/null || echo 0)" -ge $(( START - 120 )) ]; then
        LOG="$cand"; break
    fi
done
rm -f "$MARK"
LOGNOTE=""
if [ "$NOLOG" = 1 ]; then
    # The default log is meant to be off; if one appeared anyway, the launcher
    # ignored the option. Report it (never delete: it may be the program's own).
    if [ -n "$LOG" ]; then LOGNOTE="default log still written ($LOG): launcher ignored ${SAS_OPTS[*]}"
    else LOGNOTE="default SAS log off"; fi
fi

ERRS=""; NWARN=0
if [ -n "$LOG" ]; then
    ERRS=$(grep -m 20 -E '^ERROR' "$LOG")
    NWARN=$(grep -c -E '^WARNING' "$LOG")
fi

if [ "$RC" -ge 2 ] || [ -n "$ERRS" ]; then
    STATUS=FAILED; SUBJ="Execution Failed"
    DETAIL="exit $RC; $(printf '%s' "${ERRS:-see run output}" | head -3)"
elif [ "$RC" -eq 1 ] || [ "${NWARN:-0}" -gt 0 ]; then
    STATUS=WARNING; SUBJ="Completed with Warnings"; DETAIL="exit $RC; $NWARN WARNING line(s)"
elif [ -z "$LOG" ] && [ "$NOLOG" = 1 ]; then
    STATUS=SUCCESS; SUBJ="Execution Completed Successfully"; DETAIL="exit 0"
elif [ -z "$LOG" ]; then
    STATUS=SUBMITTED; SUBJ="Finished (SAS log not found)"; DETAIL="exit 0; SAS log not found"
else
    STATUS=SUCCESS; SUBJ="Execution Completed Successfully"; DETAIL="exit 0"
fi
record "$STATUS" "$RC" "$DETAIL${LOG:+; log $LOG}${LOGNOTE:+; $LOGNOTE}; ran in $RUNDIR"

BODY="Program:  $SAS_FILE
Started:  $STAMP IST on $(hostname -s) (Brainiac cron)
Duration: $(( $(date +%s) - START ))s
Exit:     $RC
Ran in:   $RUNDIR
SAS log:  ${LOGNOTE:-${LOG:-not found}}
Status is from the SAS exit code (0 = OK, 1 = warnings, 2+ = errors)${LOG:+ and the log}."
[ -n "$ERRS" ] && BODY="$BODY

First ERROR lines:
$ERRS"
[ "$STATUS" != SUCCESS ] && BODY="$BODY

Last lines of launcher output ($OUT):
$(tail -n 30 "$OUT")"
notify "$SUBJ" "$BODY"

# Housekeeping
find "$RUNS" -type f -mtime +30 -delete 2>/dev/null
find "$BASE/claims" -mindepth 1 -maxdepth 1 -type d -mtime +30 -exec rmdir {} + 2>/dev/null
if [ "$(wc -l < "$HIST")" -gt 5000 ]; then
    tail -n 2000 "$HIST" > "$HIST.tmp" && mv -f "$HIST.tmp" "$HIST"
fi
[ "$STATUS" = FAILED ] && exit 1
exit 0
"""


def helper_script() -> str:
    return (_HELPER_TEMPLATE
            .replace("__TZ__", shlex.quote(CRON_TZ))
            .replace("__LAUNCHER__", shlex.quote(BRAINIAC_SAS_LAUNCHER))
            .replace("__APPSERVER__", shlex.quote(BRAINIAC_APP_SERVER))
            .replace("__SASOPTS__", " ".join(shlex.quote(w) for w in shlex.split(BRAINIAC_SAS_OPTIONS))))


# ============================================================================
# REMOTE OPERATIONS
# ============================================================================

def _install_helper(ssh):
    ssh.run(f'umask 077; mkdir -p "{APP_DIR}/runs" "{APP_DIR}/backups" && '
            f'cat > "{HELPER}.new" && chmod 700 "{HELPER}.new" && mv -f "{HELPER}.new" "{HELPER}"',
            stdin=helper_script(), check=True)


def _read_crontab(ssh) -> str:
    rc, out = ssh.run("crontab -l")
    if rc != 0:
        if "no crontab" in out.lower():
            return ""
        raise BrainiacError(f"Could not read crontab: {out.strip()[:200]}")
    return out


def _system_tz(ssh) -> str:
    _, out = ssh.run("tz=$(timeout 5 timedatectl show -p Timezone --value 2>/dev/null); "
                     "[ -n \"$tz\" ] || tz=$(readlink -f /etc/localtime | sed 's|^.*/zoneinfo/||'); "
                     "echo \"$tz\"")
    tz = out.strip().splitlines()[-1].strip() if out.strip() else ""
    if not re.fullmatch(r"[A-Za-z0-9_+\-]+(/[A-Za-z0-9_+\-]+)*", tz):
        raise BrainiacError(f"Could not determine Brainiac's time zone (got '{tz}')")
    return tz


def _write_crontab(ssh, current: str, new: str):
    """Back up, install, read back and verify. Restores the backup on mismatch."""
    if _outside_all(current) != _outside_all(new):
        raise BrainiacError("Refusing to write: lines outside the app's block would change")
    stamp = _now_ist().strftime("%Y%m%d_%H%M%S")
    backup = f"{APP_DIR}/backups/crontab_{stamp}.txt"
    ssh.run(f'cat > "{backup}"', stdin=current, check=True)
    ssh.run(f'ls -1t "{APP_DIR}"/backups/crontab_*.txt | tail -n +31 | xargs -r rm -f')

    if new:
        ssh.run("crontab -", stdin=new, check=True)
    else:
        ssh.run("crontab -r", check=False)
    after = _read_crontab(ssh)
    if after.strip() != new.strip():
        ssh.run(f'crontab "{backup}"')
        raise BrainiacError("Crontab did not match after writing; the previous crontab was restored")
    log.info(f"[BRAINIAC] Crontab updated (backup {backup})")


def _read_history(ssh) -> list:
    _, out = ssh.run(f'tail -n 1000 "{APP_DIR}/history.log" 2>/dev/null')
    rows = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 7:
            rows.append({"stamp": parts[0], "sched_id": parts[1], "status": parts[2],
                         "rc": parts[3], "duration": parts[4], "file": parts[5],
                         "detail": parts[6]})
    return rows


def _import_history(user_id, rows) -> int:
    """Copy new run results into execution_log. Returns rows added."""
    st = get_settings(user_id)
    since = st["history_until"] or ""
    conn = get_connection()
    added, newest = 0, since
    for r in rows:
        if not r["sched_id"].isdigit() or r["stamp"] < since:
            continue
        sid = int(r["sched_id"])
        sched = conn.execute("SELECT id, study, file FROM schedules WHERE id = ? AND owner_id = ?",
                             (sid, user_id)).fetchone()
        file_name = sched["file"] if sched else r["file"].rsplit("/", 1)[-1]
        msg = f"Brainiac cron: {r['detail']}"[:500]
        dup = conn.execute("SELECT 1 FROM execution_log WHERE owner_id = ? AND executed_at = ? "
                           "AND file_name = ? AND message LIKE 'Brainiac cron:%'",
                           (user_id, r["stamp"], file_name)).fetchone()
        if not dup:
            try:
                duration = float(r["duration"])
            except ValueError:
                duration = 0
            conn.execute("""INSERT INTO execution_log (schedule_id, owner_id, study, file_name,
                            status, duration_sec, message, executed_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                         (sched["id"] if sched else None, user_id,
                          sched["study"] if sched else "", file_name, r["status"],
                          duration, msg, r["stamp"]))
            added += 1
        newest = max(newest, r["stamp"])
    conn.commit()
    if newest != since:
        _save_settings(user_id, history_until=newest)
    return added


def sync_user(username: str, password: str, user_id: int, mode: str = None) -> dict:
    """Make the user's crontab match their schedules.

    mode: None   -- keep the current mode (no-op for CLUWE users)
          "brainiac" -- switch on: install entries, then stop CLUWE submissions
          "cluwe"    -- switch off: remove entries, then resume CLUWE submissions
    Returns {"ok", "message", "entries", "problems", "imported"}.
    """
    st = get_settings(user_id)
    target = mode or st["run_via"]
    if target not in ("cluwe", "brainiac"):
        raise ValueError(f"unknown mode {target}")
    if target == "cluwe" and st["run_via"] == "cluwe" and mode is None:
        return {"ok": True, "message": "Schedules run via CLUWE; nothing to sync.",
                "entries": 0, "problems": [], "imported": 0}

    entries, problems = desired_entries(user_id) if target == "brainiac" else ([], [])
    now = _now_ist().strftime("%Y-%m-%d %H:%M IST")
    with _lock_for(user_id):
        _syncing.add(user_id)
        try:
            with BrainiacSSH(username, password) as ssh:
                _install_helper(ssh)
                current = _read_crontab(ssh)
                new = build_crontab(current, BLOCK_TAG, [line for line, _ in entries],
                                    _system_tz(ssh),
                                    "managed by the Recurring Scheduler app; edits here are overwritten",
                                    block_tz=None)
                if new != current:
                    _write_crontab(ssh, current, new)
                imported = _import_history(user_id, _read_history(ssh))

            _save_settings(user_id, run_via=target, last_sync_at=now, last_sync_ok=1,
                           synced_entries=json.dumps(entries),
                           last_sync_msg=f"{job_count(entries)} job(s) on Brainiac"
                                         + (f"; {len(problems)} skipped" if problems else ""))
            if mode and mode != st["run_via"]:
                from core.backup import request_backup
                request_backup()      # back up the run-via choice
            msg = (f"{job_count(entries)} job(s) scheduled in your Brainiac crontab." if target == "brainiac"
                   else "Brainiac entries removed; schedules run via CLUWE again.")
            log.info(f"[BRAINIAC] Sync OK for {username}: {msg} ({imported} run(s) imported)")
            return {"ok": True, "message": msg, "entries": job_count(entries),
                    "problems": problems, "imported": imported}
        except Exception as e:
            err = describe_error(e)
            # Mode is left unchanged on failure so jobs never run twice or not at all
            _save_settings(user_id, last_sync_at=now, last_sync_ok=0, last_sync_msg=err[:500])
            log.warning(f"[BRAINIAC] Sync FAILED for {username}: {err}")
            return {"ok": False, "message": err, "entries": 0, "problems": problems, "imported": 0}
        finally:
            _syncing.discard(user_id)


def sync_in_background(username: str, password: str, user_id: int):
    """Used at login: sync without delaying the login page."""
    threading.Thread(target=sync_user, args=(username, password, user_id),
                     daemon=True, name=f"brainiac-sync-{user_id}").start()


# ============================================================================
# ONE-TIME LIVE TEST (admin)
# ============================================================================

def install_test_job(username: str, password: str, path: str, minutes: int = 3) -> dict:
    """Add a single entry that runs `path` once, `minutes` from now (IST), in a
    separate TEST block. Returns details including a fingerprint of every line
    outside the app's blocks, used afterwards to prove nothing else changed.
    Errors name the stage that failed."""
    path = to_linux(path.strip().strip('"'))
    stage = "connecting to Brainiac"
    try:
        with BrainiacSSH(username, password) as ssh:
            stage = "installing the helper script"
            _install_helper(ssh)
            stage = "checking the program file"
            _, readable = ssh.run(f"timeout 5 test -r {shlex.quote(path)} && echo yes || echo no")
            if readable.strip() != "yes":
                raise BrainiacError(f"{path} is missing or not readable on Brainiac")
            stage = "reading the crontab"
            current = _read_crontab(ssh)
            stage = "reading Brainiac's time zone"
            system_tz = _system_tz(ssh)
            # Time is taken after the slow steps so the entry is still in the future
            at = _now_ist() + timedelta(minutes=max(2, minutes))
            cmd = (f'RS_VERBOSE=1 /bin/bash -l "{HELPER}" TEST {shlex.quote(path)} {at:%Y-%m-%d} '
                   f'# {TEST_TAG}').replace("%", r"\%")
            line = f"{at.minute} {at.hour} {at.day} {at.month} * {cmd}"
            stage = "building the new crontab"
            new = build_crontab(current, TEST_TAG, [line], system_tz,
                                "one-time test by the Recurring Scheduler app")
            stage = "writing the crontab"
            _write_crontab(ssh, current, new)
    except Exception as e:
        log.warning(f"[BRAINIAC] Test install failed while {stage}: {describe_error(e)}")
        raise BrainiacError(f"Failed while {stage}: {describe_error(e)}") from None
    return {"run_at": at.strftime("%Y-%m-%d %H:%M IST"), "line": line, "path": path,
            "installed_at": _now_ist().strftime("%Y-%m-%dT%H:%M:%S"),
            "fingerprint": _fingerprint(current)}


def check_test_job(username: str, password: str, test: dict, remove: bool = False) -> dict:
    """Read the test's result and confirm the rest of the crontab is unchanged.
    remove=True also deletes the TEST block."""
    with BrainiacSSH(username, password) as ssh:
        runs = [r for r in _read_history(ssh)
                if r["sched_id"] == "TEST" and r["stamp"] >= test["installed_at"][:19]]
        _, out = ssh.run(f'f=$(ls -1t "{APP_DIR}"/runs/TEST_*.out 2>/dev/null | head -1); '
                         f'[ -n "$f" ] && {{ echo "$f"; tail -n 60 "$f"; }} || echo "(no run output yet)"')
        _, diag = ssh.run(_diagnostics_cmd(test["path"]), timeout=30)
        # [.] keeps the pattern from matching this pgrep's own shell
        _, running = ssh.run("pgrep -u \"$(id -un)\" -f 'run_job[.]sh TEST' >/dev/null && echo yes || echo no")
        current = _read_crontab(ssh)
        unchanged = _fingerprint(current) == test["fingerprint"]
        _, block_present = _split_block(current, TEST_TAG)
        removed = False
        if remove and block_present:
            new = build_crontab(current, TEST_TAG, [], _system_tz(ssh), "")
            _write_crontab(ssh, current, new)
            removed = True
    return {"runs": runs, "output": out.strip(), "running": running.strip() == "yes",
            "others_unchanged": unchanged, "block_present": block_present and not removed,
            "removed": removed, "crontab": current, "diagnostics": diag.strip()}


def _diagnostics_cmd(path: str) -> str:
    """Read-only: where did the SAS log / Grid output of a run end up?"""
    q = shlex.quote(path)
    return (f'P={q}; D=$(dirname "$P"); N=$(basename "$P" .sas); '
            'echo "now: $(date)"; '
            'echo "program folder writable: $(test -w "$D" && echo yes || echo no)"; '
            'echo "-- $N.log / .lst in program folder and home --"; '
            'timeout 10 ls -l --time-style=+%F_%T "$D/$N.log" "$D/$N.lst" "$HOME/$N.log" "$HOME/$N.lst" 2>&1; '
            'echo "-- files changed in the last 3 hours (home, program folder) --"; '
            'timeout 15 find "$HOME" "$D" -maxdepth 1 -type f -mmin -180 '
            '-printf "%TF_%TT  %s  %p\n" 2>/dev/null | sort -r | head -20; '
            'echo "-- Grid job output files (sassub.o*) --"; '
            'timeout 10 ls -lt --time-style=+%F_%T "$HOME"/sassub.o* "$D"/sassub.o* 2>/dev/null | head -5')


# ============================================================================
# CUSTOM JOBS (admin): run a program once at a chosen date/time
# ============================================================================
# Kept in their own CUSTOM block, so they are independent of the user's app
# schedules, of the BLOCK_TAG sync and of CLUWE. The crontab itself is the
# record: each line ends with a comment holding the job's id and the time as
# the user entered it. The time is converted to Brainiac's own clock and the
# block pins CRON_TZ to that zone, so the entry fires at the same instant
# whatever CRON_TZ lines precede it.

TIME_ZONES = {
    "IST (Asia/Kolkata)": "Asia/Kolkata",
    "US Eastern - Indianapolis (America/Indiana/Indianapolis)": "America/Indiana/Indianapolis",
    "UTC": "UTC",
}

_CUSTOM_RE = re.compile(rf"# {re.escape(CUSTOM_TAG)} id=(\S+) at=(\S+ \S+) tz=(\S+)\s*$")


def _zone(name):
    from zoneinfo import ZoneInfo
    try:
        return ZoneInfo(name)
    except Exception:
        raise BrainiacError(f"Unknown time zone '{name}'") from None


def convert_time(run_date: str, time_str: str, tz_name: str, server_tz: str) -> dict:
    """The instant the user means, on the user's clock, Brainiac's clock and IST."""
    hour, minute = _cron_time(time_str)
    local = datetime.strptime(run_date, "%Y-%m-%d").replace(
        hour=hour, minute=minute, tzinfo=_zone(tz_name))
    # Reject wall-clock times skipped by a DST change (e.g. 02:30 on the spring-forward day)
    if local.astimezone(timezone.utc).astimezone(local.tzinfo).replace(tzinfo=None) != local.replace(tzinfo=None):
        raise ValueError(f"{run_date} {time_str} does not exist in {tz_name} (clock change)")
    return {"local": local, "server": local.astimezone(_zone(server_tz)),
            "ist": local.astimezone(_zone(CRON_TZ)), "server_tz": server_tz}


def _custom_lines(text):
    """Entry lines inside the CUSTOM block (CRON_TZ lines excluded)."""
    lines, inside = [], False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith(_begin(CUSTOM_TAG)):
            inside = True
        elif s == _end(CUSTOM_TAG):
            inside = False
        elif inside and s and not s.startswith("#") and not s.startswith("CRON_TZ"):
            lines.append(line)
    return lines


def _parse_custom(line):
    m = _CUSTOM_RE.search(line)
    if not m:
        return None
    path = ""
    try:
        path = shlex.split(line.split(f'"{HELPER}"', 1)[1].split("#", 1)[0])[1]
    except Exception:
        pass
    return {"id": m.group(1), "entered": m.group(2), "tz": m.group(3), "path": path, "line": line}


def add_custom_job(username: str, password: str, path: str, run_date: str,
                   time_str: str, tz_name: str) -> dict:
    """Schedule `path` to run once at run_date time_str in tz_name."""
    path = to_linux(path.strip().strip('"'))      # Z:\qa\... or \\server\... -> /lillyce/qa/...
    if not path.startswith("/") or not path.lower().endswith(".sas"):
        raise ValueError("Enter the full path of a .sas program (network drive, e.g. Z:\\qa\\..., "
                         "or Linux, e.g. /lillyce/qa/...)")
    stage = "connecting to Brainiac"
    try:
        with BrainiacSSH(username, password) as ssh:
            stage = "reading Brainiac's time zone"
            server_tz = _system_tz(ssh)
            t = convert_time(run_date, time_str, tz_name, server_tz)
            # Any minute that has not started yet is accepted (10:28 at 10:27:55)
            if t["local"] <= datetime.now(timezone.utc):
                raise ValueError(f"{run_date} {time_str} {tz_name} has already started "
                                 f"(now {datetime.now(t['local'].tzinfo):%Y-%m-%d %H:%M:%S}); "
                                 f"pick a later minute")
            stage = "installing the helper script"
            _install_helper(ssh)
            stage = "checking the program file"
            _, readable = ssh.run(f"timeout 5 test -r {shlex.quote(path)} && echo yes || echo no")
            if readable.strip() != "yes":
                raise BrainiacError(f"{path} is missing or not readable on Brainiac")
            stage = "reading the crontab"
            current = _read_crontab(ssh)
            job_id = f"C{datetime.now(timezone.utc):%y%m%d%H%M%S}"
            srv = t["server"]
            # End date = IST date of the run: run_job.sh skips it on any later date,
            # so the yearly repeat of this day/month entry never runs.
            cmd = (f'/bin/bash -l "{HELPER}" {job_id} {shlex.quote(path)} {t["ist"]:%Y-%m-%d} '
                   f'# {CUSTOM_TAG} id={job_id} at={t["local"]:%Y-%m-%d %H:%M} tz={tz_name}')
            if "\n" in cmd or "\r" in cmd:
                raise ValueError("path contains a line break")
            line = f"{srv.minute} {srv.hour} {srv.day} {srv.month} * " + cmd.replace("%", r"\%")
            stage = "writing the crontab"
            new = build_crontab(current, CUSTOM_TAG, _custom_lines(current) + [line], server_tz,
                                "jobs added from the Admin tab; edits here may be overwritten",
                                block_tz=server_tz)
            _write_crontab(ssh, current, new)
            # Cron checks its tables at second :00. If the entry landed within a few
            # seconds of (or after) its minute, cron may skip it -- start it now; the
            # claim in run_job.sh stops a second run if cron starts it as well.
            stage = "checking Brainiac's clock"
            _, epoch = ssh.run("date +%s")
            started_now = int(epoch.strip().splitlines()[-1]) >= int(t["local"].timestamp()) - 5
            if started_now:
                stage = "starting the job"
                ssh.run(f'nohup setsid /bin/bash -l "{HELPER}" {job_id} {shlex.quote(path)} '
                        f'{t["ist"]:%Y-%m-%d} </dev/null >/dev/null 2>&1 &', check=True)
    except (ValueError, BrainiacError) as e:
        if isinstance(e, ValueError):
            raise
        raise BrainiacError(f"Failed while {stage}: {describe_error(e)}") from None
    except Exception as e:
        log.warning(f"[BRAINIAC] Custom job failed while {stage}: {describe_error(e)}")
        raise BrainiacError(f"Failed while {stage}: {describe_error(e)}") from None
    log.info(f"[BRAINIAC] Custom job {job_id} for {username}: {path} at "
             f"{t['local']:%Y-%m-%d %H:%M} {tz_name} = {srv:%Y-%m-%d %H:%M} {server_tz}")
    return {"id": job_id, "line": line, "path": path,
            "entered": f"{t['local']:%Y-%m-%d %H:%M} {tz_name}",
            "brainiac": f"{srv:%Y-%m-%d %H:%M} {server_tz} (Brainiac clock)",
            "ist": f"{t['ist']:%Y-%m-%d %H:%M} IST", "started_now": started_now}


def custom_jobs_status(username: str, password: str, remove_ids=()) -> dict:
    """List custom jobs with their run results; optionally remove some."""
    with BrainiacSSH(username, password) as ssh:
        current = _read_crontab(ssh)
        jobs = [j for j in (_parse_custom(l) for l in _custom_lines(current)) if j]
        hist = _read_history(ssh)
        for j in jobs:
            j["runs"] = [r for r in hist if r["sched_id"] == j["id"]]
            _, out = ssh.run(f'f=$(ls -1t "{APP_DIR}"/runs/{j["id"]}_*.out 2>/dev/null | head -1); '
                             f'[ -n "$f" ] && {{ echo "$f"; tail -n 40 "$f"; }}')
            j["output"] = out.strip()
            _, running = ssh.run(f"pgrep -u \"$(id -un)\" -f 'run_job[.]sh {j['id']} ' "
                                 f">/dev/null && echo yes || echo no")
            j["running"] = running.strip() == "yes"
        server_tz = _system_tz(ssh)
        _, now = ssh.run("date '+%Y-%m-%d %H:%M %Z'")
        removed = []
        if remove_ids:
            keep = [l for l in _custom_lines(current)
                    if (_parse_custom(l) or {}).get("id") not in remove_ids]
            new = build_crontab(current, CUSTOM_TAG, keep, server_tz,
                                "jobs added from the Admin tab; edits here may be overwritten",
                                block_tz=server_tz)
            if new != current:
                _write_crontab(ssh, current, new)
            removed = [j["id"] for j in jobs if j["id"] in remove_ids]
            jobs = [j for j in jobs if j["id"] not in remove_ids]
            current = new
    return {"jobs": jobs, "removed": removed, "server_tz": server_tz,
            "server_now": now.strip(), "crontab": current}


# ============================================================================
# RUN NOW (Brainiac mode)
# ============================================================================

def run_now(username: str, password: str, path: str, sched_id=None, tz: str = CRON_TZ) -> dict:
    """Start a program on Brainiac immediately (detached), through run_job.sh,
    so it gets the same log check, email and history line as cron runs.
    sched_id: a saved schedule's id (its result is then imported into the
    app's history), or None for an unsaved one-off run."""
    path = to_linux((path or "").strip().strip('"'))
    if not path.startswith("/") or not path.lower().endswith(".sas"):
        raise ValueError(f"Not a full .sas path: {path}")
    job_id = str(sched_id) if sched_id else f"R{datetime.now(timezone.utc):%y%m%d%H%M%S}"
    stage = "connecting to Brainiac"
    try:
        with BrainiacSSH(username, password) as ssh:
            stage = "installing the helper script"
            _install_helper(ssh)
            stage = "checking the program file"
            _, readable = ssh.run(f"timeout 5 test -r {shlex.quote(path)} && echo yes || echo no")
            if readable.strip() != "yes":
                raise BrainiacError(f"{path} is missing or not readable on Brainiac")
            stage = "starting the job"
            ssh.run(f'nohup setsid /bin/bash -l "{HELPER}" {shlex.quote(job_id)} {shlex.quote(path)} - '
                    f'{shlex.quote(tz)} </dev/null >/dev/null 2>&1 &', check=True)
    except BrainiacError as e:
        raise BrainiacError(f"Failed while {stage}: {describe_error(e)}") from None
    except Exception as e:
        raise BrainiacError(f"Failed while {stage}: {describe_error(e)}") from None
    log.info(f"[BRAINIAC] Run now by {username}: {path} (id {job_id})")
    return {"id": job_id, "path": path}


def refresh_results(username: str, password: str, user_id: int) -> int:
    """Import new run results from Brainiac into the app's history."""
    with BrainiacSSH(username, password) as ssh:
        return _import_history(user_id, _read_history(ssh))
