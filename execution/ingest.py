"""
ingest.py — PDF ingestion pipeline

Usage:
  python execution/ingest.py              # ingest all folders
  python execution/ingest.py --verify     # print chunk counts per collection
  python execution/ingest.py --folder hr  # ingest a single folder
"""

import os
import sys
import json
import hashlib
import argparse
from pathlib import Path
from datetime import datetime, timezone

from dotenv import load_dotenv

# Project root is the parent of the execution/ folder — paths resolve correctly
# regardless of which directory Python is run from.
PROJECT_ROOT = Path(__file__).parent.parent
load_dotenv(PROJECT_ROOT / ".env")
CHROMA_DB_PATH = str(PROJECT_ROOT / os.getenv("CHROMA_DB_PATH", ".tmp/chroma_db"))
CHUNK_SIZE = int(os.getenv("CHUNK_SIZE", "800"))
CHUNK_OVERLAP = int(os.getenv("CHUNK_OVERLAP", "150"))
DOCUMENTS_DIR = PROJECT_ROOT / "documents"


def get_chroma_client():
    import chromadb
    return chromadb.PersistentClient(path=CHROMA_DB_PATH)


def get_embedding_model():
    from sentence_transformers import SentenceTransformer
    print("Loading embedding model (first run downloads ~90MB)...")
    model = SentenceTransformer("all-MiniLM-L6-v2")
    print("Model ready.")
    return model


def extract_text_from_pdf(pdf_path: Path) -> list[dict]:
    """Extract text per page from a PDF. Returns list of {page, text} dicts."""
    from pypdf import PdfReader
    reader = PdfReader(str(pdf_path))
    pages = []
    for i, page in enumerate(reader.pages, start=1):
        text = page.extract_text() or ""
        pages.append({"page": i, "text": text.strip()})
    return pages


def sentence_chunk(text: str, chunk_size: int, overlap: int) -> list[str]:
    """
    Split text into overlapping chunks at sentence boundaries.
    Approximates tokens as words (1 word ≈ 1.3 tokens).
    """
    word_chunk = int(chunk_size / 1.3)
    word_overlap = int(overlap / 1.3)

    # Split into sentences
    import re
    sentences = re.split(r'(?<=[.!?])\s+', text)
    sentences = [s.strip() for s in sentences if s.strip()]

    chunks = []
    current_words = []
    current_len = 0

    for sentence in sentences:
        words = sentence.split()
        if current_len + len(words) > word_chunk and current_words:
            chunks.append(" ".join(current_words))
            # Keep overlap
            overlap_words = current_words[-word_overlap:] if word_overlap > 0 else []
            current_words = overlap_words + words
            current_len = len(current_words)
        else:
            current_words.extend(words)
            current_len += len(words)

    if current_words:
        chunks.append(" ".join(current_words))

    return [c for c in chunks if len(c.strip()) > 20]


def make_chunk_id(source_file: str, chunk_index: int) -> str:
    """Deterministic ID so re-ingestion is idempotent (upsert, not duplicate)."""
    key = f"{source_file}::{chunk_index}"
    return hashlib.sha256(key.encode()).hexdigest()


def ingest_folder(folder_name: str, model, client) -> int:
    """Ingest all PDFs in documents/<folder_name>/ into ChromaDB collection <folder_name>."""
    folder_path = DOCUMENTS_DIR / folder_name
    if not folder_path.exists():
        print(f"  Folder not found: {folder_path}")
        return 0

    pdf_files = list(folder_path.glob("*.pdf"))
    if not pdf_files:
        print(f"  No PDFs found in {folder_path}")
        return 0

    collection = client.get_or_create_collection(name=folder_name)
    total_chunks = 0

    for pdf_path in pdf_files:
        print(f"  Processing: {pdf_path.name}")
        pages = extract_text_from_pdf(pdf_path)

        all_text = " ".join(p["text"] for p in pages)
        if len(all_text.strip()) < 50:
            print(f"    WARNING: Very little text extracted — may be a scanned/image PDF. Skipping.")
            continue

        # Chunk per page to preserve source page metadata
        chunks = []
        metadatas = []
        ids = []
        chunk_index = 0

        for page_data in pages:
            if not page_data["text"]:
                continue
            page_chunks = sentence_chunk(page_data["text"], CHUNK_SIZE, CHUNK_OVERLAP)
            for chunk_text in page_chunks:
                chunk_id = make_chunk_id(pdf_path.name, chunk_index)
                chunks.append(chunk_text)
                metadatas.append({
                    "source_file": pdf_path.name,
                    "page_number": page_data["page"],
                    "collection": folder_name,
                    "chunk_index": chunk_index,
                    "ingested_at": datetime.now(timezone.utc).isoformat(),
                })
                ids.append(chunk_id)
                chunk_index += 1

        if not chunks:
            print(f"    WARNING: No chunks produced from {pdf_path.name}")
            continue

        print(f"    Embedding {len(chunks)} chunks...")
        embeddings = model.encode(chunks, batch_size=32, show_progress_bar=False).tolist()

        collection.upsert(ids=ids, embeddings=embeddings, documents=chunks, metadatas=metadatas)
        print(f"    Stored {len(chunks)} chunks from {pdf_path.name}")
        total_chunks += len(chunks)

    return total_chunks


def verify(client):
    """Print chunk counts per collection."""
    try:
        collections = client.list_collections()
    except Exception:
        collections = []

    if not collections:
        print("No collections found. Run ingestion first.")
        return

    print("\nCollection summary:")
    for col in collections:
        # chromadb 1.x returns Collection objects; 0.5.x also returned objects with .name
        name = col.name if hasattr(col, "name") else str(col)
        c = client.get_collection(name)
        print(f"  {name}: {c.count()} chunks")


def main():
    parser = argparse.ArgumentParser(description="Ingest PDFs into ChromaDB")
    parser.add_argument("--folder", help="Ingest a specific folder only (e.g. hr)")
    parser.add_argument("--verify", action="store_true", help="Print chunk counts and exit")
    args = parser.parse_args()

    client = get_chroma_client()

    if args.verify:
        verify(client)
        return

    model = get_embedding_model()

    if args.folder:
        folders = [args.folder]
    else:
        folders = [d.name for d in DOCUMENTS_DIR.iterdir() if d.is_dir()]

    if not folders:
        print(f"No folders found in {DOCUMENTS_DIR}/")
        sys.exit(1)

    total = 0
    for folder in folders:
        print(f"\nIngesting collection: {folder}")
        count = ingest_folder(folder, model, client)
        total += count

    print(f"\nDone. Total chunks stored: {total}")


if __name__ == "__main__":
    main()
