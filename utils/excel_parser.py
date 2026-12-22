"""
Excel/CSV parsing and template generation using openpyxl.
Replaces the SheetJS (XLSX) library used in the original frontend.
"""
import time
import logging
from io import BytesIO

import openpyxl
from openpyxl.utils import get_column_letter

from utils.time_utils import fix_time, fix_date
from utils.validators import validate_time, validate_path_no_spaces, validate_end_date_not_expired

log = logging.getLogger("SASBackend")


def parse_upload(uploaded_file):
    """Parse uploaded Excel/CSV into list of job dicts.

    Args:
        uploaded_file: Streamlit UploadedFile object

    Returns:
        list of job dicts with validation flags
    """
    filename = uploaded_file.name.lower()

    if filename.endswith('.csv'):
        return _parse_csv(uploaded_file)
    else:
        return _parse_excel(uploaded_file)


def _parse_csv(uploaded_file):
    """Parse a CSV file into job list."""
    import csv
    import io

    content = uploaded_file.read().decode("utf-8", errors="replace")
    uploaded_file.seek(0)
    reader = csv.DictReader(io.StringIO(content))
    rows = list(reader)
    return _rows_to_jobs(rows)


def _parse_excel(uploaded_file):
    """Parse an Excel file into job list."""
    wb = openpyxl.load_workbook(uploaded_file, data_only=True, read_only=True)

    # Find "Schedule" sheet or use last sheet
    sheet_name = None
    for sn in wb.sheetnames:
        if sn.lower() == "schedule":
            sheet_name = sn
            break
    if not sheet_name:
        others = [sn for sn in wb.sheetnames if sn.lower() not in ("examples", "instructions")]
        sheet_name = (others or wb.sheetnames)[-1]

    ws = wb[sheet_name]

    # Read headers from first row
    rows_data = []
    headers = None
    for row in ws.iter_rows(values_only=True):
        if headers is None:
            headers = [str(cell).strip() if cell else "" for cell in row]
            continue
        if all(cell is None for cell in row):
            continue
        row_dict = {}
        for i, cell in enumerate(row):
            if i < len(headers) and headers[i]:
                row_dict[headers[i]] = str(cell).strip() if cell is not None else ""
        if any(v for v in row_dict.values()):
            rows_data.append(row_dict)

    wb.close()
    return _rows_to_jobs(rows_data)


def _rows_to_jobs(rows):
    """Convert raw row dicts to validated job dicts."""
    if not rows:
        return []

    # Validate required columns (case-insensitive)
    required = ['Study_Name', 'File_Path', 'File_Name', 'Frequency']
    cols = list(rows[0].keys())

    def get_col(row, target):
        """Case-insensitive column lookup."""
        for key in row:
            if key.strip().lower() == target.lower():
                return str(row[key]).strip()
        return ""

    # Check for missing required columns
    missing = []
    for req in required:
        found = any(c.strip().lower() == req.lower() for c in cols)
        if not found:
            missing.append(req)
    if missing:
        raise ValueError(f"Missing required columns: {', '.join(missing)}")

    jobs = []
    for i, row in enumerate(rows):
        st = fix_time(get_col(row, 'Start_Time'))
        ed = get_col(row, 'End_Date')
        if ed:
            ed = fix_date(ed)

        path = get_col(row, 'File_Path')
        file_name = get_col(row, 'File_Name')
        freq, extra, rule_warn = _parse_frequency(row, get_col)

        job = {
            "id": f"j{i}_{int(time.time() * 1000)}",
            "study": get_col(row, 'Study_Name'),
            "path": path,
            "file": file_name,
            "time": st or "",
            "freq": freq,
            "days": get_col(row, 'Days_of_Week') or "",
            "endDate": ed or "",
            "priority": get_col(row, 'Priority') or "Medium",
            "selected": False,
            "timeWarn": (bool(st) and not validate_time(st)) if freq == "After"
                        else (not validate_time(st) if st else True),
            "ruleWarn": rule_warn,
            **extra,
            "spaceWarn": not validate_path_no_spaces(path, file_name),
            "expiredWarn": not validate_end_date_not_expired(ed) if ed else False,
        }
        jobs.append(job)

    return jobs


