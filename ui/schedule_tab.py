"""
Schedule tab -- Excel upload, job table, add task form with Browse, save actions.
"""
import os
import re
import threading
import streamlit as st
from io import BytesIO

from utils.excel_parser import parse_upload, create_template_workbook
from utils.validators import deduplicate_key
from core.persistence import load_schedules, save_schedule, save_schedules
from core.paths import to_linux, extract_study_from_path
from ui.components import priority_pill, warning_icon
from ui.brainiac_auth import (current_tz, tz_short, sync_after_change, show_sync_note,
                              run_now_brainiac)
from core.brainiac_cron import brainiac_only, describe_when, parse_month_days

_FREQ_LABELS = {"Daily": "Daily (Mon-Fri)", "Weekly": "Weekly (chosen days)",
                "Biweekly": "Biweekly", "Monthly": "Monthly (day of month)",
                "Run Now": "Run Now"}


def _freq_options():
    base = ["Daily", "Weekly"]
    if brainiac_only():
        base += ["Biweekly", "Monthly"]
    return base + ["Run Now"]


def render():
    """Render the Schedule tab content."""
    # Info banner
    target = ("run them from your crontab on <strong>Brainiac</strong>" if brainiac_only()
              else "submit jobs to <strong>CLUWE Grid</strong>")
    st.markdown(
        '<div class="info-banner">'
        'Upload your Excel schedule. Define time, days, and optional end date. '
        f'Times are in <strong>{tz_short(current_tz())}</strong> (change it at the top). '
        f'The backend will automatically {target} at the defined times.</div>',
        unsafe_allow_html=True
    )
    show_sync_note()

    # Check if we have jobs loaded
    if "jobs" not in st.session_state:
        st.session_state.jobs = []

    if not st.session_state.jobs:
        _render_upload_area()
    else:
        _render_job_table()

    # OR separator
    st.markdown(
        '<div style="display:flex; align-items:center; margin:20px 0;">'
        '<div style="flex:1; height:1px; background:#E0E0E0;"></div>'
        '<span style="padding:0 16px; font:600 13px/1 \'Segoe UI\',sans-serif; color:#888;">OR</span>'
        '<div style="flex:1; height:1px; background:#E0E0E0;"></div>'
        '</div>',
        unsafe_allow_html=True
    )

    # Add Task section (always open, no expander)
    _render_add_task()


def _render_upload_area():
    """Render the file upload area — centered and large."""
    col1, col2 = st.columns([3, 1])
    with col1:
        st.markdown("#### Upload Schedule")
    with col2:
        template_buf = create_template_workbook()
        st.download_button(
            "📥 Download Template",
            data=template_buf.getvalue(),
            file_name="sas_schedule_template.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key="dl_template"
        )

    # Centered upload area
    col_l, col_c, col_r = st.columns([1, 4, 1])
    with col_c:
        uploaded = st.file_uploader(
            "Drop schedule Excel here or click to browse",
            type=["xlsx", "xls", "csv"],
            help="Columns: Study_Name, File_Path, File_Name, Start_Time, Frequency (Daily/Weekly), Days_of_Week, End_Date (optional)",
            key="excel_upload",
        )

        if uploaded:
            try:
                jobs = parse_upload(uploaded)
                st.session_state.jobs = jobs
                st.session_state.upload_filename = uploaded.name
                st.rerun()
            except ValueError as e:
                st.error(f"Upload error: {e}")
            except Exception as e:
                st.error(f"Error reading file: {e}")


