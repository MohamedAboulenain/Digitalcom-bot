"""
workorder_handler.py — Work order photo submission and client management

Public API:
    get_all_clients()                                          -> list[dict]
    fuzzy_match_clients(name_input, limit=3)                   -> list[dict]
    save_pending_workorder(employee_data, client, telegram_id, image_bytes) -> str
    get_pending_workorder(req_id)                              -> dict | None
    store_workorder(req_id)                                    -> tuple[bool, str]
    dismiss_workorder(req_id)                                  -> bool
    send_workorder_email(employee_data, client, image_bytes, filename, req_id) -> bool
"""

import os
import re
import json
import shutil
import logging
import difflib
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT      = Path(__file__).parent.parent
load_dotenv(PROJECT_ROOT / ".env")

CLIENTS_FILE      = PROJECT_ROOT / "documents" / "Clients" / "clients_database.xlsx"
WORKORDERS_DIR    = PROJECT_ROOT / "documents" / "Clients" / "work_orders"
PENDING_FILE      = PROJECT_ROOT / "execution" / "pending_workorders.json"
MANAGEMENT_EMAIL  = os.getenv("MANAGEMENT_EMAIL", "")
SENDER_EMAIL      = os.getenv("SENDER_EMAIL", "")
SENDGRID_API_KEY  = os.getenv("SENDGRID_API_KEY", "")

logger = logging.getLogger(__name__)


# ── Arabic → Latin transliteration table ─────────────────────────────────────
# Maps each Arabic letter to its closest Latin phonetic equivalent so that
# employees typing Arabic client names are matched against the English name list.

_AR_MAP = {
    'ا': 'a',  'أ': 'a',  'إ': 'a',  'آ': 'a',  'ى': 'a',
    'ب': 'b',
    'ت': 't',  'ة': 't',
    'ث': 'th',
    'ج': 'g',
    'ح': 'h',
    'خ': 'kh',
    'د': 'd',
    'ذ': 'd',
    'ر': 'r',
    'ز': 'z',
    'س': 's',
    'ش': 'sh',
    'ص': 's',
    'ض': 'd',
    'ط': 't',
    'ظ': 'z',
    'ع': 'a',
    'غ': 'gh',
    'ف': 'f',
    'ق': 'k',
    'ك': 'k',
    'ل': 'l',
    'م': 'm',
    'ن': 'n',
    'ه': 'h',
    'و': 'o',
    'ي': 'i',  'ئ': 'y',  'ؤ': 'o',
    'ء': '',
}

# Strip Arabic short vowels (tashkeel) that don't affect the base letters
_TASHKEEL_RE = re.compile(r'[\u064B-\u065F\u0670]')


def _has_arabic(text: str) -> bool:
    return any('\u0600' <= ch <= '\u06FF' for ch in text)


def _transliterate(text: str) -> str:
    """Convert Arabic characters to rough Latin equivalents."""
    text = _TASHKEEL_RE.sub('', text)
    return ''.join(_AR_MAP.get(ch, ch) for ch in text)


def _normalize(text: str) -> str:
    """
    Produce a comparison-friendly version of a name:
    - Strip tashkeel
    - Transliterate Arabic → Latin if the string contains Arabic
    - Lowercase, collapse whitespace
    """
    if _has_arabic(text):
        text = _transliterate(text)
    return re.sub(r'\s+', ' ', text).lower().strip()


# ── Excel helpers ─────────────────────────────────────────────────────────────

def get_all_clients() -> list[dict]:
    """
    Read clients_database.xlsx.
    Returns list of dicts with keys:
        row, name, address, maps_url, work_orders_count, work_order_files
    """
    import openpyxl
    try:
        wb = openpyxl.load_workbook(CLIENTS_FILE, data_only=True)
    except FileNotFoundError:
        logger.error(f"Clients file not found: {CLIENTS_FILE}")
        return []

    ws = wb.active
    clients = []
    for row_idx in range(2, ws.max_row + 1):          # row 1 = headers
        name = ws.cell(row=row_idx, column=1).value
        if not name:
            continue
        addr   = ws.cell(row=row_idx, column=2).value or ""
        maps   = ws.cell(row=row_idx, column=3).value or ""
        count  = ws.cell(row=row_idx, column=4).value
        files  = ws.cell(row=row_idx, column=5).value
        clients.append({
            "row":               row_idx,
            "name":              str(name).strip(),
            "address":           str(addr).strip(),
            "maps_url":          str(maps).strip(),
            "work_orders_count": int(count) if count and str(count).isdigit() else 0,
            "work_order_files":  str(files).strip() if files else "",
        })
    return clients


