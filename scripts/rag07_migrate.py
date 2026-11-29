#!/usr/bin/env python3
"""RAG-07 (D7): one-shot legacy migrator -- character memories into RAG.

Copies every main-DB memory with scope="character" into its
character's per-character RAG file as a document
(source_kind="legacy_memory", source_id = the memory id). Originals
are untouched (copy, never move). Idempotent: re-running changes no
counts (ingest replaces on (source_kind, source_id)).

Usage: rag07_migrate.py [--data-dir DIR]   (default: $RUNMAL_DATA_DIR)
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", type=Path,
                    default=Path(os.environ.get("RUNMAL_DATA_DIR", ".runmal-data")))
    args = ap.parse_args()
    from runmal.memory.rag_service import RagService

    svc = RagService(args.data_dir, main_db_path=args.data_dir / "runmal.db")
    result = svc.migrate_legacy_character_memories()
    print(f"migrated={result['migrated']} characters={result['characters']} "
          f"skipped={result['skipped']}")
    for row in svc.list_registry():
        print(f"store character={row['character_id']} "
              f"documents={row['document_count']} chunks={row['chunk_count']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
