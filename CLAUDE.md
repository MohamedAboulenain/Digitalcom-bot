# Agent Instructions

## Project
Company policy RAG chatbot — employees ask policy questions via Telegram.
The bot answers strictly from uploaded PDF documents using Claude claude-opus-4-6.

## 3-Layer Architecture
- **Layer 1 (Directives):** `directives/` — SOPs in Markdown
- **Layer 2 (Orchestration):** You (Claude Code) — read directives, route decisions, handle errors
- **Layer 3 (Execution):** `execution/` — deterministic Python scripts

## Key Scripts
| Script | Purpose |
|---|---|
| `execution/ingest.py` | Ingest PDFs into ChromaDB |
| `execution/query.py` | RAG query engine (retrieve + Claude) |
| `execution/telegram_bot.py` | Telegram bot entry point |
| `execution/manage_users.py` | Add/remove users and roles |
| `execution/users.json` | RBAC source of truth |

## Directory Structure
```
documents/general/   ← all roles
documents/hr/        ← hr + admin
documents/finance/   ← finance + admin
directives/          ← SOPs
execution/           ← Python scripts
.tmp/chroma_db/      ← vector store (auto-generated, never commit)
```

## Operating Principles
1. Check `execution/` before writing a new script
2. Self-anneal when things break: fix → test → update directive
3. Never overwrite directives without asking
4. Re-read `directives/` before starting any task

## Model
Use `claude-opus-4-6` for all LLM calls.

## Rules
- Never auto-commit or auto-push
- Never use destructive commands without confirmation
- `.env`, `.tmp/`, `credentials.json`, `token.json` are gitignored — never commit them
