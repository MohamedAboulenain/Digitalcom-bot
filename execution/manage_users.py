"""
manage_users.py — CLI tool for user and role management

Usage:
  # Telegram bot users (who can access the bot)
  python execution/manage_users.py add --id 123456789 --name "Alice Smith" --role hr
  python execution/manage_users.py remove --id 123456789
  python execution/manage_users.py list
  python execution/manage_users.py roles

  # Employee registry (company employee database)
  python execution/manage_users.py add-employee --emp-id EMP-1001 --name "Alice Smith" --department HR --role general
  python execution/manage_users.py remove-employee --emp-id EMP-1001
  python execution/manage_users.py list-employees

  # Attendance file sync
  python execution/manage_users.py sync-attendance
"""

import sys
import json
import argparse
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
USERS_FILE = PROJECT_ROOT / "execution" / "users.json"

# Make project importable for attendance_handler
sys.path.insert(0, str(PROJECT_ROOT))


def load_users() -> dict:
    with open(USERS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_users(data: dict) -> None:
    """Atomic write: write to temp file then rename to prevent corruption."""
    tmp = USERS_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    tmp.replace(USERS_FILE)


# ── Telegram bot user commands ─────────────────────────────────────────────

def cmd_add(args):
    data = load_users()
    telegram_id = str(args.id)

    if args.role not in data["roles"]:
        available = ", ".join(data["roles"].keys())
        print(f"Error: role '{args.role}' does not exist. Available roles: {available}")
        return

    if telegram_id in data["users"]:
        existing = data["users"][telegram_id]
        print(f"User {telegram_id} already exists: {existing['name']} ({existing['role']})")
        print("Use 'remove' first if you want to re-add with a different role.")
        return

    data["users"][telegram_id] = {
        "name": args.name,
        "role": args.role,
        "active": True,
    }
    save_users(data)
    print(f"Added: {args.name} (ID: {telegram_id}, role: {args.role})")


def cmd_remove(args):
    data = load_users()
    telegram_id = str(args.id)

    if telegram_id not in data["users"]:
        print(f"User {telegram_id} not found.")
        return

    user = data["users"][telegram_id]
    data["users"][telegram_id]["active"] = False
    save_users(data)
    print(f"Disabled: {user['name']} (ID: {telegram_id})")


def cmd_list(_args):
    data = load_users()
    users = data["users"]

    if not users:
        print("No users registered.")
        return

    print(f"\n{'Telegram ID':<15} {'Name':<25} {'Role':<12} {'Active'}")
    print("-" * 60)
    for uid, u in users.items():
        active_str = "yes" if u.get("active") else "no"
        print(f"{uid:<15} {u['name']:<25} {u['role']:<12} {active_str}")


def cmd_roles(_args):
    data = load_users()
    print("\nAvailable roles and their document access:\n")
    for role, collections in data["roles"].items():
        print(f"  {role:<12} → {', '.join(collections)}")


# ── Employee registry commands ─────────────────────────────────────────────

def cmd_add_employee(args):
    from execution.attendance_handler import ensure_employee_file

    data = load_users()
    emp_id = args.emp_id.strip().upper()

    if "employee_registry" not in data:
        data["employee_registry"] = {}

    if emp_id in data["employee_registry"]:
        existing = data["employee_registry"][emp_id]
        print(f"Employee {emp_id} already exists: {existing['name']} ({existing['department']})")
        return

    data["employee_registry"][emp_id] = {
        "name": args.name,
        "department": args.department,
        "role": args.role,
    }
    save_users(data)
    print(f"Added employee: {args.name} ({emp_id}, dept: {args.department}, role: {args.role})")

    # Create their attendance Excel file immediately
    path = ensure_employee_file(emp_id, args.name, args.department)
    print(f"Attendance file created: {path.relative_to(PROJECT_ROOT)}")


def cmd_remove_employee(args):
    data = load_users()
    emp_id = args.emp_id.strip().upper()

    registry = data.get("employee_registry", {})
    if emp_id not in registry:
        print(f"Employee {emp_id} not found in registry.")
        return

    employee = registry.pop(emp_id)
    data["employee_registry"] = registry
    save_users(data)
    print(f"Removed employee: {employee['name']} ({emp_id}) from registry.")

    # Delete their attendance Excel file
    from execution.attendance_handler import ATTENDANCE_DIR
    att_path = ATTENDANCE_DIR / f"{emp_id}.xlsx"
    if att_path.exists():
        att_path.unlink()
        print(f"Attendance file deleted: {att_path.name}")
    else:
        print(f"No attendance file found for {emp_id} (nothing to delete).")


def cmd_list_employees(_args):
    data = load_users()
    registry = data.get("employee_registry", {})

    if not registry:
        print("Employee registry is empty.")
        return

    print(f"\n{'Employee ID':<14} {'Name':<30} {'Department':<20} {'Role'}")
    print("-" * 78)
    for emp_id, info in sorted(registry.items()):
        print(
            f"{emp_id:<14} {info.get('name', ''):<30} "
            f"{info.get('department', ''):<20} {info.get('role', '')}"
        )
    print(f"\nTotal: {len(registry)} employees")


def cmd_sync_attendance(_args):
    from execution.attendance_handler import sync_attendance_files

    data = load_users()
    registry = data.get("employee_registry", {})

    if not registry:
        print("Employee registry is empty — nothing to sync.")
        return

    print(f"Syncing attendance files for {len(registry)} employees...")
    created, removed = sync_attendance_files(registry)
    print(f"Done. Created: {created} file(s), Removed: {removed} file(s).")


# ── CLI entry point ────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Manage users and roles for the policy chatbot")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # ── Telegram bot user commands ─────────────────────────────────────────

    p_add = subparsers.add_parser("add", help="Register a new Telegram bot user")
    p_add.add_argument("--id", required=True, help="Telegram user ID (numeric)")
    p_add.add_argument("--name", required=True, help="Employee name")
    p_add.add_argument("--role", required=True, help="Role (general, hr, finance, admin)")
    p_add.set_defaults(func=cmd_add)

    p_remove = subparsers.add_parser("remove", help="Disable a Telegram bot user's access")
    p_remove.add_argument("--id", required=True, help="Telegram user ID")
    p_remove.set_defaults(func=cmd_remove)

    p_list = subparsers.add_parser("list", help="List all registered Telegram bot users")
    p_list.set_defaults(func=cmd_list)

    p_roles = subparsers.add_parser("roles", help="Show roles and their document access")
    p_roles.set_defaults(func=cmd_roles)

    # ── Employee registry commands ─────────────────────────────────────────

    p_add_emp = subparsers.add_parser("add-employee", help="Add an employee to the registry")
    p_add_emp.add_argument("--emp-id", required=True, help="Employee ID (e.g. EMP-1001)")
    p_add_emp.add_argument("--name", required=True, help="Full name")
    p_add_emp.add_argument("--department", required=True, help="Department name")
    p_add_emp.add_argument("--role", default="general",
                           help="Policy role (default: general)")
    p_add_emp.set_defaults(func=cmd_add_employee)

    p_rem_emp = subparsers.add_parser("remove-employee",
                                      help="Remove an employee from the registry and delete their attendance file")
    p_rem_emp.add_argument("--emp-id", required=True, help="Employee ID (e.g. EMP-1001)")
    p_rem_emp.set_defaults(func=cmd_remove_employee)

    p_list_emp = subparsers.add_parser("list-employees", help="List all employees in the registry")
    p_list_emp.set_defaults(func=cmd_list_employees)

    p_sync = subparsers.add_parser(
        "sync-attendance",
        help="Create missing attendance files and remove files for departed employees",
    )
    p_sync.set_defaults(func=cmd_sync_attendance)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
