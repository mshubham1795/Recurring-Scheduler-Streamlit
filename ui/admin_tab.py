"""
Admin tab -- visible only to SCHEDULER_ADMINS. Download/restore all users'
schedules, check the off-server backup status, and test SSH to Brainiac.
"""
import streamlit as st
from datetime import datetime

from config.constants import ADMIN_USERS, BACKUP_API_KEY_ENV, BRAINIAC_HOST
from core import backup
from utils.excel_parser import create_admin_backup_export, parse_admin_backup
from ui.brainiac_auth import password_input, after_use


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
    st.divider()
    _render_live_test()
    st.divider()
    _render_custom_jobs()


def _render_custom_jobs():
    """Schedule a program at a chosen date/time in the user's own crontab,
    independent of the app's schedules and of CLUWE."""
    from datetime import datetime as _dt, time as _time
    from zoneinfo import ZoneInfo
    from core import brainiac_cron as bc
    from core.brainiac import describe_error

    me = st.session_state.get("auth_user", "").strip()
    st.markdown("#### Brainiac Cron: Schedule a Program")
    st.caption("Runs a program **once** at the date and time you choose, from your own crontab on "
               "Brainiac. Enter the time in the zone you pick; it is converted to Brainiac's clock "
               "for the cron entry. This does not use or change your app schedules or CLUWE, and "
               "lines outside the app's blocks are verified unchanged.")

    added = st.session_state.get("brainiac_custom_added")
    if added:
        st.success(f"Scheduled **{added['path']}**  \n"
                   f"Your time: **{added['entered']}**  \n"
                   f"Cron entry: **{added['brainiac']}**  \n"
                   f"IST: **{added['ist']}**")
        if added.get("started_now"):
            st.info("The entry was written within seconds of its start time, so the app "
                    "started the job directly (cron cannot pick up a minute that has begun). "
                    "It runs only once.")
        st.code(added["line"], language="text")

    files = _my_schedule_files(me)
    with st.form("brainiac_custom_add", clear_on_submit=False):
        path = st.text_input("Program (.sas file: network drive path like Z:\\qa\\... "
                             "or Linux path like /lillyce/qa/...)",
                             value=files[0] if files else "", key="bc_custom_path")
        c1, c2, c3 = st.columns([2, 1, 1])
        with c1:
            tz_label = st.selectbox("Time zone of the time you enter", list(bc.TIME_ZONES),
                                    key="bc_custom_tz")
        with c2:
            run_date = st.date_input("Date", value=_dt.now(ZoneInfo("Asia/Kolkata")).date(),
                                     key="bc_custom_date")
        with c3:
            run_time = st.time_input("Time", value=_time(10, 30), step=300, key="bc_custom_time")
        password = password_input("bc_custom_pw")
        go = st.form_submit_button("⏰ Schedule", type="primary")
    tz_name = bc.TIME_ZONES[tz_label]
    st.caption(f"Now in {tz_name}: {_dt.now(ZoneInfo(tz_name)):%Y-%m-%d %H:%M}")
    if go:
        if not password or not path.strip():
            st.error("Enter the program path and your password.")
        else:
            try:
                with st.spinner("Adding the cron entry on Brainiac..."):
                    st.session_state["brainiac_custom_added"] = bc.add_custom_job(
                        me, password, path, run_date.strftime("%Y-%m-%d"),
                        run_time.strftime("%H:%M"), tz_name)
                after_use(password)
                st.session_state.pop("brainiac_custom_status", None)
                st.rerun()
            except Exception as e:
                after_use(password, e)
                st.error(f"Could not schedule: {describe_error(e)}")
            finally:
                del password

    st.markdown("##### Scheduled programs and results")
    with st.form("brainiac_custom_check", clear_on_submit=True):
        password = password_input("bc_custom_pw2")
        check = st.form_submit_button("🔍 Refresh list and results")
    status = st.session_state.get("brainiac_custom_status")
    if check:
        if not password:
            st.error("Enter your password.")
        else:
            try:
                with st.spinner("Reading from Brainiac..."):
                    status = bc.custom_jobs_status(me, password)
                after_use(password)
                st.session_state["brainiac_custom_status"] = status
            except Exception as e:
                after_use(password, e)
                st.error(f"Could not read: {describe_error(e)}")
            finally:
                del password
    if not status:
        return
    st.caption(f"Brainiac clock: {status['server_now']} (zone {status['server_tz']})")
    if not status["jobs"]:
        st.info("No programs scheduled.")
    for j in status["jobs"]:
        st.markdown(f"**{j['id']}** · `{j['path']}` · {j['entered']} {j['tz']}")
        for r in j["runs"]:
            icon = {"SUCCESS": "✅", "WARNING": "⚠️", "SUBMITTED": "🟡"}.get(r["status"], "❌")
            st.markdown(f"&nbsp;&nbsp;{icon} **{r['status']}** at {r['stamp']} IST, "
                        f"{r['duration']}s, exit {r['rc']}: `{r['detail']}`")
        if not j["runs"]:
            st.caption("⏳ Running now." if j["running"] else "Not run yet.")
        if j["output"]:
            with st.expander(f"Launcher output ({j['id']})"):
                st.code(j["output"], language="text")
    if status["jobs"]:
        with st.form("brainiac_custom_remove", clear_on_submit=True):
            ids = st.multiselect("Remove entries", [j["id"] for j in status["jobs"]])
            password = password_input("bc_custom_pw3")
            rm = st.form_submit_button("🧹 Remove selected")
        if rm and ids:
            if not password:
                st.error("Enter your password.")
            else:
                try:
                    with st.spinner("Removing..."):
                        st.session_state["brainiac_custom_status"] = bc.custom_jobs_status(
                            me, password, remove_ids=set(ids))
                    after_use(password)
                    st.session_state.pop("brainiac_custom_added", None)
                    st.rerun()
                except Exception as e:
                    after_use(password, e)
                    st.error(f"Could not remove: {describe_error(e)}")
                finally:
                    del password
    with st.expander("Current crontab"):
        st.code(status["crontab"], language="text")