def _render_job_table():
    """Render the job table after upload."""
    jobs = st.session_state.jobs
    valid_jobs = [j for j in jobs if not _blocked(j)]

    # Header with actions
    col1, col2, col3, col4, col5 = st.columns([3, 1, 1, 1, 1])
    with col1:
        st.markdown(f"#### Selected Programs ({len(valid_jobs)} schedulable)")
    with col2:
        if st.button("Save Selected", type="primary", key="save_sel"):
            _save_selected()
    with col3:
        if st.button("Save All", type="primary", key="save_all"):
            _save_all()
    with col4:
        template_buf = create_template_workbook()
        st.download_button("📥 Template", data=template_buf.getvalue(),
                          file_name="sas_schedule_template.xlsx",
                          mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                          key="dl_template2")
    with col5:
        if st.button("Close", key="close_jobs"):
            st.session_state.jobs = []
            st.rerun()

    # Select all checkbox
    all_selected = all(st.session_state.get(f"sel_{i}", j.get("selected", False))
                       for i, j in enumerate(jobs) if not _blocked(j)) if valid_jobs else False
    select_all = st.checkbox("Select all valid", value=all_selected, key="select_all_cb")
    if select_all != all_selected:
        for idx, j in enumerate(jobs):
            if not _blocked(j):
                st.session_state[f"sel_{idx}"] = select_all
        st.rerun()

    # Render table rows
    for i, job in enumerate(jobs):
        blocked = _blocked(job)

        cols = st.columns([0.5, 1.5, 3.5, 1, 2, 1.2, 1.5])

        with cols[0]:
            if not blocked:
                # Initialize session state for this checkbox if not yet set
                if f"sel_{i}" not in st.session_state:
                    st.session_state[f"sel_{i}"] = job.get("selected", False)
                new_sel = st.checkbox("Select", key=f"sel_{i}", label_visibility="collapsed")
                if new_sel != job.get("selected", False):
                    job["selected"] = new_sel
            else:
                st.markdown("", unsafe_allow_html=True)

        with cols[1]:
            st.markdown(f"**{job['study']}**")

        with cols[2]:
            fp = (job['path'] + '/' if job['path'] else '') + job['file']
            if job.get("run_after"):
                fp += f"  \n⤷ then {job['run_after']}"
            st.write(fp)

        with cols[3]:
            warn_html = ""
            if job.get("timeWarn"):
                warn_html = " ⚠️"
            st.write(f"{job['time'] or '--'}{warn_html}")

        with cols[4]:
            st.write(describe_when(job))

        with cols[5]:
            st.write(job.get('endDate') or 'No end')

        with cols[6]:
            if blocked:
                reasons = []
                if job.get("timeWarn"):
                    reasons.append("Invalid time")
                if job.get("spaceWarn"):
                    reasons.append("Spaces")
                if job.get("expiredWarn"):
                    reasons.append("Expired")
                if job.get("ruleWarn"):
                    reasons.append(job["ruleWarn"])
                st.markdown(f'<span style="color:#CF1322; font-size:11px;">{", ".join(reasons)}</span>',
                          unsafe_allow_html=True)
            else:
                if st.button("Save", key=f"save_one_{i}"):
                    _save_one(job)


def _browse_file():
    """Open file dialog using tkinter (no separate taskbar entry).
    The tkinter root is hidden and kept topmost so the dialog appears
    as a modal overlay rather than a separate window on the taskbar.
    Returns dict with path, file, study, fullpath or None if cancelled.
    """
    selected = [None]

    def open_dialog():
        try:
            import tkinter as tk
            from tkinter import filedialog

            # Create a hidden root window (no taskbar entry)
            root = tk.Tk()
            root.withdraw()  # Hide the root window
            root.attributes('-topmost', True)  # Keep dialog on top
            root.update()  # Force update so attributes take effect

            # Open the file dialog -- it will be modal to the hidden root
            filepath = filedialog.askopenfilename(
                parent=root,
                title="Select .sas File",
                initialdir=os.path.expanduser("~"),
                filetypes=[("SAS Files", "*.sas"), ("All Files", "*.*")]
            )

            if filepath:
                selected[0] = filepath

            root.destroy()
        except Exception:
            pass

    t = threading.Thread(target=open_dialog)
    t.start()
    t.join(timeout=120)

    if not selected[0]:
        return None

    fullpath = selected[0]
    filename = os.path.basename(fullpath)
    dirpath = os.path.dirname(fullpath)
    study = extract_study_from_path(fullpath)

    return {
        "path": dirpath,
        "file": filename,
        "study": study,
        "fullpath": fullpath,
    }


# ---- Server-side file browser (for Posit Connect / headless Linux) --------

# /lillyce itself may not be listable, but its subdirectories are.
# Show qa and prd as starting shortcuts.
_FB_SHORTCUTS = ["/lillyce/qa", "/lillyce/prd"]


