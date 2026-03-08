"""
ticket_handler.py — Work order ticket management

Ticket types and their state machines:
  financial:   awaiting_response → confirmed
  technical:   awaiting_response → confirmed
  maintenance: awaiting_response → device_in_maintenance → device_maintained | rejected

Public API:
    create_ticket(req_id, client_name, ticket_type, created_by_name)     -> str
    get_ticket(ticket_id)                                                 -> dict | None
    update_ticket_status(ticket_id, new_status, updated_by_name)         -> bool
    cancel_ticket(ticket_id)                                              -> bool
    get_all_tickets(type_filter=None, status_filter=None)                 -> list[dict]
    get_open_tickets()                                                    -> list[dict]
    valid_next_statuses(ticket)                                           -> list[str]
"""

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
TICKETS_FILE = PROJECT_ROOT / "execution" / "tickets.json"

logger = logging.getLogger(__name__)

# ── State machines ─────────────────────────────────────────────────────────────

# Terminal states per type — tickets in these states are considered closed
_TERMINAL_STATES = {
    "financial":   {"confirmed", "cancelled"},
    "technical":   {"confirmed", "cancelled"},
    "maintenance": {"device_maintained", "rejected", "cancelled"},
}

# Allowed transitions: {ticket_type: {from_status: [to_status, ...]}}
_TRANSITIONS = {
    "financial": {
        "awaiting_response": ["confirmed"],
    },
    "technical": {
        "awaiting_response": ["confirmed"],
    },
    "maintenance": {
        "awaiting_response":    ["device_in_maintenance"],
        "device_in_maintenance": ["device_maintained", "rejected"],
    },
}

# Human-readable labels for each status
STATUS_LABELS = {
    "awaiting_response":    ("⏳", "Awaiting Response"),
    "device_in_maintenance": ("🔧", "Device In Maintenance"),
    "confirmed":            ("✅", "Confirmed"),
    "device_maintained":    ("✅", "Device Maintained"),
    "rejected":             ("❌", "Rejected"),
    "cancelled":            ("🗑", "Cancelled"),
}

TICKET_TYPE_LABELS = {
    "financial":   "💰 Financial",
    "technical":   "🔧 Technical",
    "maintenance": "🔨 Maintenance",
}


def status_display(status: str) -> str:
    """Return 'emoji Label' for a status string."""
    emoji, label = STATUS_LABELS.get(status, ("❓", status))
    return f"{emoji} {label}"


# ── Storage helpers ────────────────────────────────────────────────────────────

