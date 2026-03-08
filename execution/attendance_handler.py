"""
attendance_handler.py — Per-employee daily attendance tracking

Each employee gets their own Excel file:
    documents/hr/attendance/EMP-XXXX.xlsx

Sheet layout:
    Row 1:  Employee info header (merged A1:D1)
    Row 2:  Column headers — Date | Check-In | Check-Out | Hours
    Row 3+: Data rows

Egypt time: UTC+2 (Africa/Cairo, no DST).

Public API:
    record_checkin(employee_id, name, department)       -> tuple[bool, tuple|str]
    record_checkout(employee_id)                        -> tuple[bool, tuple|str]
    ensure_employee_file(employee_id, name, department) -> Path
    sync_attendance_files(employee_registry: dict)      -> tuple[int, int]
    get_daily_report(date: str | None)                  -> dict
"""

import logging
from datetime import datetime, timezone, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent

ATTENDANCE_DIR = PROJECT_ROOT / "documents" / "hr" / "attendance"
CAIRO_TZ = timezone(timedelta(hours=2))  # Egypt: UTC+2, no DST

HEADERS = ["Date", "Check-In", "Check-Out", "Hours", "Check-In Location", "Check-Out Location", "Location Updates"]

logger = logging.getLogger(__name__)


def _now_cairo() -> datetime:
    return datetime.now(CAIRO_TZ)


def _employee_path(employee_id: str) -> Path:
    return ATTENDANCE_DIR / f"{employee_id.strip().upper()}.xlsx"


def _load_or_create_workbook(employee_id: str, name: str = "", department: str = ""):
    """Load an existing employee workbook or create a fresh one."""
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill, Border, Side

    path = _employee_path(employee_id)

    if path.exists():
        wb = openpyxl.load_workbook(path)
        ws = wb.active
        return wb, ws, path

    # ── Create new workbook ──────────────────────────────────────────────────
    ATTENDANCE_DIR.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Attendance"

    # Row 1: merged employee info — dark-blue banner
    ws.merge_cells("A1:G1")
    info_cell = ws["A1"]
    info_cell.value = (
        f"Name: {name}   |   Employee ID: {employee_id.strip().upper()}"
        f"   |   Department: {department}"
    )
    info_cell.font      = Font(bold=True, size=12, color="FFFFFF")
    info_cell.fill      = PatternFill("solid", fgColor="1F3864")
    info_cell.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 32

    # Row 2: column headers — medium-blue with borders
    _thin  = Side(style="thin")
    _med   = Side(style="medium")
    hdr_border = Border(left=_thin, right=_thin, top=_thin, bottom=_med)
    for col, header in enumerate(HEADERS, start=1):
        cell = ws.cell(row=2, column=col, value=header)
        cell.font      = Font(bold=True, size=10, color="FFFFFF")
        cell.fill      = PatternFill("solid", fgColor="2E75B6")
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border    = hdr_border
    ws.row_dimensions[2].height = 22

    ws.freeze_panes = "A3"
    _set_column_widths(ws)
    wb.save(path)
    logger.info(f"Created attendance file: {path.name}")
    return wb, ws, path


def _row_border():
    """Thin border on all four sides for a data cell."""
    from openpyxl.styles import Border, Side
    s = Side(style="thin")
    return Border(left=s, right=s, top=s, bottom=s)


def _row_fill(row_number: int):
    """Alternating fill: white for odd rows, light-blue for even rows."""
    from openpyxl.styles import PatternFill
    color = "DEEAF1" if row_number % 2 == 0 else "FFFFFF"
    return PatternFill("solid", fgColor=color)


def _set_column_widths(ws) -> None:
    ws.column_dimensions["A"].width = 14  # Date
    ws.column_dimensions["B"].width = 12  # Check-In
    ws.column_dimensions["C"].width = 12  # Check-Out
    ws.column_dimensions["D"].width = 8   # Hours
    ws.column_dimensions["E"].width = 40  # Check-In Location
    ws.column_dimensions["F"].width = 40  # Check-Out Location
    ws.column_dimensions["G"].width = 60  # Location Updates


def record_checkin(
    employee_id: str,
    name: str,
    department: str,
    location: dict | None = None,
) -> tuple[bool, tuple | str]:
    """
    Record a check-in for the given employee.

    Args:
        location: optional dict with {"latitude": float, "longitude": float}

    Returns:
        (True,  time_str)                       on success
        (False, ("ALREADY_CHECKED_IN", time))   if already checked in today
    """
    from openpyxl.styles import Alignment

    now = _now_cairo()
    today = now.strftime("%Y-%m-%d")
    time_str = now.strftime("%H:%M")
    emp_id = employee_id.strip().upper()

    wb, ws, path = _load_or_create_workbook(emp_id, name, department)

    # Data rows start at row 3; check for an existing entry today
    for row in ws.iter_rows(min_row=3, values_only=True):
        if row[0] is None:
            continue
        if str(row[0]) == today:
            existing_time = row[1] or "unknown"
            return False, ("ALREADY_CHECKED_IN", existing_time)

    # Append new row
    center = Alignment(horizontal="center")
    new_row = ws.max_row + 1
    border = _row_border()
    fill   = _row_fill(new_row)

    def _write(col, value, align=center):
        c = ws.cell(row=new_row, column=col, value=value)
        c.alignment = align
        c.border    = border
        c.fill      = fill

    _write(1, today)
    _write(2, time_str)
    # Columns 3 (Check-Out) and 4 (Hours) filled on check-out
    # Pre-apply border/fill to those empty cells too so the row looks uniform
    for col in (3, 4, 6, 7):
        _write(col, None)
    if location:
        lat, lon = location["latitude"], location["longitude"]
        maps_url = f"https://maps.google.com/?q={lat},{lon}"
        _write(5, maps_url)
    else:
        _write(5, None)

    wb.save(path)
    logger.info(f"Check-in recorded: {emp_id} at {time_str} on {today}")
    return True, time_str