@st.dialog("Browse Folder", width="small")
def _server_file_browser():
    """Compact scrollable dialog that navigates /lillyce folders.
    Shows qa/prd shortcuts when /lillyce itself isn't listable.
    """
    # Initialize current directory
    if "_fb_current_dir" not in st.session_state:
        st.session_state["_fb_current_dir"] = ""  # empty = show shortcuts

    current_dir = st.session_state["_fb_current_dir"]

    # If no current dir or at root level, show shortcuts
    if not current_dir:
        st.caption("/lillyce")
        st.markdown("**Select a folder to browse:**")
        with st.container(height=300):
            for shortcut in _FB_SHORTCUTS:
                label = shortcut.split("/")[-1]  # "qa" or "prd"
                if st.button(f"📁 {label}", key=f"_fb_sc_{label}",
                             use_container_width=True):
                    st.session_state["_fb_current_dir"] = shortcut
                    st.rerun(scope="fragment")
        return

    # Compact header: path + Up button
    h_col1, h_col2 = st.columns([4, 1])
    with h_col1:
        st.caption(current_dir)
    with h_col2:
        parent = os.path.dirname(current_dir)
        # Go up, but if parent is /lillyce (not listable), go back to shortcuts
        if st.button("⬆️", key="_fb_up", help="Go to parent folder"):
            if parent == "/lillyce" or parent == current_dir:
                st.session_state["_fb_current_dir"] = ""  # back to shortcuts
            else:
                st.session_state["_fb_current_dir"] = parent
            st.rerun(scope="fragment")

    # List directory contents
    try:
        entries = list(os.scandir(current_dir))
    except PermissionError:
        st.error("⛔ Permission denied")
        if st.button("⬅️ Back", key="_fb_back"):
            st.session_state["_fb_current_dir"] = ""
            st.rerun(scope="fragment")
        return
    except (FileNotFoundError, OSError):
        st.error("📂 Directory not found")
        st.session_state["_fb_current_dir"] = ""
        return

    # Separate into directories and .sas files
    dirs = sorted([e for e in entries if e.is_dir(follow_symlinks=True)],
                  key=lambda e: e.name.lower())
    sas_files = sorted([e for e in entries
                        if e.is_file(follow_symlinks=True)
                        and e.name.lower().endswith(".sas")],
                       key=lambda e: e.name.lower())

    if not dirs and not sas_files:
        st.info("No subdirectories or .sas files here.")
        return

    # Scrollable container for folders + files
    with st.container(height=350):
        for i, d in enumerate(dirs):
            if st.button(f"📁 {d.name}", key=f"_fb_d_{i}",
                         use_container_width=True):
                st.session_state["_fb_current_dir"] = d.path
                st.rerun(scope="fragment")

        if sas_files:
            st.divider()
            for i, f in enumerate(sas_files):
                if st.button(f"📄 {f.name}", key=f"_fb_f_{i}",
                             use_container_width=True, type="primary"):
                    dirpath = os.path.dirname(f.path)
                    filename = f.name
                    study = extract_study_from_path(f.path)

                    st.session_state["_browse_path_buf"] = dirpath
                    st.session_state["_browse_file_buf"] = filename
                    st.session_state["_browse_study_buf"] = study or ""
                    st.session_state["_browse_pending"] = True
                    st.session_state.pop("_fb_current_dir", None)
                    st.rerun()