def fuzzy_match_clients(name_input: str, limit: int = 3) -> list[dict]:
    """
    Return up to `limit` clients whose names best match `name_input`.
    Handles both Arabic and English input via transliteration.
    """
    if not name_input.strip():
        return []

    all_clients = get_all_clients()
    norm_input  = _normalize(name_input)

    scored = []
    for client in all_clients:
        norm_name = _normalize(client["name"])
        ratio = difflib.SequenceMatcher(None, norm_input, norm_name).ratio()
        # Extra weight if the input appears as a substring of the client name
        if norm_input in norm_name:
            ratio = max(ratio, 0.75)
        scored.append((ratio, client))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [c for r, c in scored[:limit] if r > 0.30]


def _update_excel_workorders(client_row: int, filename: str) -> None:
    """
    Write the stored filename into column E of the given row and increment
    the work-order count in column D.  Creates the column headers on first use.
    """
    import openpyxl
    try:
        wb = openpyxl.load_workbook(CLIENTS_FILE)
    except FileNotFoundError:
        logger.error(f"Clients file not found: {CLIENTS_FILE}")
        return

    ws = wb.active

    # Ensure column headers exist (D = count, E = file list)
    if not ws.cell(row=1, column=4).value:
        ws.cell(row=1, column=4, value="Work Orders Count")
    if not ws.cell(row=1, column=5).value:
        ws.cell(row=1, column=5, value="Work Order Files")

    count_cell = ws.cell(row=client_row, column=4)
    raw = count_cell.value
    current_count = int(raw) if isinstance(raw, (int, float)) else 0
    count_cell.value = current_count + 1

    files_cell = ws.cell(row=client_row, column=5)
    current_files = str(files_cell.value).strip() if files_cell.value else ""
    files_cell.value = (current_files + ";" + filename).lstrip(";")

    wb.save(CLIENTS_FILE)
    logger.info(f"clients_database.xlsx row {client_row} updated: +{filename}")


# ── Pending workorders store ──────────────────────────────────────────────────