def record_checkout(
    employee_id: str,
    location: dict | None = None,
) -> tuple[bool, tuple | str]:
    """
    Record a check-out for the given employee for today.

    Args:
        location: optional dict with {"latitude": float, "longitude": float}

    Returns:
        (True,  (checkout_time, hours))          on success
        (False, ("ALREADY_CHECKED_OUT", time))   if already checked out
        (False, ("NOT_CHECKED_IN", ""))          if no check-in found today
    """
    from openpyxl.styles import Alignment

    now = _now_cairo()
    today = now.strftime("%Y-%m-%d")
    time_str = now.strftime("%H:%M")
    emp_id = employee_id.strip().upper()

    path = _employee_path(emp_id)
    if not path.exists():
        return False, ("NOT_CHECKED_IN", "")

    import openpyxl
    wb = openpyxl.load_workbook(path)
    ws = wb.active

    already_out_time = None

    for row in ws.iter_rows(min_row=3):
        date_val = row[0].value
        if date_val is None:
            continue
        if str(date_val) != today:
            continue

        checkout_val = row[2].value
        if checkout_val:
            already_out_time = str(checkout_val)
            continue

        # Found an open check-in for today — record check-out
        row_num     = row[0].row
        center      = Alignment(horizontal="center")
        border      = _row_border()
        fill        = _row_fill(row_num)
        checkin_str = str(row[1].value) if row[1].value else "00:00"

        row[2].value     = time_str
        row[2].alignment = center
        row[2].border    = border
        row[2].fill      = fill

        hours = None
        try:
            fmt = "%H:%M"
            ci = datetime.strptime(checkin_str, fmt)
            co = datetime.strptime(time_str, fmt)
            diff_seconds = (co - ci).total_seconds()
            if diff_seconds < 0:
                diff_seconds += 86400  # crossed midnight
            hours = round(diff_seconds / 3600, 2)
            row[3].value     = hours
            row[3].alignment = center
            row[3].border    = border
            row[3].fill      = fill
        except Exception:
            pass

        if location:
            lat, lon = location["latitude"], location["longitude"]
            maps_url = f"https://maps.google.com/?q={lat},{lon}"
            row[5].value     = maps_url
            row[5].alignment = center
            row[5].border    = border
            row[5].fill      = fill

        wb.save(path)
        logger.info(f"Check-out recorded: {emp_id} at {time_str} on {today}")
        return True, (time_str, hours)

    if already_out_time:
        return False, ("ALREADY_CHECKED_OUT", already_out_time)

    return False, ("NOT_CHECKED_IN", "")


def record_location_update(
    employee_id: str,
    location: dict,
) -> tuple[bool, str]:
    """
    Append an intermediate location update to today's open check-in row.

    Args:
        location: dict with {"latitude": float, "longitude": float}

    Returns:
        (True,  time_str)          on success
        (False, "NOT_CHECKED_IN")  if no open check-in found for today
    """
    from openpyxl.styles import Alignment

    now = _now_cairo()
    today = now.strftime("%Y-%m-%d")
    time_str = now.strftime("%H:%M")
    emp_id = employee_id.strip().upper()

    path = _employee_path(emp_id)
    if not path.exists():
        return False, "NOT_CHECKED_IN"

    import openpyxl
    wb = openpyxl.load_workbook(path)
    ws = wb.active

    lat, lon = location["latitude"], location["longitude"]
    maps_url = f"https://maps.google.com/?q={lat},{lon}"
    new_entry = f"{time_str} - {maps_url}"

    for row_idx, row in enumerate(ws.iter_rows(min_row=3), start=3):
        date_val = row[0].value
        if date_val is None:
            continue
        if str(date_val) != today:
            continue
        if not row[1].value:  # no check-in on this row
            break

        if row[2].value:  # already checked out
            return False, ("ALREADY_CHECKED_OUT", str(row[2].value))

        # Append to column G (7)
        loc_cell = ws.cell(row=row_idx, column=7)
        current = loc_cell.value or ""
        loc_cell.value     = (current + "\n" + new_entry).strip() if current else new_entry
        loc_cell.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)
        loc_cell.border    = _row_border()
        loc_cell.fill      = _row_fill(row_idx)

        wb.save(path)
        logger.info(f"Location update recorded: {emp_id} at {time_str} on {today}")
        return True, time_str

    return False, ("NOT_CHECKED_IN", "")