def _render_add_task():
    """Render the Add Task form (always visible, no expander)."""
    # Show success message if a task was just added
    if st.session_state.get("_add_task_success"):
        st.success(st.session_state.pop("_add_task_success"))

    # Clear form fields BEFORE widgets render (avoids StreamlitAPIException)
    if st.session_state.get("_clear_add_form"):
        st.session_state["at_study"] = ""
        st.session_state["at_path"] = ""
        st.session_state["at_file"] = ""
        st.session_state["at_time"] = ""
        st.session_state["at_days"] = ""
        st.session_state["at_path2"] = ""
        st.session_state["at_file2"] = ""
        st.session_state["at_mday"] = ""
        st.session_state["at_then"] = False
        st.session_state["at_freq"] = "Daily"
        st.session_state["_clear_add_form"] = False

    st.markdown(
        '<div style="background:#FAFBFC; border:1px solid #E0E0E0; border-radius:6px; '
        'padding:18px; margin-top:4px;">'
        '<span style="font:600 14px/1 \'Segoe UI\',sans-serif; color:#1A1A2E;">➕ Add Task</span>'
        '</div>',
        unsafe_allow_html=True
    )
    st.markdown("")  # small spacing

    # Apply buffered browse results BEFORE widgets render (avoids StreamlitAPIException)
    # The browse result is stored in _browse_result by the Browse button handler,
    # and applied here on the NEXT rerun (before widgets are instantiated).
    if st.session_state.get("_browse_pending"):
        path_buf = st.session_state.pop("_browse_path_buf", "")
        if path_buf:  # Only set path if provided (Browse gives path, drop does not)
            st.session_state["at_path"] = path_buf
        st.session_state["at_file"] = st.session_state.pop("_browse_file_buf", "")
        study_buf = st.session_state.pop("_browse_study_buf", "")
        if study_buf:
            st.session_state["at_study"] = study_buf
        st.session_state["_browse_pending"] = False

    # Auto-populate Study from File Path when path changes
    _cur_path = st.session_state.get("at_path", "")
    if _cur_path and _cur_path != st.session_state.get("_prev_at_path", ""):
        _auto_study = extract_study_from_path(_cur_path)
        if _auto_study:
            st.session_state["at_study"] = _auto_study
    st.session_state["_prev_at_path"] = _cur_path

    # A bordered panel (not st.form) so the fields follow the Frequency choice
    if st.session_state.get("at_freq") not in _freq_options():
        st.session_state["at_freq"] = "Daily"
    month_day = start_date = None
    days = file_path2 = file_name2 = ""

    with st.container(border=True):
        freq = st.session_state["at_freq"]
        seq = brainiac_only() and st.session_state.get("at_then", False)
        col1, col2, col3 = st.columns(3)
        with col1:
            study = st.text_input("Study", placeholder="XXXX", key="at_study")
        with col2:
            file_path = st.text_input("File Path 1" if seq else "File Path",
                                      placeholder="/lillyce/qa/...", key="at_path")
        with col3:
            file_name = st.text_input("File Name 1" if seq else "File Name",
                                      placeholder="check.sas", key="at_file")
        if brainiac_only():
            st.checkbox("Run a second program after this one succeeds", key="at_then",
                        help="Program 2 starts right after program 1 finishes, on the same "
                             "schedule, and only if program 1 had no errors (exit 0).")
        if seq:
            s1, s2, s3 = st.columns(3)
            with s1:
                st.markdown("<div style='padding-top:34px;color:#555;font-size:13px;'>"
                            "⤷ then, only if program 1 succeeds (exit 0):</div>",
                            unsafe_allow_html=True)
            with s2:
                file_path2 = st.text_input("File Path 2", placeholder="/lillyce/qa/...",
                                           key="at_path2")
            with s3:
                file_name2 = st.text_input("File Name 2", placeholder="next.sas", key="at_file2")

        col5, col6, col7, col8 = st.columns(4)
        with col5:
            if freq == "Biweekly":
                start_date = st.date_input("First run date", value="today", key="at_bdate",
                                           format="DD/MM/YYYY",
                                           help="Runs on this date, then every 14 days "
                                                "(same weekday, every other week).")
            time_val = st.text_input(f"Time (HH:MM, {tz_short(current_tz())})",
                                     placeholder="10:00 (ignored for Run Now)", key="at_time")
        with col6:
            if freq == "Weekly":
                days = st.text_input("Days", key="at_days", placeholder="Mon, Wed, Thu")
            elif freq == "Monthly":
                month_day = st.text_input("Day(s) of month", placeholder="5  or  1, 15",
                                          key="at_mday",
                                          help="Months without that day (e.g. 31) are skipped.")
            elif freq == "Biweekly":
                st.text_input("Days", disabled=True, key=f"at_days_bw_{start_date}",
                              value=f"Every other {start_date:%A}" if start_date else "")
            else:
                st.text_input("Days", value="", placeholder="Mon-Fri" if freq == "Daily" else "--",
                              disabled=True, key=f"at_days_off_{freq}")
        with col7:
            end_date = st.date_input("End Date (optional)", value=None, key="at_end")
        with col8:
            st.selectbox("Frequency", _freq_options(), key="at_freq", filter_mode=None,
                         format_func=lambda f: _FREQ_LABELS.get(f, f))
        if freq == "Biweekly" and start_date:
            from core.brainiac_cron import biweekly_runs
            st.caption("Runs on: " + ", ".join(f"{d:%a %d-%b-%Y}" for d in biweekly_runs(start_date, 4))
                       + " ...")

        btn_col1, btn_col2 = st.columns([1, 5])
        with btn_col1:
            submitted = st.button("Add Task", type="primary", use_container_width=True,
                                  key="at_submit")

    # --- Submission logic ---
    if submitted:
        # Auto-populate study from path at submit time if study is empty
        if file_path and not study:
            _auto = extract_study_from_path(file_path.strip())
            if _auto:
                study = _auto

        def _full(path, name):
            fn = (name or "").strip()
            if fn and not fn.lower().endswith(".sas"):
                fn += ".sas"
            return to_linux((path or "").strip()).rstrip("/") + "/" + fn

        if not file_name:
            st.error("File name is required." if not seq else "File Name 1 is required.")
        elif not study:
            st.error("Study name is required.")
        elif seq and not (file_name2 or "").strip():
            st.error("File Name 2 is required (or untick 'Run a second program').")
        elif seq and _full(file_path, file_name) == _full(file_path2 or file_path, file_name2):
            st.error("Program 2 must be different from program 1.")
        elif freq == "Run Now":
            # Run Now: start immediately (Brainiac or CLUWE), don't save to database
            linux_path = _full(file_path, file_name)
            if brainiac_only():
                then = _full(file_path2 or file_path, file_name2) if seq else ""
                if run_now_brainiac(linux_path, then=then):
                    st.session_state["_clear_add_form"] = True
                    st.session_state["_add_task_success"] = (
                        f"✅ Run Now started on Brainiac: {study}/{file_name}"
                        + (f", then {file_name2} if it succeeds" if then else "")
                        + ". You will get an email with the result.")
                    st.rerun()
                return
            from core.jobs import submit_job
            with st.spinner("Submitting to CLUWE..."):
                result = submit_job(linux_path, schedule_time_local=None, send_email=True)
            if result.get("status") == "SUCCESS":
                st.session_state["_clear_add_form"] = True
                st.session_state["_add_task_success"] = f"✅ Run Now submitted: {study}/{file_name} — executing now!"
                st.rerun()
            else:
                st.error(f"Submission failed: {result.get('error', 'Unknown error')}")
        else:
            # Scheduled: validate and save to database
            extra, err = {"month_day": "", "week_parity": "", "run_after": ""}, ""
            try:
                if freq == "Monthly":
                    extra["month_day"] = parse_month_days(month_day)
                elif freq == "Biweekly":
                    if not start_date:
                        raise ValueError("Pick the first run date.")
                    extra["week_parity"] = start_date.isoformat()
                if seq:
                    extra["run_after"] = _full(file_path2 or file_path, file_name2)
            except ValueError as e:
                err = str(e)
            if err:
                st.error(err)
            elif not time_val or not time_val.strip():
                st.error("Time is required (HH:MM format) for scheduled tasks.")
            elif not re.match(r'^\d{1,2}:\d{2}$', time_val.strip()):
                st.error("Time must be HH:MM format (24-hour).")
            else:
                new_sched = {
                    "study": study.strip(),
                    "path": to_linux(file_path.strip()),
                    "file": file_name.strip(),
                    "time": time_val.strip(),
                    "freq": freq,
                    "days": days.strip() if freq == "Weekly" else "",
                    "endDate": str(end_date) if end_date else "",
                    "priority": "Medium",
                    "tz": current_tz(),
                    "active": True,
                    **extra,
                }
                # Save to database (upsert by owner_id + path + file + time)
                owner_id = st.session_state.get("user_id")
                if owner_id:
                    save_schedule(owner_id, new_sched)
                else:
                    save_schedule(1, new_sched)
                sync_after_change()
                st.session_state["_clear_add_form"] = True
                st.session_state["_add_task_success"] = (
                    f"✅ Task added: {study}/{file_name} at {time_val} {tz_short(current_tz())}, "
                    f"{describe_when(new_sched)}")
                st.rerun()


