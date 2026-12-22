"""
Off-server backup of every user's schedules to Posit Connect.

The local SQLite file can be wiped by server maintenance, so after every
schedule change a snapshot (keyed by Lilly ID) is uploaded as a bundle of a
private Connect content item owned by the API key's user. If the app starts
with an empty database, the latest snapshot is restored automatically.

No email is sent at startup: a deploy or a Runtime settings save also
restarts the process. Users are emailed by the scheduler only when one of
their schedules is actually due and cannot run (no live session).

Configuration: SCHEDULER_BACKUP_API_KEY (Connect API key, set in Vars).
The server URL comes from CONNECT_SERVER, which Connect provides.
"""
import io
import os
import ssl
import json
import time
import tarfile
import hashlib
import logging
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from config.constants import BACKUP_API_KEY_ENV, BACKUP_CONTENT_NAME, TZ_OFFSET_HOURS
from core.database import get_connection

log = logging.getLogger("SASBackend")

BACKUP_FILE = "backup.json"
KEEP_BUNDLES = 50          # backup versions kept on Connect
DEBOUNCE_SEC = 10          # coalesce bursts of changes (e.g. Save All)
RETRY_SEC = 60             # wait before retrying a failed backup/restore

SCHEDULE_FIELDS = ("study", "path", "file", "time", "freq", "days",
                   "end_date", "priority", "active", "tz", "month_day", "week_parity", "run_after")

_trigger = threading.Event()
_start_lock = threading.Lock()
_started = False
_content_guid = None
_USER_TZ = timezone(timedelta(hours=TZ_OFFSET_HOURS))


def _now_str() -> str:
    """Current time in the user's timezone (IST by default) for display."""
    return datetime.now(_USER_TZ).strftime("%Y-%m-%d %H:%M IST")


_status = {
    "process_started": _now_str(),
    "process_id": os.getpid(),
    "backup_pending": False,
    "remote_backup_at": "",
    "last_backup": "",
    "last_backup_count": 0,
    "last_error": "",
    "restore_message": "",
    "restore_pending": False,
}


# ============================================================================
# CONFIG
# ============================================================================

def _server() -> str:
    url = os.environ.get("SCHEDULER_CONNECT_SERVER") or os.environ.get("CONNECT_SERVER", "")
    return url.rstrip("/")


def _api_key() -> str:
    return os.environ.get(BACKUP_API_KEY_ENV, "").strip()


def is_configured() -> bool:
    return bool(_server() and _api_key())


def get_status() -> dict:
    """Backup state for the Admin tab."""
    return dict(_status, configured=is_configured(), server=_server(),
                key_set=bool(_api_key()))


# ============================================================================
# CONNECT API
# ============================================================================

def _api(method: str, path: str, body: bytes = None, content_type: str = None) -> bytes:
    """Call the Connect server API and return the raw response body."""
    req = urllib.request.Request(_server() + "/__api__" + path, data=body, method=method)
    req.add_header("Authorization", f"Key {_api_key()}")
    if content_type:
        req.add_header("Content-Type", content_type)
    try:
        try:
            resp = urllib.request.urlopen(req, timeout=60)
        except urllib.error.URLError as e:
            if not isinstance(e.reason, ssl.SSLCertVerificationError):
                raise
            # Internal CA not in the Python trust store -- same fallback as CLUWE client
            resp = urllib.request.urlopen(req, timeout=60,
                                          context=ssl._create_unverified_context())
        return resp.read()
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:200]
        raise RuntimeError(f"Connect API {method} {path} -> HTTP {e.code}: {detail}") from None


def _api_json(method: str, path: str, payload=None):
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    raw = _api(method, path, body, "application/json" if body else None)
    return json.loads(raw) if raw else None


def _get_content_guid(create: bool = False):
    """Find (or create) the private backup content item owned by the key's user."""
    global _content_guid
    if _content_guid:
        return _content_guid

    me = _api_json("GET", "/v1/user")
    query = urllib.parse.urlencode({"name": BACKUP_CONTENT_NAME, "owner_guid": me["guid"]})
    items = _api_json("GET", f"/v1/content?{query}") or []
    if items:
        _content_guid = items[0]["guid"]
    elif create:
        item = _api_json("POST", "/v1/content", {
            "name": BACKUP_CONTENT_NAME,
            "title": "Recurring Scheduler Backup (do not delete)",
            "description": "Automatic backup of all users' recurring schedules.",
            "access_type": "acl",
        })
        _content_guid = item["guid"]
        log.info(f"[BACKUP] Created backup content item {_content_guid}")
    return _content_guid


