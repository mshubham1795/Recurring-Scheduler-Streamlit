"""
Admin tab -- visible only to SCHEDULER_ADMINS. Download/restore all users'
schedules and check the off-server backup status.
"""
import streamlit as st
from datetime import datetime

from config.constants import ADMIN_USERS, BACKUP_API_KEY_ENV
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
