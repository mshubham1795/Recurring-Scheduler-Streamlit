"""
Recurring Schedules tab -- active schedules table with sortable headers and Edit/Deactivate actions.
"""
import streamlit as st
from core.persistence import load_active_schedules, update_schedule, deactivate_schedule
from core.user_session import get_session_pool
from core.paths import to_linux
from ui.brainiac_auth import tz_short, sync_after_change, show_sync_note, run_now_brainiac
from core.brainiac_cron import (brainiac_only, schedule_tz, describe_when, parse_month_days,
                                 biweekly_start, second_program)


def render():
    """Render the Recurring Schedules tab."""
    owner_id = st.session_state.get("user_id")
    active = load_active_schedules(owner_id) if owner_id else []

    show_sync_note()
    if not active:
        st.markdown('''
        <div class="empty-state">
            <div style="font-size:40px;">📋</div>
            <h3>No Recurring Schedules</h3>
            <p style="font-size:13px; color:#888;">Upload a schedule file and click Save All.</p>
        </div>
        ''', unsafe_allow_html=True)
        return

    # Session health check — warn if the background scheduler has no session
    # (not relevant when the user's jobs run from their Brainiac crontab)
    from core.brainiac_cron import get_settings
    if owner_id and get_settings(owner_id)["run_via"] != "brainiac":
        pool = get_session_pool()
        pool_session = pool.get_session(owner_id)
        if not pool_session:
            st.warning(
                "⚠️ **No active background session.** Scheduled jobs will NOT auto-submit until you "
                "log out and log back in. This happens after a server restart or session expiry."
            )

    # Header
    col1, col2, col3 = st.columns([4, 1, 1])
    with col1:
        st.markdown(f"#### Recurring Schedules ({len(active)})")
    with col2:
        if st.button("🔄 Refresh", key="refresh_recur"):
            st.rerun()
    with col3:
        if active:
            from utils.excel_parser import create_schedule_export
            export_buf = create_schedule_export(active)
            st.download_button(
                "📥 Download",
                data=export_buf.getvalue(),
                file_name="recurring_schedules.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key="dl_recur_export",
            )

    # Sort state initialization
    if "recur_sort" not in st.session_state:
        st.session_state.recur_sort = "study"
    if "recur_sort_asc" not in st.session_state:
        st.session_state.recur_sort_asc = True

    # Sort schedules based on current sort state
    sort_key = st.session_state.recur_sort
    sort_asc = st.session_state.recur_sort_asc
    active.sort(key=lambda s: str(s.get(sort_key, "")).lower(), reverse=not sort_asc)

    # Clickable sortable table headers
    sort_cols = ["study", "file", "time", "freq", "days", "endDate"]
    header_labels = ["Study", "Program", "Time", "Frequency", "Days", "End Date", "Actions"]

    header_cols = st.columns([1, 2.5, 0.8, 1, 1, 1, 2.7])
    for idx, (col, label) in enumerate(zip(header_cols, header_labels)):
        with col:
            if idx < len(sort_cols):
                # Sortable header — show arrow indicator for active sort column
                sort_field = sort_cols[idx]
                arrow = ""
                if st.session_state.recur_sort == sort_field:
                    arrow = " ▲" if st.session_state.recur_sort_asc else " ▼"
                if st.button(f"{label}{arrow}", key=f"sort_hdr_{sort_field}",
                           type="secondary"):
                    if st.session_state.recur_sort == sort_field:
                        # Toggle direction
                        st.session_state.recur_sort_asc = not st.session_state.recur_sort_asc
                    else:
                        # Change sort column
                        st.session_state.recur_sort = sort_field
                        st.session_state.recur_sort_asc = True
                    st.rerun()
            else:
                st.markdown(f"**{label}**")

    st.divider()

    # Table rows
    for i, sched in enumerate(active):
        cols = st.columns([1, 2.5, 0.8, 1, 1, 1, 2.7])

        with cols[0]:
            st.markdown(f"**{sched.get('study', '')}**")
        with cols[1]:
            fp = (sched.get('path', '') + '/' if sched.get('path') else '') + sched.get('file', '')
            if second_program(sched):
                fp += f"  \n⤷ then {second_program(sched)}"
            st.write(fp)
        with cols[2]:
            st.write(f"{sched.get('time', '')} {tz_short(schedule_tz(sched))}")
        with cols[3]:
            st.write(sched.get('freq', ''))
        with cols[4]:
            st.write(describe_when(sched))
        with cols[5]:
            st.write(sched.get('endDate', '') or 'No end')
        with cols[6]:
            c1, c2, c3 = st.columns(3)
            with c1:
                if st.button("▶ Run Now", key=f"run_r_{i}", type="primary"):
                    _run_now(sched)
            with c2:
                if st.button("Edit", key=f"edit_r_{i}", type="secondary"):
                    st.session_state[f"editing_{i}"] = True
                    st.rerun()
            with c3:
                if st.button("Deactivate", key=f"deact_r_{i}"):
                    _deactivate(sched)

        # Edit form (inline)
        if st.session_state.get(f"editing_{i}", False):
            _render_edit_form(i, sched)