def _build_bundle(payload: bytes, count: int, stamp: str) -> bytes:
    """Pack the snapshot as a static-content bundle (tar.gz with manifest)."""
    index = (f"<html><body><h3>Recurring Scheduler backup</h3>"
             f"<p>{count} schedule(s), taken {stamp}.</p></body></html>").encode("utf-8")
    files = {BACKUP_FILE: payload, "index.html": index}
    manifest = {
        "version": 1,
        "metadata": {"appmode": "static", "primary_document": "index.html"},
        "files": {name: {"checksum": hashlib.md5(data).hexdigest()}
                  for name, data in files.items()},
    }
    files["manifest.json"] = json.dumps(manifest, indent=2).encode("utf-8")

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = int(time.time())
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _prune_bundles(guid: str, bundles: list):
    """Delete old backup versions beyond KEEP_BUNDLES (the active one is refused)."""
    ordered = sorted(bundles, key=lambda b: int(b["id"]), reverse=True)
    for b in ordered[KEEP_BUNDLES:]:
        try:
            _api("DELETE", f"/v1/content/{guid}/bundles/{b['id']}")
        except Exception as e:
            log.debug(f"[BACKUP] Could not prune bundle {b['id']}: {e}")


# ============================================================================
# EXPORT / BACKUP
# ============================================================================

def export_schedules() -> list:
    """All users' schedules (active and inactive), keyed by Lilly ID."""
    rows = get_connection().execute("""
        SELECT u.username, s.*
        FROM schedules s
        JOIN users u ON s.owner_id = u.id
        ORDER BY u.username COLLATE NOCASE, s.study, s.time
    """).fetchall()
    return [{"username": r["username"], "created_at": r["created_at"],
             **{f: r[f] for f in SCHEDULE_FIELDS}} for r in rows]


def backup_now() -> int:
    """Upload a snapshot of all schedules to Connect. Returns the schedule count."""
    if not is_configured():
        raise RuntimeError(f"Backup not configured (set {BACKUP_API_KEY_ENV} in Vars)")
    if _status["restore_pending"]:
        raise RuntimeError("Waiting for restore to finish -- backup held so it cannot overwrite good data")

    # An empty snapshot is only possible after a completed restore (guarded
    # above), so it reflects users genuinely deleting their schedules.
    rows = export_schedules()

    stamp = _now_str()
    from core.brainiac_cron import brainiac_usernames, user_time_zones
    payload = json.dumps({"version": 1, "created_at": stamp, "schedules": rows,
                          "brainiac_users": brainiac_usernames(),
                          "user_time_zones": user_time_zones()},
                         indent=1).encode("utf-8")

    guid = _get_content_guid(create=True)
    raw = _api("POST", f"/v1/content/{guid}/bundles",
               _build_bundle(payload, len(rows), stamp), "application/gzip")
    bundle = json.loads(raw)
    try:
        _api_json("POST", f"/v1/content/{guid}/deploy", {"bundle_id": bundle["id"]})
    except Exception as e:
        # The bundle itself is the backup; activation is only cosmetic
        log.debug(f"[BACKUP] Deploy of bundle {bundle['id']} failed: {e}")
    try:
        _prune_bundles(guid, _api_json("GET", f"/v1/content/{guid}/bundles") or [])
    except Exception as e:
        log.debug(f"[BACKUP] Prune skipped: {e}")

    _status.update(last_backup=stamp, last_backup_count=len(rows), last_error="",
                   remote_backup_at=stamp)
    log.info(f"[BACKUP] Backed up {len(rows)} schedule(s) (bundle {bundle['id']})")
    return len(rows)


def request_backup():
    """Ask the background worker to back up soon (changes are coalesced)."""
    _status["backup_pending"] = True
    _trigger.set()


# ============================================================================
# RESTORE
# ============================================================================

def fetch_latest_backup():
    """Download the newest snapshot from Connect. Returns rows, or None if none exists.
    Users whose jobs run via Brainiac cron are re-marked as such, so CLUWE
    does not also submit jobs their crontab still runs."""
    guid = _get_content_guid()
    if not guid:
        return None
    bundles = _api_json("GET", f"/v1/content/{guid}/bundles") or []
    if not bundles:
        return None
    latest = max(bundles, key=lambda b: int(b["id"]))
    raw = _api("GET", f"/v1/content/{guid}/bundles/{latest['id']}/download")
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
        member = tar.extractfile(BACKUP_FILE)
        data = json.loads(member.read().decode("utf-8"))
    _status["remote_backup_at"] = data.get("created_at", "")
    from core.brainiac_cron import restore_brainiac_users, restore_user_time_zones
    restore_brainiac_users(data.get("brainiac_users", []))
    restore_user_time_zones(data.get("user_time_zones", {}))
    return data.get("schedules", [])


