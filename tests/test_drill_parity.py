"""Parity between the drill engine and the formal ledger.

Feeding the same ordered CSVs to (a) the formal upload path on a fresh
database and (b) the in-memory drill on an identical starting database must
produce the same per-street bottom table.  This guards against the two paths
silently drifting apart when the intake rules change.
"""

import os

from warehouse import service
from warehouse.storage import ensure_schema


def csv_bytes(rows):
    text = "单号,清运月,街道,净重（千克）,修订号\n"
    text += "".join(",".join(str(p) for p in row) + "\n" for row in rows)
    return text.encode("utf-8")


# A mixed scenario within the five-file limit: new and late tickets, a
# no-op re-send, cross-street and same-street corrections, and one batch
# that must be rejected.
BATCHES = [
    [("A1", "2026-10", "城东", 100, 1), ("A2", "2026-09", "城东", 40, 1)],
    [("A1", "2026-10", "城东", 100, 1)],                       # no-op
    [("B1", "2026-10", "城南", 50, 1), ("A1", "2026-10", "城东", 999, 1)],  # reject
    [("A1", "2026-10", "城西", 120, 2), ("N1", "2026-10", "城北", 12.5, 1)],
    [("A2", "2026-09", "城东", 30, 2)],                        # same-street correction
]


def _fresh_db(tmp_path, name):
    path = str(tmp_path / name)
    ensure_schema(path)
    service.initialize(path, "2026-10")
    return path


def test_drill_matches_formal_ledger_in_pending_month(tmp_path):
    formal_db = _fresh_db(tmp_path, "formal.db")
    drill_db = _fresh_db(tmp_path, "drill.db")

    # Formal path: rejected batches raise, accepted ones commit.
    for index, rows in enumerate(BATCHES, 1):
        try:
            service.upload_batch(formal_db, f"b{index}.csv", csv_bytes(rows))
        except Exception:
            pass

    files = [(f"b{i}.csv", csv_bytes(rows)) for i, rows in enumerate(BATCHES, 1)]
    drill_out = service.run_drill(drill_db, files)

    formal_view = service.month_view(formal_db, "2026-10")["table"]
    drill_view = drill_out["final_table"]

    assert drill_out["pending_month"] == "2026-10"
    assert [r["status"] for r in drill_out["results"]] == [
        "accepted",
        "accepted",
        "rejected",
        "accepted",
        "accepted",
    ]
    assert drill_view["rows"] == formal_view["rows"]
    assert drill_view["totals"] == formal_view["totals"]

    # And the drill database still holds nothing at all.
    import sqlite3

    conn = sqlite3.connect(drill_db)
    try:
        for table in ("tickets", "bookings", "batches"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    finally:
        conn.close()


def test_drill_matches_formal_ledger_after_seal(tmp_path):
    formal_db = _fresh_db(tmp_path, "formal2.db")
    drill_db = _fresh_db(tmp_path, "drill2.db")

    # Both ledgers share the same sealed history before the rehearsal.
    seed = [("A1", "2026-10", "城东", 100, 1), ("S1", "2026-10", "城南", 70, 1)]
    for path in (formal_db, drill_db):
        service.upload_batch(path, "seed.csv", csv_bytes(seed))
        service.seal_month(path, "2026-10")

    post_seal = [
        [("L1", "2026-09", "城东", 30, 1)],                  # late ticket
        [("A1", "2026-10", "城西", 120, 2)],                # correction of sealed month
    ]
    for index, rows in enumerate(post_seal, 1):
        service.upload_batch(formal_db, f"p{index}.csv", csv_bytes(rows))

    files = [
        (f"p{i}.csv", csv_bytes(rows)) for i, rows in enumerate(post_seal, 1)
    ]
    drill_out = service.run_drill(drill_db, files)

    formal_view = service.month_view(formal_db, "2026-11")["table"]
    assert drill_out["pending_month"] == "2026-11"
    assert drill_out["final_table"]["rows"] == formal_view["rows"]
    assert drill_out["final_table"]["totals"] == formal_view["totals"]

    # Baseline of the drill is the empty November table captured at start,
    # while the sealed October snapshot is identical on both databases.
    assert drill_out["baseline_table"]["rows"] == []
    assert (
        service.get_snapshot(formal_db, "2026-10")
        == service.get_snapshot(drill_db, "2026-10")
    )
    assert os.path.exists(drill_db)