def _save_one(job):
    """Save a single job as a recurring schedule."""
    _save_recurring([job])


def _save_selected():
    """Save selected jobs as recurring schedules."""
    jobs = st.session_state.jobs
    selected = [j for i, j in enumerate(jobs)
                if st.session_state.get(f"sel_{i}", j.get("selected", False))
                and not _blocked(j)]
    if not selected:
        st.toast("Select jobs first")
        return
    _save_recurring(selected)


def _save_all():
    """Save all valid jobs as recurring schedules."""
    jobs = st.session_state.jobs
    valid = [j for j in jobs if not _blocked(j)]
    if not valid:
        st.toast("No valid jobs")
        return
    _save_recurring(valid)


def _save_recurring(job_list):
    """Save a list of jobs as recurring schedules to the database."""
    owner_id = st.session_state.get("user_id") or 1

    new_schedules = [{
        "study": j["study"],
        "path": to_linux(j["path"]),
        "file": j["file"],
        "time": j["time"],
        "freq": j["freq"],
        "days": j.get("days", ""),
        "endDate": j.get("endDate", ""),
        "priority": "Medium",
        "tz": current_tz(),
        "month_day": j.get("month_day", ""),
        "week_parity": j.get("week_parity", ""),
        "run_after": j.get("run_after", ""),
        "active": True,
    } for j in job_list]

    save_schedules(owner_id, new_schedules)
    where = "added to your Brainiac crontab" if brainiac_only() else "auto-submitted"
    st.success(f"✅ {len(new_schedules)} recurring schedule(s) saved "
               f"(times in {tz_short(current_tz())}). They will be {where} at the defined time/day.")
    sync_after_change()
    show_sync_note()


def _blocked(job) -> bool:
    return bool(job.get("timeWarn") or job.get("spaceWarn") or job.get("expiredWarn")
                or job.get("ruleWarn"))
