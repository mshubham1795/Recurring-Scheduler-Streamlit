"""
Admin tab -- visible only to SCHEDULER_ADMINS. Download/restore all users'
schedules, check the off-server backup status, and test SSH to Brainiac.
"""
import streamlit as st
from datetime import datetime

from config.constants import ADMIN_USERS, BACKUP_API_KEY_ENV, BRAINIAC_HOST
from core import backup
from utils.excel_parser import create_admin_backup_export, parse_admin_backup


def is_admin() -> bool:
    """True if the logged-in user is an admin."""
    return st.session_state.get("auth_user", "").strip().lower() in ADMIN_USERS


def render():
    """Render the Admin tab."""
    rows = backup.export_schedules()
    users = {r["username"].lower() for r in rows}
    active = sum(1 for r in rows if r["active"])

    st.markdown(f"#### All Users' Schedules ({len(rows)} total, {active} active, {len(users)} user(s))")

    # ── Download ──
    st.download_button(
        "📥 Download All Schedules (Excel)",
        data=create_admin_backup_export(rows).getvalue(),
        file_name=f"all_schedules_{datetime.now():%Y%m%d_%H%M}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        key="dl_admin_all",
        disabled=not rows,
    )

    st.divider()

    # ── Backup status ──
    status = backup.get_status()
    st.markdown("#### Automatic Backup")
    st.caption(f"App process {status['process_id']} running since {status['process_started']}. "
               f"If this changes without a deploy or settings change, Connect restarted the app.")
    if not status["configured"]:
        if not status["key_set"]:
            st.error(f"Backup is OFF. Add **{BACKUP_API_KEY_ENV}** (Connect API key) "
                     f"in the app's Runtime → Environment Variables.")
        else:
            st.error("Backup is OFF: Connect server URL not found (CONNECT_SERVER).")
    else:
        if status["restore_message"]:
            st.info(status["restore_message"])
        if status["restore_pending"]:
            st.warning("Restoring from backup... (retrying until Connect responds)")
        elif status["last_backup"]:
            st.success(f"Last backup: {status['last_backup']} ({status['last_backup_count']} schedule(s))")
        elif status["backup_pending"]:
            st.info("Backup in progress — refresh in a few seconds.")
        else:
            st.info("No changes since the app started; nothing new to back up.")
        if status["last_error"]:
            st.error(f"Last backup error: {status['last_error']}")

    c1, c2 = st.columns(2)
    with c1:
        if st.button("☁️ Back Up Now", key="admin_backup_now", disabled=not status["configured"]):
            try:
                with st.spinner("Backing up..."):
                    n = backup.backup_now()
                st.toast(f"✅ Backed up {n} schedule(s)")
            except Exception as e:
                st.error(f"Backup failed: {e}")
    with c2:
        if st.button("♻️ Restore From Latest Backup", key="admin_restore_cloud",
                     disabled=not status["configured"]):
            try:
                with st.spinner("Restoring..."):
                    added, skipped = backup.restore_latest_now()
                st.success(f"Restored {added} schedule(s); {skipped} already present or skipped.")
            except Exception as e:
                st.error(f"Restore failed: {e}")

    st.divider()

    # ── Restore from file ──
    st.markdown("#### Restore From Excel")
    st.caption("Upload a file downloaded above. Schedules are added back under each User_ID; "
               "existing schedules are never changed or duplicated.")
    uploaded = st.file_uploader("All-schedules backup (.xlsx)", type=["xlsx"], key="admin_restore_file")
    if uploaded and st.button("Restore From File", key="admin_restore_file_btn", type="primary"):
        try:
            restored = parse_admin_backup(uploaded)
            added, skipped = backup.restore_schedules(restored)
            st.success(f"Restored {added} schedule(s); {skipped} already present or skipped.")
        except Exception as e:
            st.error(f"Restore failed: {e}")

    st.divider()
    _render_brainiac_test()


def _render_brainiac_test():
    """Read-only SSH test: can this app server log in to the Brainiac cron host?"""
    st.markdown("#### Test Brainiac Connection")
    st.caption(f"Checks whether Posit Connect can SSH to **{BRAINIAC_HOST}**, then runs read-only "
               f"readiness checks for cron scheduling (cron access, time zone, /lillyce mount, "
               f"SAS launcher, your crontab). Changes nothing; the password "
               f"is used for this one login and never stored.")

    with st.form("brainiac_test_form", clear_on_submit=True):
        c1, c2 = st.columns(2)
        with c1:
            host = st.text_input("Host", value=BRAINIAC_HOST)
        with c2:
            password = st.text_input(f"Password for {st.session_state.get('auth_user', '')}",
                                     type="password")
        submitted = st.form_submit_button("🔌 Test Connection", type="primary")

    if submitted:
        if not password:
            st.error("Enter your password.")
            return
        from core.brainiac import test_connection
        me = st.session_state.get("auth_user", "").strip()
        with st.spinner(f"Connecting to {host.strip()}..."):
            try:
                result = test_connection(me, password, host=host.strip(),
                                         sample_files=_my_schedule_files(me))
            except Exception as e:
                result = {"ok": False, "steps": [{"step": "Test", "ok": False,
                                                   "detail": f"{type(e).__name__}: {e}", "ms": 0}],
                          "outputs": {}}
        del password
        st.session_state["brainiac_test_result"] = result

    result = st.session_state.get("brainiac_test_result")
    if not result:
        return
    if result["ok"]:
        st.success("✅ Posit Connect CAN log in to Brainiac over SSH.")
    else:
        st.error(f"❌ Failed at: {result['steps'][-1]['step']}")
    for s in result["steps"]:
        icon = "✅" if s["ok"] else "❌"
        st.markdown(f"{icon} **{s['step']}** ({s['ms']} ms) — `{s['detail']}`")
    if result["outputs"]:
        st.code("\n".join(f"{k}: {v}" for k, v in result["outputs"].items()), language="text")
    if result.get("readiness"):
        st.markdown("##### Cron readiness checks")
        st.caption("Informational. Please share a screenshot of this section so we can plan the "
                   "Brainiac cron option (CLUWE scheduling is unchanged).")
        st.code("\n\n".join(f"── {k} ──\n{v}" for k, v in result["readiness"].items()),
                language="text")


def _my_schedule_files(username: str) -> list:
    """Full Linux paths of up to 3 of this user's active schedules."""
    from core.paths import to_linux
    files = []
    for r in backup.export_schedules():
        if r["username"].lower() != username.lower() or not r["active"]:
            continue
        name = r["file"] or ""
        if name and not name.lower().endswith(".sas"):
            name += ".sas"
        path = to_linux(r["path"] or "").rstrip("/") + "/" + name
        if path not in files:
            files.append(path)
        if len(files) == 3:
            break
    return files
