"""
leave_handler.py — Excel leave lookup, pending request management, and Management email notifications

Public API:
    get_employee_data(employee_id)                              -> dict | None
    save_pending_request(employee_data, telegram_id, start, end, days) -> str  (request_id)
    get_pending_requests()                                      -> list[dict]
    approve_request(request_id)                                 -> dict | None
    reject_request(request_id, reason)                          -> dict | None
    update_excel_leaves_taken(employee_id, extra_days)          -> bool
    send_leave_request_email(employee_data, start, end, days, request_id) -> bool
"""

import os
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).parent.parent
load_dotenv(PROJECT_ROOT / ".env")

EXCEL_PATH        = PROJECT_ROOT / "documents" / "general" / "Employees_Database.xlsx"
PENDING_FILE      = PROJECT_ROOT / "execution" / "pending_requests.json"
MANAGEMENT_EMAIL  = os.getenv("MANAGEMENT_EMAIL", "")
SENDER_EMAIL      = os.getenv("SENDER_EMAIL", "")
SENDGRID_API_KEY  = os.getenv("SENDGRID_API_KEY", "")

logger = logging.getLogger(__name__)


# ── Excel helpers ─────────────────────────────────────────────────────────────

def get_employee_data(employee_id: str) -> dict | None:
    """
    Look up an employee by ID in the Excel tracker.
    Returns a dict or None if not found.
    """
    import openpyxl

    try:
        wb = openpyxl.load_workbook(EXCEL_PATH, data_only=True)
    except FileNotFoundError:
        logger.error(f"Excel file not found: {EXCEL_PATH}")
        return None

    ws = wb.active
    normalised_id = employee_id.strip().upper()

    for row in ws.iter_rows(min_row=5, values_only=True):
        cell_id = row[0]
        if cell_id is None:
            continue
        if str(cell_id).strip().upper() == normalised_id:
            annual = row[3] if row[3] is not None else 21
            taken  = row[4] if row[4] is not None else 0
            remaining_raw = row[5]
            remaining = remaining_raw if isinstance(remaining_raw, (int, float)) else (annual - taken)

            status_raw = row[6]
            if isinstance(status_raw, str) and status_raw:
                status = status_raw
            else:
                if remaining == 0:
                    status = "Fully Used"
                elif remaining < 5:
                    status = "Low Balance"
                else:
                    status = "Available"

            return {
                "employee_id": str(cell_id).strip(),
                "name": str(row[1]).strip() if row[1] else "Unknown",
                "department": str(row[2]).strip() if row[2] else "Unknown",
                "annual_leave": int(annual),
                "leaves_taken": int(taken),
                "leaves_remaining": int(remaining),
                "status": status,
            }

    return None


def update_excel_leaves_taken(employee_id: str, extra_days: int) -> bool:
    """
    Add extra_days to the Leaves Taken column for the given employee in the Excel file.
    Returns True on success.
    """
    import openpyxl

    try:
        # Load without data_only so formulas in other columns are preserved
        wb = openpyxl.load_workbook(EXCEL_PATH)
    except FileNotFoundError:
        logger.error(f"Excel file not found: {EXCEL_PATH}")
        return False

    ws = wb.active
    normalised_id = employee_id.strip().upper()

    for row in ws.iter_rows(min_row=5):
        cell_id = row[0].value
        if cell_id is None:
            continue
        if str(cell_id).strip().upper() == normalised_id:
            taken_cell = row[4]  # Column E (0-indexed: index 4)
            current = taken_cell.value if isinstance(taken_cell.value, (int, float)) else 0
            taken_cell.value = int(current) + extra_days
            wb.save(EXCEL_PATH)
            logger.info(f"Updated Excel: {employee_id} leaves_taken {current} → {current + extra_days}")
            return True

    logger.error(f"Employee {employee_id} not found in Excel for update.")
    return False


def add_employee_to_excel(
    employee_id: str,
    name: str,
    department: str,
    annual_leave: int = 21,
) -> bool:
    """
    Append a new employee row to the Excel file.
    Returns True on success, False if the ID already exists or on error.
    """
    import openpyxl

    try:
        wb = openpyxl.load_workbook(EXCEL_PATH)
    except FileNotFoundError:
        logger.error(f"Excel file not found: {EXCEL_PATH}")
        return False

    ws = wb.active
    normalised_id = employee_id.strip().upper()

    import re
    _emp_id_pattern = re.compile(r'^EMP-\d+$', re.IGNORECASE)

    last_emp_row = 4  # default: right after header rows
    for row in ws.iter_rows(min_row=5):
        cell_val = row[0].value
        if cell_val is None:
            continue
        cell_str = str(cell_val).strip().upper()
        if cell_str == normalised_id:
            logger.error(f"Employee {normalised_id} already exists in Excel.")
            return False
        if _emp_id_pattern.match(cell_str):
            last_emp_row = row[0].row

    next_row = last_emp_row + 1

    # Shift rows below down by 1 to make room (handles summary block being below)
    if next_row <= ws.max_row:
        ws.insert_rows(next_row)
    from openpyxl.styles import Alignment
    center = Alignment(horizontal="center")

    r = next_row
    ws.cell(row=r, column=1, value=normalised_id).alignment = center
    ws.cell(row=r, column=2, value=name).alignment = center
    ws.cell(row=r, column=3, value=department).alignment = center
    ws.cell(row=r, column=4, value=annual_leave).alignment = center
    ws.cell(row=r, column=5, value=0).alignment = center
    ws.cell(row=r, column=6, value=f"=D{r}-E{r}").alignment = center
    ws.cell(row=r, column=7, value=f'=IF(F{r}=0,"Fully Used",IF(F{r}<5,"Low Balance","Available"))').alignment = center

    wb.save(EXCEL_PATH)
    logger.info(f"Added employee {normalised_id} ({name}, {department}) to Excel.")
    return True