def _ensure_user(conn, username: str) -> int:
    conn.execute("INSERT OR IGNORE INTO users (username, created_at) VALUES (?, ?)",
                 (username, datetime.now().isoformat()))
    return conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()[0]


def restore_schedules(rows: list) -> tuple:
    """Merge rows into the database under their owner's Lilly ID.

    Existing schedules (same owner + path + file + time) are left untouched,
    so anything a user re-saved after an outage is kept.
    Returns (added, skipped).
    """
    conn = get_connection()
    now = datetime.now().isoformat()
    added = skipped = 0
    for r in rows:
        username = str(r.get("username", "")).strip()
        if (not username or not r.get("path") or not r.get("file")
                or (not r.get("time") and r.get("freq") != "After")):
            skipped += 1
            continue
        owner_id = _ensure_user(conn, username)
        cur = conn.execute("""
            INSERT OR IGNORE INTO schedules
            (owner_id, study, path, file, time, freq, days, end_date, priority, active,
             created_at, updated_at, tz, month_day, week_parity, run_after)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            owner_id,
            r.get("study", "") or "",
            r["path"],
            r["file"],
            r.get("time") or "",
            r.get("freq") or "Daily",
            r.get("days", "") or "",
            r.get("end_date", "") or "",
            r.get("priority") or "Medium",
            1 if r.get("active", 1) in (1, True, "1", "Yes", "yes", "TRUE", "True") else 0,
            r.get("created_at") or now,
            now,
            r.get("tz", "") or "",
            r.get("month_day", "") or "",
            r.get("week_parity", "") or "",
            r.get("run_after", "") or "",
        ))
        if cur.rowcount:
            added += 1
        else:
            skipped += 1
    conn.commit()
    log.info(f"[BACKUP] Restore merged {added} schedule(s), {skipped} skipped/already present")
    request_backup()
    return added, skipped


def restore_latest_now() -> tuple:
    """Admin action: merge the latest Connect snapshot into the database."""
    rows = fetch_latest_backup()
    if rows is None:
        raise RuntimeError("No backup found on Connect yet")
    return restore_schedules(rows)


def _restore_until_done():
    """Startup restore after an empty start. Retries until Connect answers."""
    while True:
        try:
            rows = fetch_latest_backup()
            if rows is None:
                _status["restore_message"] = f"App started with an empty database at {_now_str()}; no backup existed yet."
            else:
                added, _ = restore_schedules(rows)
                _status["restore_message"] = (
                    f"App started with an empty database at {_now_str()}; restored "
                    f"{added} schedule(s) from the backup taken {_status['remote_backup_at']}.")
            _status["restore_pending"] = False
            log.info(f"[BACKUP] {_status['restore_message']}")
            return
        except Exception as e:
            _status["restore_message"] = f"Started empty; restore failed, retrying: {e}"
            log.warning(f"[BACKUP] Restore failed, retrying in {RETRY_SEC}s: {e}")
            time.sleep(RETRY_SEC)


# ============================================================================
# WORKER
# ============================================================================

def _worker(started_empty: bool):
    if is_configured():
        if started_empty:
            _status["restore_pending"] = True
            _restore_until_done()
        _trigger.set()  # take a snapshot of the current state right away
    else:
        log.warning(f"[BACKUP] Not configured -- set {BACKUP_API_KEY_ENV} in the app's Vars")

    while True:
        _trigger.wait()
        time.sleep(DEBOUNCE_SEC)
        _trigger.clear()
        if not is_configured():
            continue
        if _status["restore_pending"]:
            # Never snapshot a half-empty database over the good backup
            time.sleep(RETRY_SEC)
            _trigger.set()
            continue
        try:
            backup_now()
            _status["backup_pending"] = _trigger.is_set()
        except Exception as e:
            _status["last_error"] = f"{_now_str()}: {e}"
            log.warning(f"[BACKUP] Backup failed, retrying in {RETRY_SEC}s: {e}")
            time.sleep(RETRY_SEC)
            _trigger.set()


def start_backup_worker():
    """Start the backup worker once per process (call after schema/migration)."""
    global _started
    with _start_lock:
        if _started:
            return
        _started = True
    started_empty = get_connection().execute(
        "SELECT COUNT(*) FROM schedules").fetchone()[0] == 0
    threading.Thread(target=_worker, args=(started_empty,), daemon=True).start()
    log.info(f"[BACKUP] Worker started (database {'empty' if started_empty else 'has data'})")