def ensure_employee_file(employee_id: str, name: str, department: str) -> Path:
    """Create the attendance file for an employee if it does not already exist."""
    emp_id = employee_id.strip().upper()
    path = _employee_path(emp_id)
    if not path.exists():
        _load_or_create_workbook(emp_id, name, department)
    return path


def sync_attendance_files(employee_registry: dict) -> tuple[int, int]:
    """
    Sync attendance Excel files with the employee registry.

    - Creates a file for every employee in the registry who lacks one.
    - Removes files whose employee IDs are no longer in the registry.

    Args:
        employee_registry: dict mapping EMP-ID -> {name, department, role}

    Returns:
        (created, removed) counts
    """
    ATTENDANCE_DIR.mkdir(parents=True, exist_ok=True)

    created = 0
    removed = 0

    # Create missing files
    for emp_id, info in employee_registry.items():
        path = _employee_path(emp_id)
        if not path.exists():
            name = info.get("name", "Unknown")
            department = info.get("department", "Unknown")
            ensure_employee_file(emp_id, name, department)
            created += 1

    # Remove orphaned files
    registry_ids = {k.strip().upper() for k in employee_registry.keys()}
    for xlsx_file in ATTENDANCE_DIR.glob("*.xlsx"):
        if xlsx_file.stem.upper() not in registry_ids:
            xlsx_file.unlink()
            logger.info(f"Removed attendance file for departed employee: {xlsx_file.name}")
            removed += 1

    return created, removed


def get_daily_report(date: str | None = None) -> dict:
    """
    Scan all per-employee attendance files for the given date (default: today Cairo time).

    Returns:
        {
            "date":              str,           # "2024-02-20"
            "generated_at":      str,           # "14:30"
            "checked_in_and_out": [             # completed the day
                {"emp_id", "name", "department", "check_in", "check_out", "hours"},
                ...
            ],
            "still_in": [                       # checked in, not yet out
                {"emp_id", "name", "department", "check_in"},
                ...
            ],
            "not_checked_in": [                 # no entry today
                {"emp_id", "name", "department"},
                ...
            ],
            "total_employees": int,
        }
    """
    import openpyxl

    target = date or _now_cairo().strftime("%Y-%m-%d")
    now_str = _now_cairo().strftime("%H:%M")

    checked_in_and_out = []
    still_in = []
    not_checked_in = []
    total = 0

    if not ATTENDANCE_DIR.exists():
        return {
            "date": target,
            "generated_at": now_str,
            "checked_in_and_out": [],
            "still_in": [],
            "not_checked_in": [],
            "total_employees": 0,
        }

    for xlsx_file in sorted(ATTENDANCE_DIR.glob("*.xlsx")):
        emp_id = xlsx_file.stem.upper()
        total += 1

        try:
            wb = openpyxl.load_workbook(xlsx_file, read_only=True, data_only=True)
            ws = wb.active

            # Parse employee info from row 1 header
            # Format: "Name: X   |   Employee ID: Y   |   Department: Z"
            name = emp_id
            department = ""
            header_val = ws.cell(row=1, column=1).value or ""
            parts = [p.strip() for p in str(header_val).split("   |   ")]
            for part in parts:
                if part.startswith("Name:"):
                    name = part[len("Name:"):].strip()
                elif part.startswith("Department:"):
                    department = part[len("Department:"):].strip()

            # Find today's row (data starts at row 3)
            found_today = False
            for row in ws.iter_rows(min_row=3, values_only=True):
                if row[0] is None:
                    continue
                if str(row[0]) != target:
                    continue

                found_today = True
                check_in = str(row[1]) if row[1] else ""
                check_out = str(row[2]) if row[2] else ""
                hours = row[3]

                if check_in and check_out:
                    checked_in_and_out.append({
                        "emp_id": emp_id,
                        "name": name,
                        "department": department,
                        "check_in": check_in,
                        "check_out": check_out,
                        "hours": hours,
                    })
                elif check_in:
                    still_in.append({
                        "emp_id": emp_id,
                        "name": name,
                        "department": department,
                        "check_in": check_in,
                    })
                break  # only one row per day per employee

            if not found_today:
                not_checked_in.append({
                    "emp_id": emp_id,
                    "name": name,
                    "department": department,
                })

            wb.close()
        except Exception as e:
            logger.warning(f"Could not read attendance file {xlsx_file.name}: {e}")
            not_checked_in.append({"emp_id": emp_id, "name": emp_id, "department": ""})

    # Sort alphabetically by name
    checked_in_and_out.sort(key=lambda x: x["name"])
    still_in.sort(key=lambda x: x["name"])
    not_checked_in.sort(key=lambda x: x["name"])

    return {
        "date": target,
        "generated_at": now_str,
        "checked_in_and_out": checked_in_and_out,
        "still_in": still_in,
        "not_checked_in": not_checked_in,
        "total_employees": total,
    }
