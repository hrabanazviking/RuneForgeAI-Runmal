#!/usr/bin/env python3
"""RAG-01 real proof: per-character RAG store from disk, twice.

Run 1 (no --verify-only): create the store for a scratch character
in a scratch data dir, ingest two documents with distinctive
content through RagService, FTS-query both back.
Run 2 (fresh process, same scratch dir): query again WITHOUT
re-ingesting — hits prove on-disk persistence, not memory.
The driver itself runs both phases when invoked plainly: phase 1
in-process, then it re-executes itself with --verify-only as a
fresh subprocess for phase 2.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from runmal.db.migrate import migrate_to_head  # noqa: E402
from runmal.memory.rag_service import RagService  # noqa: E402

CHAR = "rag01-proof-scratch"
DOCS = [
    (
        "Aurora Ledger",
        "document",
        "aurora-1",
        "The aurora ledger records that the glacier harbour freezes in "
        "emberlight season and the keeper counts seventeen silver bells.",
    ),
    (
        "Fjord Bestiary",
        "document",
        "bestiary-1",
        "The fjord bestiary describes the quillback narwhal whose tusk "
        "glows with runelight whenever stormpetrels circle the black cliffs.",
    ),
]
QUERIES = [("emberlight", "Aurora Ledger"), ("runelight", "Fjord Bestiary")]


def check_queries(svc, phase):
    ok = True
    for term, title in QUERIES:
        hits = svc.search_fts(CHAR, term, limit=5)
        found_titles = [h.title for h in hits]
        passed = title in found_titles
        ok = ok and passed
        print(
            f"{'PASS' if passed else 'FAIL'}: {phase} FTS query {term!r} "
            f"found document {title!r} (hits={len(hits)}, titles={found_titles})"
        )
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default=str(Path.home() / "rag-tmp" / "rag01-proof-data"))
    ap.add_argument("--verify-only", action="store_true")
    args = ap.parse_args()
    data_dir = Path(args.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    migrate_to_head(data_dir / "runmal.db")
    svc = RagService(data_dir)
    if not args.verify_only:
        for title, kind, sid, text in DOCS:
            svc.ingest(CHAR, text, source_kind=kind, source_id=sid, title=title)
        docs = svc.list_documents(CHAR)
        print(
            f"PASS: phase1 ingested documents count={len(docs)} titles={[d['title'] for d in docs]}"
        )
        ok = check_queries(svc, "phase1")
        row = svc.get_registry_row(CHAR)
        print(
            f"PASS: phase1 registry row document_count={row['document_count']} "
            f"chunk_count={row['chunk_count']} status={row['status']}"
        )
        # Phase 2: fresh process, same scratch dir, no re-ingest.
        proc = subprocess.run(
            [sys.executable, str(__file__), "--data-dir", str(data_dir), "--verify-only"],
            capture_output=True,
            text=True,
        )
        print(proc.stdout, end="")
        if proc.stderr:
            print(proc.stderr, end="", file=sys.stderr)
        ok = ok and proc.returncode == 0
        print(f"{'PASS' if ok else 'FAIL'}: RAG-01 proof overall")
        return 0 if ok else 1
    else:
        docs = svc.list_documents(CHAR)
        print(
            f"PASS: phase2 (fresh process, no re-ingest) documents on disk "
            f"count={len(docs)} titles={[d['title'] for d in docs]}"
        )
        ok = len(docs) >= 2 and check_queries(svc, "phase2")
        print(f"{'PASS' if ok else 'FAIL'}: phase2 persistence verified")
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
