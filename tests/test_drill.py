"""Service-level tests for the in-memory intake drill.

The drill shares the rule engine with the formal path, so these tests focus
on the drill-specific guarantees:

* only the starting pending month, involved tickets and street aggregates
  are read; no batch, ticket or booking is ever written;
* accepted batches feed later batches, rejected batches are withdrawn
  completely and the next batch still runs;
* the accounting is anchored to the pending month captured at drill start,
  even when the formal calendar moves afterwards.
"""

import sqlite3

import pytest

from warehouse import service
from warehouse.errors import BatchRejected, ValidationError


def csv_bytes(rows):
    text = "单号,清运月,街道,净重（千克）,修订号\n"
    text += "".join(",".join(str(p) for p in row) + "\n" for row in rows)
    return text.encode("utf-8")


def drill(db_path, *batches):
    # Each positional argument is one independently tried batch file.
    files = [(f"b{i}.csv", csv_bytes(rows)) for i, rows in enumerate(batches, 1)]
    return service.run_drill(db_path, files)


def formal_counts(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return {
            "tickets": conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0],
            "bookings": conn.execute("SELECT COUNT(*) FROM bookings").fetchone()[0],
            "batches": conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0],
            "snapshots": conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0],
        }
    finally:
        conn.close()


def test_drill_starts_from_formal_snapshot_and_writes_nothing(initialized):
    db_path = initialized
    service.upload_batch(
        db_path, "formal.csv", csv_bytes([("A1", "2026-10", "城东", 100, 1)])
    )
    before = formal_counts(db_path)

    out = drill(db_path, [("N1", "2026-10", "城南", 40, 1)])

    assert out["pending_month"] == "2026-10"
    baseline = {r["street"]: r for r in out["baseline_table"]["rows"]}
    assert baseline["城东"]["current_grams"] == 100_000
    final = {r["street"]: r for r in out["final_table"]["rows"]}
    assert final["城东"]["current_grams"] == 100_000
    assert final["城南"]["current_grams"] == 40_000
    assert formal_counts(db_path) == before


def test_accepted_batches_feed_later_batches(initialized):
    db_path = initialized
    out = drill(
        db_path,
        [("A1", "2026-10", "城东", 100, 1)],          # new
        [("A1", "2026-10", "城西", 120, 2)],          # correction of batch 1
    )
    assert out["accepted_count"] == 2
    first, second = out["results"]
    assert first["summary"] == {"rows": 1, "new": 1, "corrected": 0, "noop": 0}
    assert second["summary"] == {"rows": 1, "new": 0, "corrected": 1, "noop": 0}

    final = {r["street"]: r for r in out["final_table"]["rows"]}
    # Same pending month as the ticket: reversal and re-booking both hit the
    # current-month bucket, so the old street nets to zero (row stays
    # visible), exactly like the formal ledger.
    assert final["城东"] == {
        "street": "城东",
        "current_grams": 0,
        "adjustment_grams": 0,
        "total_grams": 0,
    }
    assert final["城西"]["current_grams"] == 120_000
    # Nothing reached the formal ledger.
    assert formal_counts(db_path)["tickets"] == 0


def test_rejected_batch_is_withdrawn_and_next_batch_still_runs(initialized):
    db_path = initialized
    service.upload_batch(
        db_path, "formal.csv", csv_bytes([("A1", "2026-10", "城东", 100, 1)])
    )
    out = drill(
        db_path,
        [("A1", "2026-10", "城东", 999, 1)],          # current rev changed -> reject
        [("N1", "2026-10", "城南", 50, 1)],           # must still run
        [("A1", "2026-10", "城西", 120, 2)],          # correction against formal A1
    )
    assert out["accepted_count"] == 2
    assert out["rejected_count"] == 1
    rejected = out["results"][0]
    assert rejected["status"] == "rejected"
    assert rejected["code"] == "batch_rejected"
    assert rejected["details"] and "A1" in rejected["details"][0]["message"]

    final = {r["street"]: r for r in out["final_table"]["rows"]}
    # The rejected 999 never landed.  The ticket belongs to the pending
    # month, so its correction reverses and re-books in the current bucket:
    # the old street nets to zero and the corrected street holds the weight.
    assert "999" not in str(out)
    assert final["城东"]["total_grams"] == 0
    assert final["城南"]["total_grams"] == 50_000
    assert final["城西"]["current_grams"] == 120_000


def test_rejected_batch_within_drill_does_not_poison_ticket_state(initialized):
    db_path = initialized
    out = drill(
        db_path,
        [("A1", "2026-10", "城东", 100, 1)],           # batch 1: new, accepted
        [("A1", "2026-10", "城东", 101, 1)],           # batch 2: same rev, changed
        [("A1", "2026-10", "城东", 100, 1)],           # batch 3: identical, noop
    )
    assert out["results"][0]["status"] == "accepted"
    assert out["results"][1]["status"] == "rejected"
    third = out["results"][2]
    assert third["status"] == "accepted"
    assert third["summary"]["noop"] == 1
    final = {r["street"]: r for r in out["final_table"]["rows"]}
    assert final["城东"]["current_grams"] == 100_000


def test_in_batch_duplicate_rejects_only_that_batch(initialized):
    db_path = initialized
    out = drill(
        db_path,
        [
            ("X1", "2026-10", "城北", 10, 1),
            ("X1", "2026-10", "城北", 11, 1),
        ],
        [("X1", "2026-10", "城北", 10, 1)],
    )
    assert out["results"][0]["status"] == "rejected"
    assert "重复" in out["results"][0]["details"][0]["message"]
    assert out["results"][1]["status"] == "accepted"
    assert out["results"][1]["summary"]["new"] == 1


