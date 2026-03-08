"""
sync_employees.py — Sync employee_registry in users.json from the Excel sheet

Run this whenever HR adds or removes employees from the Excel file:
    python execution/sync_employees.py

What it does:
    - Reads all employees from Employees_Database.xlsx
    - Updates the employee_registry section of users.json
    - Reports added, updated, and removed entries
    - Never touches existing registered Telegram users
"""

import json
import sys
from pathlib import Path

import openpyxl

PROJECT_ROOT = Path(__file__).parent.parent
EXCEL_PATH   = PROJECT_ROOT / "documents" / "general" / "Employees_Database.xlsx"
USERS_FILE   = PROJECT_ROOT / "execution" / "users.json"


def load_from_excel() -> dict:
    """Read all employees from the Excel sheet. Returns dict keyed by employee_id."""
    try:
        wb = openpyxl.load_workbook(EXCEL_PATH, data_only=True)
    except FileNotFoundError:
        print(f"ERROR: Excel file not found: {EXCEL_PATH}")
        sys.exit(1)

    ws = wb.active
    registry = {}

    for row in ws.iter_rows(min_row=5, values_only=True):
        emp_id = row[0]
        if emp_id is None:
            continue
        emp_id_str = str(emp_id).strip()
        if not emp_id_str.upper().startswith("EMP-"):
            continue

        name = str(row[1]).strip() if row[1] else "Unknown"
        dept = str(row[2]).strip() if row[2] else "Unknown"
        role = "hr" if dept.upper() == "HR" else "general"

        registry[emp_id_str] = {
            "name": name,
            "department": dept,
            "role": role,
        }

    return registry


def load_users() -> dict:
    with open(USERS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_users(data: dict) -> None:
    tmp = USERS_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    tmp.replace(USERS_FILE)


def main():
    print(f"Reading employees from: {EXCEL_PATH.name}")
    new_registry = load_from_excel()
    print(f"Found {len(new_registry)} employees in Excel.\n")

    data = load_users()
    old_registry = data.get("employee_registry", {})

    # Diff
    added   = [k for k in new_registry if k not in old_registry]
    removed = [k for k in old_registry if k not in new_registry]
    updated = [
        k for k in new_registry
        if k in old_registry and new_registry[k] != old_registry[k]
    ]
    unchanged = len(new_registry) - len(added) - len(updated)

    # Apply
    data["employee_registry"] = new_registry
    save_users(data)

    # Report
    if added:
        print(f"Added ({len(added)}):")
        for k in added:
            e = new_registry[k]
            print(f"  + {k}  {e['name']}  ({e['department']})")

    if removed:
        print(f"\nRemoved ({len(removed)}):")
        for k in removed:
            e = old_registry[k]
            print(f"  - {k}  {e['name']}  ({e['department']})")
            # Warn if they had a registered Telegram account
            for tid, u in data["users"].items():
                if u.get("employee_id") == k:
                    print(f"    WARNING: This employee has a registered Telegram account (ID: {tid}).")
                    print(f"             Their bot access is NOT removed automatically.")
                    print(f"             Run: python execution/manage_users.py remove --id {tid}")

    if updated:
        print(f"\nUpdated ({len(updated)}):")
        for k in updated:
            print(f"  ~ {k}  {new_registry[k]['name']}  ({new_registry[k]['department']})")

    print(f"\nSummary: {len(added)} added, {len(removed)} removed, {len(updated)} updated, {unchanged} unchanged.")
    print("employee_registry synced successfully.")


if __name__ == "__main__":
    main()
