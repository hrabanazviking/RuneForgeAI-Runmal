"""RAG-01: per-character RAG store foundation.

File-per-character creation, FTS round-trip, owner assertion,
registry rows (migration m0044 + service), park-never-delete,
120/20 chunking recorded on the document row, persistence across
reopen. All against real on-disk SQLite — no mocks.
"""

from __future__ import annotations

import sqlite3

import pytest

from runmal.db.migrate import migrate_to_head
from runmal.memory.rag_service import RagService


def _service(tmp_path):
    main_db = tmp_path / "runmal.db"
    applied = migrate_to_head(main_db)
    assert "0044" in applied
    return RagService(tmp_path)


def test_file_per_character_creation(tmp_path):
    svc = _service(tmp_path)
    pa = svc.ensure_store("char-alpha")
    pb = svc.ensure_store("char-beta")
    assert pa != pb and pa.exists() and pb.exists()
    assert pa == tmp_path / "rag" / "char-alpha.db"
    assert pb == tmp_path / "rag" / "char-beta.db"
    tables_a = {
        r[0]
        for r in sqlite3.connect(pa).execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','view')"
        )
    }
    assert {"rag_documents", "rag_chunks", "rag_fts"} <= tables_a


def test_fts_round_trip(tmp_path):
    svc = _service(tmp_path)
    svc.ingest(
        "char-alpha",
        "The harbour keeper brews ember tea at dawn",
        source_kind="document",
        source_id="doc-1",
        title="Harbour Notes",
    )
    hits = svc.search_fts("char-alpha", "ember tea", limit=5)
    assert hits and "ember tea" in hits[0].text
    assert hits[0].title == "Harbour Notes"
    assert hits[0].character_id == "char-alpha"


def test_owner_assertion_mismatched_claim_raises(tmp_path):
    svc = _service(tmp_path)
    with pytest.raises(ValueError):
        svc.ingest(
            "char-alpha",
            "some distinctive quixotic text",
            source_kind="document",
            source_id="d",
            title="T",
            claimed_character_id="char-beta",
        )
    assert svc.search_fts("char-alpha", "quixotic") == []


def test_owner_assertion_foreign_file_raises(tmp_path):
    svc = _service(tmp_path)
    svc.ingest(
        "char-alpha",
        "alpha owned zeppelin content",
        source_kind="document",
        source_id="d",
        title="A",
    )
    # Simulate a hand-merged/misplaced file: alpha's file at beta's path.
    import shutil

    shutil.copy(svc.store_path("char-alpha"), svc.store_path("char-beta"))
    with pytest.raises(ValueError):
        svc.ingest("char-beta", "beta text", source_kind="document", source_id="d2", title="B")
    with pytest.raises(ValueError):
        svc.search_fts("char-beta", "zeppelin")


def test_cross_character_search_returns_nothing(tmp_path):
    svc = _service(tmp_path)
    svc.ingest(
        "char-alpha",
        "xylophone quasar distinctive alphaonlyterm",
        source_kind="document",
        source_id="d",
        title="A",
    )
    svc.ensure_store("char-beta")
    assert svc.search_fts("char-beta", "alphaonlyterm") == []
    assert svc.search_fts("char-never-created", "alphaonlyterm") == []


def test_registry_rows_by_migration_and_service(tmp_path):
    svc = _service(tmp_path)
    # Migration created the table in the main DB.
    cols = {
        r[1]
        for r in sqlite3.connect(tmp_path / "runmal.db").execute("PRAGMA table_info(rag_stores)")
    }
    assert {
        "character_id",
        "path",
        "created_at",
        "schema_version",
        "document_count",
        "chunk_count",
        "status",
    } <= cols
    svc.ingest(
        "char-alpha",
        "registry row content termone",
        source_kind="document",
        source_id="d",
        title="Reg",
    )
    row = svc.get_registry_row("char-alpha")
    assert row is not None
    assert row["document_count"] == 1 and row["chunk_count"] >= 1
    assert row["status"] == "active" and row["schema_version"] == 1
    assert row["path"].endswith("rag/char-alpha.db")


def test_park_behaviour_never_deletes(tmp_path):
    svc = _service(tmp_path)
    svc.ingest(
        "char-alpha", "parkable walnut content", source_kind="document", source_id="d", title="Park"
    )
    path = svc.store_path("char-alpha")
    assert svc.park_store("char-alpha") is True
    assert not path.exists()
    parked = tmp_path / "rag" / "char-alpha.db.parked"
    assert parked.exists()
    row = svc.get_registry_row("char-alpha")
    assert row["status"] == "parked"
    # Parked content is intact on disk.
    hits_text = sqlite3.connect(parked).execute("SELECT text FROM rag_chunks").fetchall()
    assert hits_text and "walnut" in hits_text[0][0]


def test_chunking_parameters_recorded(tmp_path):
    svc = _service(tmp_path)
    text = " ".join(f"word{i}" for i in range(300))
    result = svc.ingest("char-alpha", text, source_kind="document", source_id="big", title="Big")
    # 120/20: step 100 -> windows at 0,100,200 = 3 chunks.
    assert len(result.chunk_ids) == 3
    docs = svc.list_documents("char-alpha")
    assert docs[0]["chunk_size"] == 120 and docs[0]["chunk_overlap"] == 20


def test_persistence_close_reopen(tmp_path):
    svc = _service(tmp_path)
    svc.ingest(
        "char-alpha",
        "persistent fjordlight memory survives reopen",
        source_kind="document",
        source_id="d",
        title="Persist",
    )
    fresh = RagService(tmp_path)
    hits = fresh.search_fts("char-alpha", "fjordlight", limit=5)
    assert hits and hits[0].title == "Persist"