def test_unparseable_file_is_rejected_batch_and_drill_continues(initialized):
    db_path = initialized
    bad = ("bad.csv", "单号,清运月,街道\nX,2026-10,城东\n".encode("utf-8"))
    good = ("good.csv", csv_bytes([("G1", "2026-10", "城北", 12.5, 1)]))
    out = service.run_drill(db_path, [bad, good])
    assert out["results"][0]["status"] == "rejected"
    assert out["results"][0]["code"] == "invalid_input"
    assert "表头" in out["results"][0]["error"]
    assert out["results"][1]["status"] == "accepted"
    assert out["accepted_count"] == 1
    assert formal_counts(db_path)["tickets"] == 0


def test_drill_anchored_to_starting_pending_month_after_formal_seal(initialized):
    db_path = initialized
    service.upload_batch(
        db_path, "formal.csv", csv_bytes([("A1", "2026-10", "城东", 100, 1)])
    )
    # The drill is computed against October while it is pending.
    october_drill = drill(db_path, [("N1", "2026-10", "城南", 40, 1)])
    assert october_drill["pending_month"] == "2026-10"

    # Formal work continues: seal October, November opens.
    service.seal_month(db_path, "2026-10")
    november_drill = drill(db_path, [("L1", "2026-09", "城东", 30, 1)])
    assert november_drill["pending_month"] == "2026-11"
    row = november_drill["final_table"]["rows"][0]
    assert row["street"] == "城东"
    assert row["current_grams"] == 0
    assert row["adjustment_grams"] == 30_000

    # The sealed snapshot never saw any trial row.
    snapshot = service.get_snapshot(db_path, "2026-10")
    assert snapshot["totals"]["total_grams"] == 100_000


def test_late_ticket_and_correction_split_current_and_adjustment(initialized):
    db_path = initialized
    service.upload_batch(
        db_path, "formal.csv", csv_bytes([("A1", "2026-10", "城东", 100, 1)])
    )
    service.seal_month(db_path, "2026-10")

    out = drill(
        db_path,
        [("L1", "2026-09", "城东", 30, 1)],
        [("A1", "2026-10", "城东", 80, 2)],
    )
    final = {r["street"]: r for r in out["final_table"]["rows"]}
    # November is pending.  The late September ticket is an old-month
    # adjustment (+30).  Both legs of the October-ticket correction also
    # land in November's adjustment bucket (-100 +80), so the current-month
    # bucket stays empty and the street nets +10.
    assert final["城东"]["current_grams"] == 0
    assert final["城东"]["adjustment_grams"] == 30_000 - 100_000 + 80_000
    assert final["城东"]["total_grams"] == 10_000


def test_drill_enforces_file_limits(initialized):
    with pytest.raises(ValidationError):
        service.run_drill(
            initialized, [("x.csv", csv_bytes([])) for _ in range(6)]
        )
    with pytest.raises(ValidationError):
        service.run_drill(initialized, [])


def test_drill_requires_initialization(db_path):
    with pytest.raises(Exception):
        service.run_drill(db_path, [("a.csv", csv_bytes([("A1", "2026-10", "城东", 1, 1)]))])


def test_formal_work_during_drill_keeps_both_independent(initialized):
    """A drill reads one snapshot and never writes, so formal uploads and a
    seal performed around it keep working and neither side sees the other's
    trial data."""
    db_path = initialized
    service.upload_batch(
        db_path, "formal.csv", csv_bytes([("A1", "2026-10", "城东", 100, 1)])
    )

    # The drill's input mentions only N1; its snapshot and accounting are
    # anchored to October.
    drill_out = drill(db_path, [("N1", "2026-10", "城南", 40, 1)])
    assert drill_out["pending_month"] == "2026-10"

    # Formal work continues after the read: a real upload then a seal.
    service.upload_batch(
        db_path, "formal2.csv", csv_bytes([("R1", "2026-10", "城北", 25, 1)])
    )
    service.seal_month(db_path, "2026-10")

    state = service.state_view(db_path)
    assert state["current_pending_month"] == "2026-11"
    # The sealed snapshot contains the two formal tickets but never N1.
    snapshot = service.get_snapshot(db_path, "2026-10")
    sealed_streets = {r["street"]: r["total_grams"] for r in snapshot["rows"]}
    assert sealed_streets == {"城东": 100_000, "城北": 25_000}
    assert formal_counts(db_path)["snapshots"] == 1


def test_drill_uses_same_rules_as_formal_engine(initialized):
    """A rejected drill batch would also be rejected by the formal upload."""
    db_path = initialized
    service.upload_batch(
        db_path, "formal.csv", csv_bytes([("A1", "2026-10", "城东", 100, 1)])
    )
    rows = [("B1", "2026-10", "城南", 50, 1), ("A1", "2026-10", "城东", 999, 1)]

    drill_out = drill(db_path, rows)
    assert drill_out["results"][0]["status"] == "rejected"

    with pytest.raises(BatchRejected) as excinfo:
        service.upload_batch(db_path, "same.csv", csv_bytes(rows))
    formal_messages = [d["message"] for d in excinfo.value.details]
    drill_messages = [d["message"] for d in drill_out["results"][0]["details"]]
    assert formal_messages == drill_messages
