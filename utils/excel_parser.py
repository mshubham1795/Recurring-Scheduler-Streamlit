"""
Excel/CSV parsing and template generation using openpyxl.
Replaces the SheetJS (XLSX) library used in the original frontend.
"""
import time
from datetime import datetime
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


def _cell_text(cell) -> str:
    """Cell value as text: real Excel times -> HH:MM, dates -> YYYY-MM-DD."""
    import datetime as _dt
    if cell is None:
        return ""
    if isinstance(cell, _dt.datetime):
        if (cell.hour, cell.minute, cell.second) != (0, 0, 0) and cell.year < 1901:
            return f"{cell.hour:02d}:{cell.minute:02d}"          # time stored with a 1899/1900 date
        return cell.strftime("%Y-%m-%d")
    if isinstance(cell, _dt.date):
        return cell.strftime("%Y-%m-%d")
    if isinstance(cell, _dt.time):
        return f"{cell.hour:02d}:{cell.minute:02d}"
    if isinstance(cell, float) and cell.is_integer():
        return str(int(cell))                                    # Day_of_Month 5.0 -> 5
    return str(cell).strip()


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
                row_dict[headers[i]] = _cell_text(cell)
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
            "priority": "Medium",
            "selected": False,
            "timeWarn": not validate_time(st) if st else True,
            "ruleWarn": rule_warn,
            **extra,
            "spaceWarn": not validate_path_no_spaces(path, file_name)
                         or " " in extra.get("run_after", ""),
            "expiredWarn": not validate_end_date_not_expired(ed) if ed else False,
        }
        jobs.append(job)

    return jobs


_FREQ_ALIASES = {
    "daily": "Daily", "weekly": "Weekly",
    "biweekly": "Biweekly", "bi-weekly": "Biweekly", "fortnightly": "Biweekly",
    "every other week": "Biweekly", "alternate week": "Biweekly", "alternate weeks": "Biweekly",
    "monthly": "Monthly",
    "sequence": "Sequence", "two programs in sequence": "Sequence", "chain": "Sequence",
    "after": "Sequence", "in sequence": "Sequence",
}


def _parse_frequency(row, get_col):
    """Frequency plus the extra fields it needs. Returns (freq, extra, warning)."""
    from core.brainiac_cron import parse_month_days, brainiac_only
    from core.paths import to_linux
    raw = get_col(row, 'Frequency')
    freq = _FREQ_ALIASES.get(raw.strip().lower(), raw.strip() or "Daily")
    extra = {"month_day": "", "week_parity": "", "run_after": ""}
    if freq in ("Biweekly", "Monthly", "Sequence") and not brainiac_only():
        return freq, extra, f"{freq} needs Brainiac execution"
    try:
        if freq == "Monthly":
            extra["month_day"] = parse_month_days(get_col(row, 'Day_of_Month'))
        elif freq == "Biweekly":
            raw_d = get_col(row, 'First_Run_Date')
            d = fix_date(raw_d) if raw_d else ""
            if raw_d and not d:
                raise ValueError(f"First_Run_Date '{raw_d}' is not a date")
            if not d:
                from datetime import date
                d = date.today().isoformat()
            datetime.strptime(d, "%Y-%m-%d")
            extra["week_parity"] = d
        elif freq == "Sequence":
            name2 = get_col(row, 'File_Name_2')
            if not name2:
                raise ValueError("File_Name_2 is required for Sequence")
            if not name2.lower().endswith(".sas"):
                name2 += ".sas"
            path2 = get_col(row, 'File_Path_2') or get_col(row, 'File_Path')
            extra["run_after"] = to_linux(path2.strip().strip('"')).rstrip("/") + "/" + name2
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
        ["  Frequency     -- Daily, Weekly, Biweekly, Monthly or Sequence (see below)"],
        [""],
        ["OPTIONAL COLUMNS:"],
        ["  Days_of_Week  -- Comma-separated days (e.g., Mon, Wed, Fri)"],
        ["                   REQUIRED when Frequency = Weekly"],
        ["                   Ignored when Frequency = Daily"],
        ["  End_Date      -- When scheduling stops (YYYY-MM-DD). Leave blank for no end date."],
        ["  Day_of_Month  -- Monthly only: day(s) of the month, e.g. 5 or 1, 15"],
        ["  First_Run_Date -- Biweekly only: date of the first run (blank = today)."],
        ["                   It then runs every 14 days on that weekday."],
        ["  File_Path_2   -- Sequence only: folder of the 2nd program (blank = File_Path)"],
        ["  File_Name_2   -- Sequence only: the 2nd program, run after the 1st succeeds"],
        [""],
        ["FREQUENCY OPTIONS:"],
        ["  Daily   -- Runs automatically Monday to Friday at the specified Start_Time."],
        ["             No Days_of_Week needed (it is ignored for Daily)."],
        ["  Weekly  -- Runs only on the specific days listed in the Days_of_Week column."],
        ["             You MUST specify Days_of_Week (e.g., Mon, Wed, Fri)."],
        ["             Valid day names: Mon, Tue, Wed, Thu, Fri, Sat, Sun"],
        ["  Biweekly -- Every other week: on First_Run_Date, then every 14 days"],
        ["             (e.g. Fri 25-Dec, Fri 08-Jan, Fri 22-Jan). Days_of_Week ignored."],
        ["  Monthly -- On Day_of_Month each month at Start_Time (Days_of_Week ignored)."],
        ["             Months without that day (e.g. 31) are skipped."],
        ["  Sequence -- Program 1 (File_Path/File_Name) runs at Start_Time on Days_of_Week"],
        ["             (blank = Mon-Fri); program 2 (File_Path_2/File_Name_2) starts right"],
        ["             after it, ONLY if program 1 finished without errors (exit 0)."],
        [""],
        ["  In the Schedule sheet, pick Frequency from the drop-down. The columns that"],
        ["  frequency needs turn yellow; columns it does not use turn grey."],
        ["  Hover over a column header for help. See the Examples sheet for one row"],
        ["  of each frequency."],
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
               'Frequency', 'Days_of_Week', 'End_Date',
               'Day_of_Month', 'First_Run_Date', 'File_Path_2', 'File_Name_2']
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
                s.get("month_day", ""),
                _next_biweekly(s),
                *_second_parts(s),
            ])

    widths = [15, 60, 30, 12, 14, 20, 15, 14, 16, 60, 30]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    _add_sheet_helpers(ws, len(data_rows or []))