def _render_edit_form(idx, sched):
    """Render inline edit form for a schedule."""
    st.markdown("---")
    st.markdown(f"**Edit: {sched.get('study', '')} / {sched.get('file', '')}**")

    freq_options = ["Daily", "Weekly"] + (["Biweekly", "Monthly"] if brainiac_only() else [])
    cur = sched.get("freq", "Daily")
    fkey = f"edit_freq_{idx}"
    if st.session_state.get(fkey) not in freq_options:
        st.session_state[fkey] = cur if cur in freq_options else "Daily"
    new_freq = st.session_state[fkey]
    new_mday = new_bdate = None
    new_program2 = ""
    tkey = f"edit_then_{idx}"
    if tkey not in st.session_state:
        st.session_state[tkey] = bool(second_program(sched))
    has_second = brainiac_only() and st.session_state[tkey]

    col1, col2, col3, col4, col5 = st.columns(5)
    with col1:
        current_program = (sched.get('path', '') + '/' if sched.get('path') else '') + sched.get('file', '')
        new_program = st.text_input("Program 1 (path/file.sas)" if has_second
                                    else "Program (path/file.sas)", value=current_program,
                                    key=f"edit_program_{idx}")
    with col2:
        if new_freq == "Biweekly":
            try:
                cur_start = biweekly_start(sched.get("week_parity"))
            except ValueError:
                cur_start = None
            new_bdate = st.date_input("First run date", value=cur_start or "today",
                                      key=f"edit_bdate_{idx}", format="DD/MM/YYYY")
        new_time = st.text_input("Time (HH:MM)", value=sched.get("time", ""),
                                 key=f"edit_time_{idx}")
    with col3:
        st.selectbox("Frequency", freq_options, key=fkey, filter_mode=None)
    with col4:
        if new_freq == "Weekly":
            new_days = st.text_input("Days", value=sched.get("days", ""),
                                    key=f"edit_days_{idx}")
        elif new_freq == "Monthly":
            new_days = ""
            new_mday = st.text_input("Day(s) of month", value=sched.get("month_day", ""),
                                     key=f"edit_mday_{idx}")
        else:
            new_days = ""
            st.text_input("Days", value="", disabled=True, key=f"edit_days_off_{idx}_{new_freq}",
                          placeholder="Mon-Fri" if new_freq == "Daily" else "Biweekly")
    with col5:
        new_end = st.text_input("End Date (YYYY-MM-DD)", value=sched.get("endDate", ""),
                               key=f"edit_end_{idx}")
    if brainiac_only():
        st.checkbox("Run a second program after this one succeeds", key=tkey)
    if has_second:
        new_program2 = st.text_input("Program 2 (path/file.sas) -- runs only if program 1 succeeds",
                                     value=second_program(sched), key=f"edit_program2_{idx}")

    c1, c2 = st.columns(2)
    with c1:
        if st.button("Save Changes", key=f"save_edit_{idx}", type="primary"):
            import re, os
            extra, err = {"month_day": "", "week_parity": "", "run_after": ""}, ""
            try:
                if new_freq == "Monthly":
                    extra["month_day"] = parse_month_days(new_mday)
                elif new_freq == "Biweekly":
                    extra["week_parity"] = biweekly_start(new_bdate).isoformat()
                if has_second:
                    p2 = to_linux(new_program2.strip().strip('"'))
                    if not p2.startswith("/"):
                        raise ValueError("Program 2 needs its full path (/lillyce/... or Z:\\...)")
                    if not p2.lower().endswith(".sas"):
                        p2 += ".sas"
                    extra["run_after"] = p2
            except ValueError as e:
                err = str(e)
            if err:
                st.error(err)
            elif not new_time or not re.match(r'^\d{1,2}:\d{2}$', new_time.strip()):
                st.error("Time must be HH:MM format.")
            elif not new_program.strip():
                st.error("Program path/file is required.")
            else:
                # Parse program back into path and file
                program_stripped = new_program.strip().replace("\\", "/")
                new_file = program_stripped.split("/")[-1] if "/" in program_stripped else program_stripped
                new_path = program_stripped.rsplit("/", 1)[0] if "/" in program_stripped else ""
                new_path = to_linux(new_path)

                schedule_id = sched.get("id")
                if schedule_id:
                    update_schedule(schedule_id, {
                        "path": new_path,
                        "file": new_file,
                        "time": new_time.strip(),
                        "freq": new_freq,
                        "days": (new_days or "").strip(),
                        "end_date": new_end.strip(),
                        **extra,
                    })
                st.session_state[f"editing_{idx}"] = False
                st.toast("Schedule updated")
                sync_after_change()
                st.rerun()
    with c2:
        if st.button("Cancel", key=f"cancel_edit_{idx}"):
            st.session_state[f"editing_{idx}"] = False
            st.rerun()
    st.markdown("---")