def remove_employee_from_excel(employee_id: str) -> bool:
    """
    Remove an employee row from the Excel file by ID.
    Returns True on success, False if not found or on error.
    """
    import openpyxl

    try:
        wb = openpyxl.load_workbook(EXCEL_PATH)
    except FileNotFoundError:
        logger.error(f"Excel file not found: {EXCEL_PATH}")
        return False

    ws = wb.active
    normalised_id = employee_id.strip().upper()

    for row in ws.iter_rows(min_row=5):
        cell_val = row[0].value
        if cell_val is None:
            continue
        if str(cell_val).strip().upper() == normalised_id:
            ws.delete_rows(row[0].row)
            wb.save(EXCEL_PATH)
            logger.info(f"Removed employee {normalised_id} from Excel.")
            return True

    logger.error(f"Employee {normalised_id} not found in Excel.")
    return False


# ── Pending request store ─────────────────────────────────────────────────────

def _load_pending() -> dict:
    if not PENDING_FILE.exists():
        return {"requests": [], "next_id": 1}
    with open(PENDING_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def _save_pending(data: dict) -> None:
    tmp = PENDING_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    tmp.replace(PENDING_FILE)


def save_pending_request(
    employee_data: dict,
    telegram_id: str,
    start_date: str,
    end_date: str,
    days: int,
) -> str:
    """Save a new pending leave request. Returns the request_id string."""
    data = _load_pending()
    req_id = str(data["next_id"])
    data["next_id"] += 1
    data["requests"].append({
        "id": req_id,
        "employee_id": employee_data["employee_id"],
        "employee_name": employee_data["name"],
        "department": employee_data["department"],
        "telegram_id": telegram_id,
        "start_date": start_date,
        "end_date": end_date,
        "days": days,
        "status": "pending",
        "submitted_at": datetime.now(timezone.utc).isoformat(),
    })
    _save_pending(data)
    return req_id


def get_pending_requests() -> list:
    """Return all requests with status == 'pending'."""
    data = _load_pending()
    return [r for r in data["requests"] if r["status"] == "pending"]


def approve_request(request_id: str) -> dict | None:
    """
    Mark a request as approved. Returns the request dict or None if not found.
    Does NOT update the Excel sheet — caller is responsible for that.
    """
    data = _load_pending()
    for req in data["requests"]:
        if req["id"] == request_id and req["status"] == "pending":
            req["status"] = "approved"
            req["resolved_at"] = datetime.now(timezone.utc).isoformat()
            _save_pending(data)
            return req
    return None


def reject_request(request_id: str, reason: str = "") -> dict | None:
    """
    Mark a request as rejected. Returns the request dict or None if not found.
    """
    data = _load_pending()
    for req in data["requests"]:
        if req["id"] == request_id and req["status"] == "pending":
            req["status"] = "rejected"
            req["reject_reason"] = reason
            req["resolved_at"] = datetime.now(timezone.utc).isoformat()
            _save_pending(data)
            return req
    return None


# ── Email ─────────────────────────────────────────────────────────────────────

def send_leave_request_email(
    employee_data: dict,
    start_date: str,
    end_date: str,
    days: int,
    request_id: str,
) -> bool:
    """
    Send a leave request notification email to Management via SendGrid.
    Returns True on success.
    """
    if not all([SENDGRID_API_KEY, SENDER_EMAIL, MANAGEMENT_EMAIL]):
        logger.error("Email not configured. Set SENDGRID_API_KEY, SENDER_EMAIL, MANAGEMENT_EMAIL in .env")
        return False

    subject = (
        f"Leave Request #{request_id} \u2013 "
        f"{employee_data['name']} ({employee_data['employee_id']})"
    )

    body = (
        f"Employee Leave Request  [Request ID: #{request_id}]\n"
        f"{'=' * 45}\n\n"
        f"Name:        {employee_data['name']}\n"
        f"Employee ID: {employee_data['employee_id']}\n"
        f"Department:  {employee_data['department']}\n\n"
        f"Requested Leave:\n"
        f"  From:  {start_date}\n"
        f"  To:    {end_date}\n"
        f"  Days:  {days}\n\n"
        f"Current Leave Balance:\n"
        f"  Annual entitlement:  {employee_data['annual_leave']} days\n"
        f"  Taken so far:        {employee_data['leaves_taken']} days\n"
        f"  Remaining:           {employee_data['leaves_remaining']} days\n"
        f"  Status:              {employee_data['status']}\n\n"
        f"{'=' * 45}\n"
        f"To approve: open the Management Policy Bot in Telegram and send:\n"
        f"  /approve {request_id}\n\n"
        f"To reject:\n"
        f"  /reject {request_id} <reason>\n\n"
        f"This request was submitted via the Management Policy Chatbot.\n"
    )

    try:
        from sendgrid import SendGridAPIClient
        from sendgrid.helpers.mail import Mail

        message = Mail(
            from_email=SENDER_EMAIL,
            to_emails=MANAGEMENT_EMAIL,
            subject=subject,
            plain_text_content=body,
        )
        sg = SendGridAPIClient(SENDGRID_API_KEY)
        response = sg.send(message)

        if response.status_code in (200, 202):
            logger.info(
                f"Leave request email sent: #{request_id} for {employee_data['employee_id']} "
                f"to {MANAGEMENT_EMAIL}"
            )
            return True
        else:
            logger.error(f"SendGrid returned status {response.status_code}: {response.body}")
            return False

    except Exception as e:
        logger.error(f"Failed to send email via SendGrid: {e}")
        return False