def _render_live_test():
    """Step 3: add ONE cron entry, let it run, verify, then remove it."""
    from core import brainiac_cron as bc
    from core.brainiac import describe_error

    me = st.session_state.get("auth_user", "").strip()
    st.markdown("#### Brainiac Cron: One-Time Live Test")
    st.caption("Adds a single entry to **your** crontab that runs the program once, a few minutes "
               "from now, through the same launcher CLUWE uses. Lines outside the app's block "
               "(including CLUWE's) are verified unchanged; the crontab is backed up to "
               "~/.recurring_scheduler/backups first. Your schedules and CLUWE submissions "
               "are not affected.")

    test = st.session_state.get("brainiac_live_test")
    if not test:
        files = _my_schedule_files(me)
        with st.form("brainiac_live_install", clear_on_submit=True):
            path = st.text_input("Program to run once (network drive or Linux path)",
                                 value=files[0] if files else "",
                                 help="Pick a harmless program: it really runs on the SAS Grid.")
            c1, c2 = st.columns([1, 2])
            with c1:
                minutes = st.number_input("Run in (minutes)", min_value=2, max_value=30, value=3)
            with c2:
                password = password_input("bc_live_pw")
            go = st.form_submit_button("🧪 Install test entry", type="primary")
        if go:
            if not password or not path.strip():
                st.error("Enter the program path and your password.")
                return
            try:
                with st.spinner("Installing test entry on Brainiac..."):
                    st.session_state["brainiac_live_test"] = bc.install_test_job(
                        me, password, path.strip(), int(minutes))
                after_use(password)
                st.session_state.pop("brainiac_live_result", None)
            except Exception as e:
                after_use(password, e)
                st.error(f"Could not install the test entry: {describe_error(e)}")
                return
            finally:
                del password
            st.rerun()
        return

    st.info(f"Test entry installed. It runs **{test['path']}** at **{test['run_at']}**. "
            f"Wait until after that time (plus the job's run time), then check the result. "
            f"You should also get an email.")
    st.code(test["line"], language="text")

    with st.form("brainiac_live_check", clear_on_submit=True):
        password = password_input("bc_live_pw2")
        c1, c2, c3 = st.columns(3)
        with c1:
            check = st.form_submit_button("🔍 Check result", type="primary")
        with c2:
            finish = st.form_submit_button("🧹 Check & remove test entry")
        with c3:
            forget = st.form_submit_button("Forget this test")
    if forget:
        st.session_state.pop("brainiac_live_test", None)
        st.session_state.pop("brainiac_live_result", None)
        st.rerun()
    if check or finish:
        if not password:
            st.error("Enter your password.")
            return
        try:
            with st.spinner("Reading results from Brainiac..."):
                st.session_state["brainiac_live_result"] = bc.check_test_job(
                    me, password, test, remove=finish)
            after_use(password)
        except Exception as e:
            after_use(password, e)
            st.error(f"Check failed: {describe_error(e)}")
        finally:
            del password

    res = st.session_state.get("brainiac_live_result")
    if not res:
        return
    if res["others_unchanged"]:
        st.success("✅ All crontab lines outside the app's block (including CLUWE's) are unchanged.")
    else:
        st.error("❌ Lines outside the app's block differ from before the test. Check `crontab -l` "
                 "and the backups in ~/.recurring_scheduler/backups.")
    if res["runs"]:
        for r in res["runs"]:
            icon = {"SUCCESS": "✅", "WARNING": "⚠️", "SUBMITTED": "🟡"}.get(r["status"], "❌")
            st.markdown(f"{icon} **{r['status']}** at {r['stamp']} IST, {r['duration']}s, "
                        f"exit {r['rc']}: `{r['detail']}`")
    elif res["running"]:
        st.info("⏳ The job is running now. Check again in a minute.")
    else:
        st.warning("No result yet. If the scheduled time has passed, check again shortly.")
    if res["removed"]:
        st.success("🧹 Test entry removed.")
        st.session_state.pop("brainiac_live_test", None)
    elif res["block_present"]:
        st.caption("The test entry is still in your crontab (it only runs once on that date).")
    if res.get("diagnostics"):
        st.markdown("##### Where did the SAS log go?")
        st.code(res["diagnostics"], language="text")
    with st.expander("Launcher output and current crontab"):
        st.code(res["output"], language="text")
        st.code(res["crontab"], language="text")


def _render_brainiac_test():
    """Read-only SSH test: can this app server log in to the Brainiac cron host?"""
    st.markdown("#### Test Brainiac Connection")
    st.caption(f"Checks whether Posit Connect can SSH to **{BRAINIAC_HOST}**, then runs read-only "
               f"readiness checks for cron scheduling (cron access, time zone, /lillyce mount, "
               f"SAS launcher and its sas.pl wrapper, your crontab, where CLUWE's cron jobs write "
               f"their logs). Changes nothing; your login password is reused from memory and never stored on disk.")

    with st.form("brainiac_test_form", clear_on_submit=True):
        c1, c2 = st.columns(2)
        with c1:
            host = st.text_input("Host", value=BRAINIAC_HOST)
        with c2:
            password = password_input("bc_conn_pw")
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
        if result.get("ok"):
            after_use(password)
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