_FREQ_ALIASES = {
    "daily": "Daily", "weekly": "Weekly",
    "biweekly": "Biweekly", "bi-weekly": "Biweekly", "fortnightly": "Biweekly",
    "every other week": "Biweekly", "alternate week": "Biweekly", "alternate weeks": "Biweekly",
    "monthly": "Monthly",
    "after": "After", "run after": "After", "chain": "After", "after previous": "After",
}


def _parse_frequency(row, get_col):
    """Frequency plus the extra fields it needs. Returns (freq, extra, warning)."""
    from core.brainiac_cron import parse_month_days, week_parity_for, brainiac_only
    raw = get_col(row, 'Frequency')
    freq = _FREQ_ALIASES.get(raw.strip().lower(), raw.strip() or "Daily")
    extra = {"month_day": "", "week_parity": "", "run_after": ""}
    if freq in ("Biweekly", "Monthly", "After") and not brainiac_only():
        return freq, extra, f"{freq} needs Brainiac execution"
    try:
        if freq == "Monthly":
            extra["month_day"] = parse_month_days(get_col(row, 'Day_of_Month'))
        elif freq == "Biweekly":
            start = fix_date(get_col(row, 'Start_Week')) if get_col(row, 'Start_Week') else ""
            if start:
                extra["week_parity"] = week_parity_for(start)
            else:
                from datetime import date
                extra["week_parity"] = week_parity_for(date.today())
        elif freq == "After":
            ra = get_col(row, 'Run_After')
            if not ra:
                raise ValueError("Run_After is required for After (path of the program to wait for)")
            from core.paths import to_linux
            ra = to_linux(ra.strip().strip('"'))
            if not ra.lower().endswith(".sas"):
                ra += ".sas"
            extra["run_after"] = ra
        elif freq not in ("Daily", "Weekly"):
            raise ValueError(f"unknown Frequency '{raw}'")
    except ValueError as e:
        return freq, extra, str(e)
    return freq, extra, ""


def _write_instructions_sheet(ws):
    """Write the standard instruction rows to a worksheet."""
    instructions = [
        ["Recurring Scheduler -- Excel Template Instructions"],
        [""],
        ["REQUIRED COLUMNS:"],
        ["  Study_Name    -- Unique study identifier (e.g., XXXX)"],
        ["  File_Path     -- Full directory path to the SAS program"],
        ["                   Accepted formats: Z:\\qa\\... or /lillyce/qa/..."],
        ["  File_Name     -- SAS script filename (must end in .sas)"],
        ["  Start_Time    -- Execution time in HH:MM 24-hour format, in the time zone"],
        ["                   selected at the top of the app (e.g. IST or US Eastern)"],
        ["  Frequency     -- Daily, Weekly, Biweekly, Monthly or After (see below)"],
        [""],
        ["OPTIONAL COLUMNS:"],
        ["  Days_of_Week  -- Comma-separated days (e.g., Mon, Wed, Fri)"],
        ["                   REQUIRED when Frequency = Weekly"],
        ["                   Ignored when Frequency = Daily"],
        ["  End_Date      -- When scheduling stops (YYYY-MM-DD). Leave blank for no end date."],
        ["  Priority      -- High | Medium | Low (default: Medium)"],
        ["  Day_of_Month  -- Monthly only: day(s) of the month, e.g. 5 or 1, 15"],
        ["  Start_Week    -- Biweekly only: any date in the first week it should run"],
        ["                   (blank = this week). It then runs every other week."],
        ["  Run_After     -- After only: full path of the program this one waits for"],
        ["                   (that program must be another row / schedule of yours)"],
        [""],
        ["FREQUENCY OPTIONS:"],
        ["  Daily   -- Runs automatically Monday to Friday at the specified Start_Time."],
        ["             No Days_of_Week needed (it is ignored for Daily)."],
        ["  Weekly  -- Runs only on the specific days listed in the Days_of_Week column."],
        ["             You MUST specify Days_of_Week (e.g., Mon, Wed, Fri)."],
        ["             Valid day names: Mon, Tue, Wed, Thu, Fri, Sat, Sun"],
        ["  Biweekly -- Every other week on Days_of_Week (blank = Mon-Fri),"],
        ["             starting with the week of Start_Week."],
        ["  Monthly -- On Day_of_Month each month at Start_Time (Days_of_Week ignored)."],
        ["             Months without that day (e.g. 31) are skipped."],
        ["  After   -- Runs right after the Run_After program, ONLY if it succeeded."],
        ["             Start_Time is ignored; it follows that program's schedule."],
        ["             Chains are allowed: A, then B after A, then C after B."],
        [""],
        ["  See the Examples sheet for one row of each frequency."],
        [""],
        ["HOW IT WORKS:"],
        ["  1. Fill in the Schedule sheet with your SAS programs (one row per schedule)"],
        ["  2. Upload this file in the app and click Save All"],
        ["  3. Your jobs are added to your own crontab on Brainiac and run at the defined time/day"],
        ["  4. Jobs run until End_Date (if set), or indefinitely if left blank"],
        ["  5. You can Run Now, Edit, Deactivate, or Reactivate schedules from the app"],
        [""],
        ["NOTES:"],
        ["  - File paths can use Z:\\ drive letter or /lillyce/ Linux format"],
        ["  - Paths and filenames must NOT contain spaces"],
        ["  - Same file at different times = separate schedules"],
        ["  - You get an email from Brainiac after each run with its result"],
        ["  - Times are in the time zone selected at the top of the app"],
    ]
    for row in instructions:
        ws.append(row)
    ws.column_dimensions['A'].width = 80