# Frequencies offered in the Excel drop-down (same as the Add Task form)
TEMPLATE_FREQUENCIES = ["Daily", "Weekly", "Biweekly", "Monthly", "Sequence"]
_TEMPLATE_ROWS = 500          # rows that get the drop-down / checks

# Column letter -> frequencies that need it (highlighted when Frequency matches)
_NEEDED_BY = {"F": ("Weekly", "Sequence"), "H": ("Monthly",), "I": ("Biweekly",),
              "J": ("Sequence",), "K": ("Sequence",)}
_COLUMN_NOTES = {
    "A": "Study name, e.g. GZME.",
    "B": "Folder of the program: Z:\\qa\\... or /lillyce/qa/...",
    "C": "Program file name, e.g. report.sas",
    "D": "Time HH:MM (24-hour) in the time zone selected at the top of the app.",
    "E": "Pick from the list: Daily, Weekly, Biweekly, Monthly, Sequence.",
    "F": "Weekly / Sequence: days, e.g. Mon, Wed, Fri (Sequence: blank = Mon-Fri).",
    "G": "Optional last date (YYYY-MM-DD).",
    "H": "Monthly only: day(s) of month, e.g. 5 or 1, 15.",
    "I": "Biweekly only: date of the first run (YYYY-MM-DD). Then every 14 days.",
    "J": "Sequence only: folder of program 2 (blank = same as File_Path).",
    "K": "Sequence only: program 2, runs only if program 1 succeeds.",
}