def _run_now(sched):
    """Immediately submit a saved schedule to CLUWE. Falls back to session pool on expiry."""
    from core.jobs import submit_job
    from core.paths import to_linux
    from core.auth import get_user_auth_state
    from core.user_session import get_session_pool

    file_name = sched.get("file", "")
    if file_name and not file_name.lower().endswith(".sas"):
        file_name += ".sas"
    linux_path = to_linux(sched.get("path", "")).rstrip("/") + "/" + file_name
    if brainiac_only():
        then = second_program(sched)
        if run_now_brainiac(linux_path, sched_id=sched.get("id"), tz=schedule_tz(sched), then=then):
            st.toast(f"✅ {sched.get('study', '')}/{sched.get('file', '')} started on Brainiac "
                     f"— you will get an email with the result")
        return
    with st.spinner(f"Submitting {sched.get('file', '')} to CLUWE..."):
        result = submit_job(linux_path, schedule_time_local=None, send_email=True)

    # If session expired, try the session pool (keepalive may have kept it alive)
    if result.get("status") == "FAILED" and "401" in result.get("error", ""):
        user_id = st.session_state.get("user_id")
        if user_id:
            pool = get_session_pool()
            pool_session = pool.get_session(user_id)
            if pool_session:
                # Update the interactive session state with the pool session
                state = get_user_auth_state()
                state.cluwe_session = pool_session
                with st.spinner("Session refreshed. Retrying..."):
                    result = submit_job(linux_path, schedule_time_local=None, send_email=True)
            else:
                st.warning("Session expired. Please log out and log in again.")

    if result.get("status") == "SUCCESS":
        st.toast(f"✅ {sched.get('study', '')}/{sched.get('file', '')} submitted — executing now!")
    else:
        st.error(f"Failed: {result.get('error', 'Unknown error')}")


def _deactivate(sched):
    """Deactivate a schedule by ID."""
    schedule_id = sched.get("id")
    if schedule_id:
        deactivate_schedule(schedule_id)
    sync_after_change()
    st.toast("Deactivated and moved to Inactive tab")
    st.rerun()