def _load() -> dict:
    if not TICKETS_FILE.exists():
        return {}
    with open(TICKETS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def _save(data: dict) -> None:
    tmp = TICKETS_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    tmp.replace(TICKETS_FILE)


# ── Public API ─────────────────────────────────────────────────────────────────

def create_ticket(
    req_id: str,
    client_name: str,
    ticket_type: str,
    created_by_name: str,
) -> str:
    """
    Create a new ticket linked to a work order.
    Returns the ticket_id (e.g. "TKT-20260226-143022").
    """
    now = datetime.now(timezone.utc)
    ticket_id = f"TKT-{now.strftime('%Y%m%d-%H%M%S')}"

    data = _load()
    # Avoid collision on rapid creation
    while ticket_id in data:
        import time
        time.sleep(1)
        now = datetime.now(timezone.utc)
        ticket_id = f"TKT-{now.strftime('%Y%m%d-%H%M%S')}"

    initial_status = "awaiting_response"
    data[ticket_id] = {
        "ticket_id":       ticket_id,
        "req_id":          req_id,
        "client_name":     client_name,
        "ticket_type":     ticket_type,
        "status":          initial_status,
        "created_by_name": created_by_name,
        "created_at":      now.isoformat(),
        "updated_at":      now.isoformat(),
        "history": [
            {
                "status": initial_status,
                "by":     created_by_name,
                "at":     now.isoformat(),
            }
        ],
    }
    _save(data)
    logger.info(f"Ticket {ticket_id} created: {ticket_type} for {client_name} (req {req_id})")
    return ticket_id


def get_ticket(ticket_id: str) -> dict | None:
    return _load().get(ticket_id)


def update_ticket_status(ticket_id: str, new_status: str, updated_by_name: str) -> bool:
    """
    Transition a ticket to a new status.
    Returns True on success, False if transition is invalid or ticket not found.
    """
    data = _load()
    ticket = data.get(ticket_id)
    if ticket is None:
        logger.error(f"Ticket {ticket_id} not found")
        return False

    ticket_type = ticket["ticket_type"]
    current     = ticket["status"]
    allowed     = _TRANSITIONS.get(ticket_type, {}).get(current, [])

    if new_status not in allowed:
        logger.error(
            f"Invalid transition for {ticket_id}: {current} → {new_status} "
            f"(allowed: {allowed})"
        )
        return False

    now = datetime.now(timezone.utc).isoformat()
    ticket["status"]     = new_status
    ticket["updated_at"] = now
    ticket["history"].append({"status": new_status, "by": updated_by_name, "at": now})
    data[ticket_id] = ticket
    _save(data)
    logger.info(f"Ticket {ticket_id} status: {current} → {new_status} by {updated_by_name}")
    return True


def cancel_ticket(ticket_id: str) -> bool:
    """Cancel a ticket (any non-terminal state). Returns True on success."""
    data   = _load()
    ticket = data.get(ticket_id)
    if ticket is None:
        return False

    terminal = _TERMINAL_STATES.get(ticket["ticket_type"], set())
    if ticket["status"] in terminal:
        logger.warning(f"Cannot cancel {ticket_id}: already in terminal state {ticket['status']}")
        return False

    now = datetime.now(timezone.utc).isoformat()
    ticket["status"]     = "cancelled"
    ticket["updated_at"] = now
    ticket["history"].append({"status": "cancelled", "by": "management", "at": now})
    data[ticket_id] = ticket
    _save(data)
    logger.info(f"Ticket {ticket_id} cancelled")
    return True


def get_all_tickets(type_filter: str | None = None, status_filter: str | None = None) -> list[dict]:
    """Return all tickets, optionally filtered by type and/or status, newest first."""
    data = _load()
    tickets = list(data.values())

    if type_filter and type_filter != "all":
        tickets = [t for t in tickets if t["ticket_type"] == type_filter]
    if status_filter and status_filter != "all":
        tickets = [t for t in tickets if t["status"] == status_filter]

    tickets.sort(key=lambda t: t["created_at"], reverse=True)
    return tickets


def get_open_tickets(type_filter: str | None = None) -> list[dict]:
    """Return tickets that are not in a terminal state (i.e. still open/active)."""
    data    = _load()
    tickets = list(data.values())

    open_tickets = []
    for t in tickets:
        terminal = _TERMINAL_STATES.get(t["ticket_type"], set())
        if t["status"] not in terminal:
            open_tickets.append(t)

    if type_filter and type_filter != "all":
        open_tickets = [t for t in open_tickets if t["ticket_type"] == type_filter]

    open_tickets.sort(key=lambda t: t["created_at"], reverse=True)
    return open_tickets


def valid_next_statuses(ticket: dict) -> list[str]:
    """Return the list of statuses this ticket can transition to."""
    return _TRANSITIONS.get(ticket["ticket_type"], {}).get(ticket["status"], [])


def store_ticket_history(ticket: dict) -> bool:
    """
    Append a completed ticket to the client's ticket_history.json inside
    documents/Clients/work_orders/{safe_client_name}/ticket_history.json.
    Returns True on success.
    """
    import re

    WORKORDERS_DIR = PROJECT_ROOT / "documents" / "Clients" / "work_orders"
    safe_name  = re.sub(r'[^\w\s-]', '', ticket["client_name"]).strip().replace(' ', '_')
    client_dir = WORKORDERS_DIR / safe_name
    client_dir.mkdir(parents=True, exist_ok=True)

    history_file = client_dir / "ticket_history.json"
    if history_file.exists():
        with open(history_file, "r", encoding="utf-8") as f:
            history = json.load(f)
    else:
        history = []

    history.append(ticket)
    tmp = history_file.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(history, f, indent=2, ensure_ascii=False)
    tmp.replace(history_file)
    logger.info(f"Ticket {ticket['ticket_id']} stored in history for {ticket['client_name']}")
    return True