def _add_sheet_helpers(ws, filled_rows):
    """Frequency drop-down, input checks, header notes, and highlighting of
    the columns the chosen Frequency needs."""
    from openpyxl.comments import Comment
    from openpyxl.formatting.rule import FormulaRule
    from openpyxl.styles import Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    last = max(_TEMPLATE_ROWS, filled_rows + 1)
    header_fill = PatternFill("solid", fgColor="C00000")
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill
        note = _COLUMN_NOTES.get(cell.column_letter)
        if note:
            cell.comment = Comment(note, "Recurring Scheduler", width=320, height=70)
    ws.freeze_panes = "A2"

    freq = DataValidation(type="list", formula1='"' + ",".join(TEMPLATE_FREQUENCIES) + '"',
                          allow_blank=True, showDropDown=False)
    freq.error, freq.errorTitle = "Pick a Frequency from the list.", "Frequency"
    freq.prompt, freq.promptTitle = ("Daily, Weekly, Biweekly, Monthly or Sequence. The coloured "
                                     "columns are the extra details it needs."), "Frequency"
    freq.showErrorMessage = freq.showInputMessage = True
    freq.add(f"E2:E{last}")
    ws.add_data_validation(freq)

    time_ok = DataValidation(type="custom", allow_blank=True,
                             formula1='OR(ISNUMBER(D2),ISNUMBER(TIMEVALUE(D2)))')
    time_ok.error, time_ok.errorTitle = "Enter a time like 09:30 (24-hour).", "Start_Time"
    time_ok.showErrorMessage = True
    time_ok.add(f"D2:D{last}")
    ws.add_data_validation(time_ok)

    mday = DataValidation(type="custom", allow_blank=True,
                          formula1='AND(LEN(H2)>0,ISERROR(SEARCH(".",H2)))')
    mday.error, mday.errorTitle = "Day(s) of month 1-31, e.g. 5 or 1, 15.", "Day_of_Month"
    mday.showErrorMessage = True
    mday.add(f"H2:H{last}")
    ws.add_data_validation(mday)

    for col in ("G", "I"):
        dv = DataValidation(type="date", operator="greaterThan", formula1="DATE(2000,1,1)",
                            allow_blank=True)
        dv.error, dv.errorTitle = "Enter a date (YYYY-MM-DD).", "Date"
        dv.showErrorMessage = True
        dv.add(f"{col}2:{col}{last}")
        ws.add_data_validation(dv)
        for r in range(2, last + 1):
            ws[f"{col}{r}"].number_format = "yyyy-mm-dd"
    for r in range(2, last + 1):
        ws[f"D{r}"].number_format = "hh:mm"


    need = PatternFill("solid", fgColor="FFF2CC")       # light yellow: fill this in
    off = PatternFill("solid", fgColor="EDEDED")        # grey: not used by this frequency
    for col, freqs in _NEEDED_BY.items():
        rng = f"{col}2:{col}{last}"
        cond = ",".join(f'$E2="{f}"' for f in freqs)
        ws.conditional_formatting.add(rng, FormulaRule(formula=[f"OR({cond})"], fill=need))
        ws.conditional_formatting.add(
            rng, FormulaRule(formula=[f'AND($E2<>"",NOT(OR({cond})))'], fill=off))


def _next_biweekly(s):
    """Next run date of a Biweekly schedule (a valid First_Run_Date on re-upload)."""
    if s.get("freq") != "Biweekly":
        return ""
    from datetime import date, timedelta
    from core.brainiac_cron import biweekly_start
    try:
        d = biweekly_start(s.get("week_parity"))
    except ValueError:
        return ""
    while d < date.today():
        d += timedelta(days=14)
    return d.isoformat()


def _second_parts(s):
    p = s.get("run_after") or ""
    if not p or s.get("freq") != "Sequence":
        return ["", ""]
    return [p.rsplit("/", 1)[0], p.rsplit("/", 1)[-1]]


_EX = "/lillyce/qa/ly0000000/x1x_mc_abcd/diva/programs/example"
_EXAMPLE_ROWS = [
    {"study": "ABCD", "path": _EX, "file": "daily_check.sas", "time": "09:00", "freq": "Daily"},
    {"study": "ABCD", "path": _EX, "file": "weekly_report.sas", "time": "10:30", "freq": "Weekly",
     "days": "Mon, Thu"},
    {"study": "ABCD", "path": _EX, "file": "missing_visit.sas", "time": "14:00", "freq": "Biweekly",
     "week_parity": "2026-12-25"},
    {"study": "ABCD", "path": _EX, "file": "missing_visit.sas", "time": "10:30", "freq": "Sequence",
     "days": "Mon", "run_after": _EX + "/cpt/CPT_Veeva_driver.sas"},
    {"study": "ABCD", "path": _EX, "file": "monthly_summary.sas", "time": "14:00", "freq": "Monthly",
     "month_day": "5"},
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
                        'Frequency', 'Days_of_Week', 'End_Date', 'Time_Zone', 'Active',
                        'Day_of_Month', 'First_Run_Date', 'Second_Program']
_ADMIN_BACKUP_KEYS = ['username', 'study', 'path', 'file', 'time',
                      'freq', 'days', 'end_date', 'tz', 'active',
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

    widths = [12, 15, 60, 30, 12, 12, 20, 15, 26, 8, 14, 16, 70]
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
