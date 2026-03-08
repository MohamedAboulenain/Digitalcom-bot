# SOP: Manage Users and Roles

## Purpose
Add, remove, or update which employees can access the policy chatbot and what documents they can see.

---

## Finding a User's Telegram ID

Ask the user to:
1. Open Telegram
2. Message **@userinfobot**
3. It will reply with their numeric user ID (e.g. `123456789`)

---

## Commands

### Add a user
```bash
python execution/manage_users.py add --id 123456789 --name "Alice Smith" --role hr
```

### Disable a user (soft delete — preserves audit trail)
```bash
python execution/manage_users.py remove --id 123456789
```

### List all users
```bash
python execution/manage_users.py list
```

### Show available roles and document access
```bash
python execution/manage_users.py roles
```

---

## Available Roles

| Role | Can access |
|---|---|
| `general` | `documents/general/` only |
| `hr` | `documents/general/` + `documents/hr/` |
| `finance` | `documents/general/` + `documents/finance/` |
| `admin` | All documents |

---

## Adding a New Role

Edit `execution/users.json` directly, adding an entry to the `"roles"` dict:

```json
"roles": {
  "legal": ["general", "legal"]
}
```

Then:
1. Create `documents/legal/` folder
2. Add PDFs
3. Run `python execution/ingest.py --folder legal`
4. Assign users to the new role with the `add` command

---

## Notes

- Changes to `users.json` take effect **immediately** — no bot restart needed
- Disabled users (active: false) see an access-denied message if they message the bot
- User IDs are Telegram numeric IDs (not usernames)
- To re-enable a disabled user, edit `execution/users.json` directly and set `"active": true`
