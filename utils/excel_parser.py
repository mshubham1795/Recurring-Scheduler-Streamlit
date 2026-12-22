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
        sheet_name = wb.sheetnames[-1]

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
    required = ['Study_Name', 'File_Path', 'File_Name', 'Start_Time', 'Frequency']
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

        job = {
            "id": f"j{i}_{int(time.time() * 1000)}",
            "study": get_col(row, 'Study_Name'),
            "path": path,
            "file": file_name,
            "time": st or "",
            "freq": get_col(row, 'Frequency') or "Daily",
            "days": get_col(row, 'Days_of_Week') or "",
            "endDate": ed or "",
            "priority": get_col(row, 'Priority') or "Medium",
            "selected": False,
            "timeWarn": not validate_time(st) if st else True,
            "spaceWarn": not validate_path_no_spaces(path, file_name),
            "expiredWarn": not validate_end_date_not_expired(ed) if ed else False,
        }
        jobs.append(job)

    return jobs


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
        ["  Frequency     -- Daily or Weekly (see details below)"],
        [""],
        ["OPTIONAL COLUMNS:"],
        ["  Days_of_Week  -- Comma-separated days (e.g., Mon, Wed, Fri)"],
        ["                   REQUIRED when Frequency = Weekly"],
        ["                   Ignored when Frequency = Daily"],
        ["  End_Date      -- When scheduling stops (YYYY-MM-DD). Leave blank for no end date."],
        ["  Priority      -- High | Medium | Low (default: Medium)"],
        [""],
        ["FREQUENCY OPTIONS:"],
        ["  Daily   -- Runs automatically Monday to Friday at the specified Start_Time."],
        ["             No Days_of_Week needed (it is ignored for Daily)."],
        ["  Weekly  -- Runs only on the specific days listed in the Days_of_Week column."],
        ["             You MUST specify Days_of_Week (e.g., Mon, Wed, Fri)."],
        ["             Valid day names: Mon, Tue, Wed, Thu, Fri, Sat, Sun"],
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
               'Frequency', 'Days_of_Week', 'End_Date', 'Priority']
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
            ])

    widths = [15, 60, 30, 12, 12, 20, 15, 10]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w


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
                        'Frequency', 'Days_of_Week', 'End_Date', 'Priority', 'Time_Zone', 'Active']
_ADMIN_BACKUP_KEYS = ['username', 'study', 'path', 'file', 'time',
                      'freq', 'days', 'end_date', 'priority', 'tz', 'active']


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
        values[-1] = "Yes" if r.get("active") else "No"
        ws.append(values)

    widths = [12, 15, 60, 30, 12, 12, 20, 15, 10, 26, 8]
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
    missing = [h for h in ADMIN_BACKUP_HEADERS[:5] if h.lower() not in headers]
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
