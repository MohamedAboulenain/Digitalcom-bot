# SOP: Ingest Documents into the RAG System

## Purpose
Add new PDF policy documents to the chatbot knowledge base so employees can query them.

## Pre-conditions
- Python environment is activated with `pip install -r requirements.txt`
- PDF file is available on the local machine
- `.env` is populated with `ANTHROPIC_API_KEY` and `TELEGRAM_BOT_TOKEN`

---

## Steps

### Step 1 — Place the PDF in the correct folder

| Document type | Folder |
|---|---|
| General company policies (applies to all staff) | `documents/general/` |
| HR policies, employment contracts, leave policies | `documents/hr/` |
| Finance, budget, expenses, procurement | `documents/finance/` |

### Step 2 — Run ingestion

```bash
# Ingest all folders
python execution/ingest.py

# Or ingest one folder only
python execution/ingest.py --folder hr
```

First run will download the embedding model (~90MB). Subsequent runs are fast.

### Step 3 — Verify

```bash
python execution/ingest.py --verify
```

This prints chunk counts per collection to confirm ingestion succeeded.

---

## Re-ingestion (updating a document)

Running `ingest.py` is **idempotent**. If a PDF was previously ingested, its chunks are upserted (updated), not duplicated. You can safely re-run after replacing a PDF with a newer version.

---

## Adding a New Document Category

1. Create the folder: `documents/<new_category>/`
2. Add the new category to the `roles` dict in `execution/users.json`:
   ```json
   "legal": ["general", "legal"]
   ```
   (Add it to whichever roles should see it)
3. Drop PDFs into the new folder
4. Run `python execution/ingest.py --folder <new_category>`

---

## Troubleshooting

| Problem | Solution |
|---|---|
| `No module named sentence_transformers` | Run `pip install -r requirements.txt` |
| "appears to be a scanned/image PDF" warning | PDF needs OCR pre-processing; cannot be ingested as-is |
| First run is slow | Normal — model downloads ~90MB once, then cached |
| Chunks stored but bot gives no answers | Check `DISTANCE_THRESHOLD` in `.env`; try lowering to 0.9 |