def _write_schedule_sheet(ws, data_rows=None):
    """Write Schedule sheet with headers, optional data rows, and column widths."""
    headers = ['Study_Name', 'File_Path', 'File_Name', 'Start_Time',
               'Frequency', 'Days_of_Week', 'End_Date', 'Priority',
               'Day_of_Month', 'Start_Week', 'Run_After']
    ws.append(headers)

    if data_rows:
        for s in data_rows:
            ws.append([
                s.get("study", ""),
                s.get("path", ""),
                s.get("file", ""),
                s.get("time", ""),
                s.get("freq", ""),
                s.get("days", ""),
                s.get("endDate", ""),
                s.get("priority", ""),
                s.get("month_day", ""),
                _start_week_hint(s),
                s.get("run_after", ""),
            ])

    widths = [15, 60, 30, 12, 12, 20, 15, 10, 14, 14, 60]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w


def _start_week_hint(s):
    """A date in the next week this Biweekly schedule runs (for re-upload)."""
    if s.get("freq") != "Biweekly" or str(s.get("week_parity")) not in ("0", "1"):
        return ""
    from datetime import date, timedelta
    d = date.today() - timedelta(days=date.today().weekday())
    if str(d.isocalendar()[1] % 2) != str(s["week_parity"]):
        d += timedelta(days=7)
    return d.isoformat()


_EX = "/lillyce/qa/ly0000000/x1x_mc_abcd/diva/programs/example"
_EXAMPLE_ROWS = [
    {"study": "ABCD", "path": _EX, "file": "daily_check.sas", "time": "09:00", "freq": "Daily",
     "priority": "Medium"},
    {"study": "ABCD", "path": _EX, "file": "weekly_report.sas", "time": "10:30", "freq": "Weekly",
     "days": "Mon, Thu", "priority": "Medium"},
    {"study": "ABCD", "path": _EX, "file": "missing_visit.sas", "time": "14:00", "freq": "Biweekly",
     "days": "Mon", "priority": "Medium"},
    {"study": "ABCD", "path": _EX, "file": "cpt_driver.sas", "time": "", "freq": "After",
     "run_after": _EX + "/missing_visit.sas", "priority": "Medium"},
    {"study": "ABCD", "path": _EX, "file": "monthly_summary.sas", "time": "14:00", "freq": "Monthly",
     "month_day": "5", "priority": "Medium"},
]