def _load_pending() -> dict:
    if not PENDING_FILE.exists():
        return {}
    with open(PENDING_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def _save_pending(data: dict) -> None:
    tmp = PENDING_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    tmp.replace(PENDING_FILE)


def save_pending_workorder(
    employee_data: dict,
    client: dict,
    telegram_id: str,
    image_bytes: bytes,
) -> str:
    """
    Save image to .tmp/workorders/ and record the request.
    Returns the unique request ID (e.g. "WO-20260226-143022").
    """
    now    = datetime.now(timezone.utc)
    req_id = f"WO-{now.strftime('%Y%m%d-%H%M%S')}"

    tmp_dir = PROJECT_ROOT / ".tmp" / "workorders"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = tmp_dir / f"{req_id}.jpg"
    tmp_path.write_bytes(image_bytes)

    data = _load_pending()
    data[req_id] = {
        "req_id":           req_id,
        "telegram_id":      telegram_id,
        "employee_name":    employee_data.get("name", ""),
        "employee_id":      employee_data.get("employee_id", ""),
        "client_name":      client["name"],
        "client_row":       client["row"],
        "client_address":   client["address"],
        "temp_image_path":  str(tmp_path),
        "timestamp":        now.isoformat(),
        "status":           "pending",
    }
    _save_pending(data)
    logger.info(f"Pending work order {req_id} saved for client {client['name']}")
    return req_id


def get_pending_workorder(req_id: str) -> dict | None:
    return _load_pending().get(req_id)


def get_all_pending_workorders() -> list[dict]:
    """Return all work orders still in 'pending' status, oldest first."""
    data = _load_pending()
    pending = [r for r in data.values() if r.get("status") == "pending"]
    pending.sort(key=lambda r: r.get("timestamp", ""))
    return pending


def store_workorder(req_id: str) -> tuple[bool, str]:
    """
    Move the temp image to the permanent client folder and update the Excel.
    Returns (True, stored_path) on success or (False, error_message).
    """
    data   = _load_pending()
    record = data.get(req_id)
    if record is None:
        return False, "Work order not found."

    tmp_path = Path(record["temp_image_path"])
    if not tmp_path.exists():
        return False, "Temp image file not found."

    safe_name  = re.sub(r'[^\w\s-]', '', record["client_name"]).strip().replace(' ', '_')
    client_dir = WORKORDERS_DIR / safe_name
    client_dir.mkdir(parents=True, exist_ok=True)

    ts       = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"{req_id}_{ts}.jpg"
    dest     = client_dir / filename
    shutil.copy2(tmp_path, dest)
    tmp_path.unlink(missing_ok=True)

    _update_excel_workorders(record["client_row"], filename)

    record["status"]      = "stored"
    record["stored_path"] = str(dest)
    data[req_id]          = record
    _save_pending(data)

    logger.info(f"Work order {req_id} stored at {dest}")
    return True, str(dest)


def dismiss_workorder(req_id: str) -> bool:
    data   = _load_pending()
    record = data.get(req_id)
    if record is None:
        return False

    tmp_path = Path(record.get("temp_image_path", ""))
    if tmp_path.exists():
        tmp_path.unlink(missing_ok=True)

    record["status"] = "dismissed"
    data[req_id]     = record
    _save_pending(data)
    logger.info(f"Work order {req_id} dismissed")
    return True


# ── Email ─────────────────────────────────────────────────────────────────────

def send_workorder_email(
    employee_data: dict,
    client: dict,
    image_bytes: bytes,
    filename: str,
    req_id: str,
) -> bool:
    """
    Send the work order photo to HR via SendGrid.
    The image is attached as image/jpeg.
    Returns True on success.
    """
    if not all([SENDGRID_API_KEY, SENDER_EMAIL, MANAGEMENT_EMAIL]):
        logger.error("Email not configured: set SENDGRID_API_KEY, SENDER_EMAIL, MANAGEMENT_EMAIL in .env")
        return False

    subject = (
        f"Work Order #{req_id} \u2013 "
        f"{client['name']} (submitted by {employee_data.get('name', 'Unknown')})"
    )
    body = (
        f"Work Order Submission  [Reference: {req_id}]\n"
        f"{'=' * 45}\n\n"
        f"Submitted by:\n"
        f"  Name        : {employee_data.get('name', '')}\n"
        f"  Employee ID : {employee_data.get('employee_id', '')}\n\n"
        f"Client:\n"
        f"  Name    : {client['name']}\n"
        f"  Address : {client['address']}\n\n"
        f"{'=' * 45}\n"
        f"The work order photo is attached.\n\n"
        f"To process this work order, open the Management Policy Bot in Telegram\n"
        f"and choose the department button in the notification you received.\n\n"
        f"This submission was made via the Management Policy Chatbot.\n"
    )

    import base64
    from sendgrid import SendGridAPIClient
    from sendgrid.helpers.mail import (
        Mail, Attachment, FileContent, FileName, FileType, Disposition,
    )

    try:
        message = Mail(
            from_email=SENDER_EMAIL,
            to_emails=MANAGEMENT_EMAIL,
            subject=subject,
            plain_text_content=body,
        )
        encoded    = base64.b64encode(image_bytes).decode()
        attachment = Attachment(
            FileContent(encoded),
            FileName(filename),
            FileType("image/jpeg"),
            Disposition("attachment"),
        )
        message.attachment = attachment

        sg       = SendGridAPIClient(SENDGRID_API_KEY)
        response = sg.send(message)

        if response.status_code in (200, 202):
            logger.info(f"Work order email sent: {req_id} → {MANAGEMENT_EMAIL}")
            return True
        else:
            logger.error(f"SendGrid returned {response.status_code}: {response.body}")
            return False

    except Exception as e:
        logger.error(f"Failed to send work order email: {e}")
        return False


def send_client_report_email(client: dict, requester_name: str) -> bool:
    """
    Email a full client history report (work orders + ticket history) to MANAGEMENT_EMAIL.
    Work order JPGs are attached newest-first up to a 20 MB cumulative cap.
    Returns True on success.
    """
    if not all([SENDGRID_API_KEY, SENDER_EMAIL, MANAGEMENT_EMAIL]):
        logger.error("Email not configured: set SENDGRID_API_KEY, SENDER_EMAIL, MANAGEMENT_EMAIL in .env")
        return False

    _MAX_ATTACH_BYTES = 20 * 1024 * 1024  # 20 MB hard cap

    safe_name    = re.sub(r'[^\w\s-]', '', client["name"]).strip().replace(' ', '_')
    client_dir   = WORKORDERS_DIR / safe_name
    history_file = client_dir / "ticket_history.json"

    # Load ticket history
    ticket_history: list = []
    if history_file.exists():
        with open(history_file, "r", encoding="utf-8") as f:
            ticket_history = json.load(f)

    # Collect all stored JPGs, newest-first (filename contains timestamp)
    all_jpgs: list[Path] = sorted(
        client_dir.glob("*.jpg"),
        key=lambda p: p.name,
        reverse=True,
    ) if client_dir.exists() else []

    # Pick images that fit within the size cap
    attached_paths: list[Path] = []
    cumulative = 0
    for p in all_jpgs:
        size = p.stat().st_size
        if cumulative + size > _MAX_ATTACH_BYTES:
            break
        attached_paths.append(p)
        cumulative += size
    skipped = len(all_jpgs) - len(attached_paths)

    subject = f"Client History Report — {client['name']}"
    sep = "=" * 50

    lines = [
        "Client History Report",
        sep,
        f"Client  : {client['name']}",
        f"Address : {client['address']}",
    ]
    if client.get("maps_url"):
        lines.append(f"Maps    : {client['maps_url']}")
    lines.append("")

    # Work orders section
    lines += [
        "Work Orders",
        "-" * 30,
        f"Total submitted : {client.get('work_orders_count', 0)}",
        f"Photos attached : {len(attached_paths)} of {len(all_jpgs)}"
        + (f"  ({skipped} oldest omitted — size limit)" if skipped else ""),
    ]
    if all_jpgs:
        lines.append("Files (newest first):")
        for p in all_jpgs:
            marker = "  [attached]" if p in attached_paths else "  [not attached — size limit]"
            lines.append(f"  - {p.name}{marker}")
    lines.append("")

    # Ticket history section
    lines += ["Ticket History", "-" * 30]
    if not ticket_history:
        lines.append("No ticket history on record.")
    else:
        lines.append(f"Total tickets : {len(ticket_history)}")
        for t in ticket_history:
            lines.append("")
            lines.append(f"[{t['ticket_id']}]")
            lines.append(f"  Type    : {t.get('ticket_type', '').capitalize()}")
            lines.append(f"  Status  : {t.get('status', '')}")
            created = t.get("created_at", "")[:16].replace("T", " ")
            lines.append(f"  Created : {created} UTC  (by {t.get('created_by_name', '')})")
            updated = t.get("updated_at", "")[:16].replace("T", " ")
            lines.append(f"  Updated : {updated} UTC")
            history = t.get("history", [])
            if len(history) > 1:
                lines.append("  Progress:")
                for h in history:
                    lines.append(
                        f"    {h['at'][:16].replace('T', ' ')} UTC  —  {h['status']}  (by {h['by']})"
                    )
    lines += [
        "",
        sep,
        f"Requested by : {requester_name}",
        f"Generated at : {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')} UTC",
        "Sent via Management Policy Chatbot.",
    ]
    body = "\n".join(lines)

    import base64
    from sendgrid import SendGridAPIClient
    from sendgrid.helpers.mail import (
        Mail, Attachment, FileContent, FileName, FileType, Disposition,
    )

    try:
        message = Mail(
            from_email=SENDER_EMAIL,
            to_emails=MANAGEMENT_EMAIL,
            subject=subject,
            plain_text_content=body,
        )

        for img_path in attached_paths:
            img_bytes = img_path.read_bytes()
            encoded   = base64.b64encode(img_bytes).decode()
            att = Attachment(
                FileContent(encoded),
                FileName(img_path.name),
                FileType("image/jpeg"),
                Disposition("attachment"),
            )
            message.add_attachment(att)

        sg       = SendGridAPIClient(SENDGRID_API_KEY)
        response = sg.send(message)

        if response.status_code in (200, 202):
            logger.info(
                f"Client report email sent: {client['name']} → {MANAGEMENT_EMAIL} "
                f"({len(attached_paths)} photos attached)"
            )
            return True
        else:
            logger.error(f"SendGrid returned {response.status_code}: {response.body}")
            return False

    except Exception as e:
        logger.error(f"Failed to send client report email: {e}")
        return False