def create_template_workbook():
    """Create an Excel template workbook with Instructions and Schedule sheets.

    Returns:
        BytesIO buffer containing the .xlsx file
    """
    wb = openpyxl.Workbook()

    # Instructions sheet
    ws_instr = wb.active
    ws_instr.title = "Instructions"
    _write_instructions_sheet(ws_instr)

    # Schedule sheet (empty — user fills in their own schedules)
    ws_sched = wb.create_sheet("Schedule")
    _write_schedule_sheet(ws_sched)

    # Examples of each frequency (never read on upload: only "Schedule" is)
    ws_ex = wb.create_sheet("Examples")
    _write_schedule_sheet(ws_ex, data_rows=_EXAMPLE_ROWS)

    # Save to buffer
    buffer = BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    return buffer


def create_schedule_export(schedules):
    """Create an Excel workbook pre-filled with the given schedule data.

    Uses the same template format (Instructions + Schedule sheets) so the
    exported file can be re-uploaded directly.

    Args:
        schedules: list of schedule dicts with keys:
            study, path, file, time, freq, days, endDate, priority

    Returns:
        BytesIO buffer containing the .xlsx file
    """
    wb = openpyxl.Workbook()

    # Instructions sheet
    ws_instr = wb.active
    ws_instr.title = "Instructions"
    _write_instructions_sheet(ws_instr)

    # Schedule sheet with data
    ws_sched = wb.create_sheet("Schedule")
    _write_schedule_sheet(ws_sched, data_rows=schedules)

    # Save to buffer
    buffer = BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    return buffer


# Admin backup workbook: one row per schedule, keyed by owner's Lilly ID
ADMIN_BACKUP_HEADERS = ['User_ID', 'Study_Name', 'File_Path', 'File_Name', 'Start_Time',
                        'Frequency', 'Days_of_Week', 'End_Date', 'Priority', 'Time_Zone', 'Active',
                        'Day_of_Month', 'Week_Parity', 'Run_After']
_ADMIN_BACKUP_KEYS = ['username', 'study', 'path', 'file', 'time',
                      'freq', 'days', 'end_date', 'priority', 'tz', 'active',
                      'month_day', 'week_parity', 'run_after']


def create_admin_backup_export(rows):
    """Create a workbook of all users' schedules (from core.backup.export_schedules).

    Returns:
        BytesIO buffer containing the .xlsx file
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "All_Schedules"
    ws.append(ADMIN_BACKUP_HEADERS)
    for r in rows:
        values = [r.get(k, "") for k in _ADMIN_BACKUP_KEYS]
        values[_ADMIN_BACKUP_KEYS.index("active")] = "Yes" if r.get("active") else "No"
        ws.append(values)

    widths = [12, 15, 60, 30, 12, 12, 20, 15, 10, 26, 8, 14, 12, 60]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w

    buffer = BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    return buffer


def parse_admin_backup(uploaded_file):
    """Parse an admin backup workbook back into rows for core.backup.restore_schedules."""
    wb = openpyxl.load_workbook(uploaded_file, data_only=True, read_only=True)
    ws = wb[wb.sheetnames[0]]
    rows = list(ws.iter_rows(values_only=True))
    wb.close()
    if not rows:
        return []

    headers = [str(c).strip().lower() if c else "" for c in rows[0]]
    missing = [h for h in ADMIN_BACKUP_HEADERS[:4] if h.lower() not in headers]
    if missing:
        raise ValueError(f"Missing required columns: {', '.join(missing)}")

    result = []
    for row in rows[1:]:
        if all(c is None for c in row):
            continue
        cells = {headers[i]: ("" if c is None else str(c).strip())
                 for i, c in enumerate(row) if i < len(headers)}
        rec = {key: cells.get(h.lower(), "")
               for h, key in zip(ADMIN_BACKUP_HEADERS, _ADMIN_BACKUP_KEYS)}
        rec["time"] = fix_time(rec["time"]) or ""
        rec["end_date"] = fix_date(rec["end_date"]) or ""
        rec["active"] = 0 if rec["active"].lower() in ("no", "0", "false") else 1
        result.append(rec)
    return result
