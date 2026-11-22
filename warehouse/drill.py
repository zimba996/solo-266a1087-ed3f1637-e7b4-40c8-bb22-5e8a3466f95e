"""In-memory drill (dry run) over the same intake rules as the formal ledger.

A drill never writes to the database.  At drill start the caller supplies
only three things taken from the formal ledger at that instant:

* the pending month the drill is booked against -- it is frozen for the
  whole drill, even if a real seal moves the calendar meanwhile;
* the current values of the tickets touched by the drill's CSVs;
* the pending month's bottom-table totals per street.

Individual ledger entries (``bookings``) are deliberately *not* copied: the
simulation keeps the same per-street aggregates the formal bottom table is
built from and applies only the net effect of each batch.  Every successful
batch updates the in-memory state, so later batches see its results; a
rejected batch raises before the state is touched, which is exactly the
"withdraw this batch's trial changes, then try the next one" semantics.
"""

from __future__ import annotations

from .errors import BatchRejected
from .rules import (
    BOOK,
    INSERT_TICKET,
    REVERSE,
    UPDATE_REVISION,
    UPDATE_TICKET,
    evaluate_batch,
)


def make_street_table(baseline_rows: list[dict]) -> dict[str, dict]:
    """Turn formal bottom-table rows into mutable per-street accumulators."""
    return {
        row["street"]: {
            "current_grams": int(row["current_grams"]),
            "adjustment_grams": int(row["adjustment_grams"]),
            # Baseline streets are part of the formal table and stay listed.
            "seen": True,
        }
        for row in baseline_rows
    }


def apply_actions(
    actions: list[dict],
    tickets: dict[str, dict],
    streets: dict[str, dict],
    pending_month: str,
) -> None:
    """Apply one accepted batch's actions to the in-memory state."""

    for action in actions:
        kind = action["kind"]
        if kind == INSERT_TICKET:
            tickets[action["ticket_no"]] = {
                "ticket_no": action["ticket_no"],
                "collection_month": action["collection_month"],
                "current_revision": action["revision"],
                "street": action["street"],
                "weight_grams": action["grams"],
            }
        elif kind == UPDATE_REVISION:
            tickets[action["ticket_no"]]["current_revision"] = action["revision"]
        elif kind == UPDATE_TICKET:
            ticket = tickets[action["ticket_no"]]
            ticket["current_revision"] = action["revision"]
            ticket["street"] = action["street"]
            ticket["weight_grams"] = action["grams"]
        elif kind in (BOOK, REVERSE):
            # The engine decides the bucket: corrections always land in the
            # pending month, ordinary bookings follow their collection month.
            bucket = action["bucket"]
            # Streets that once held a trial booking stay visible even if a
            # later correction nets them to zero -- matching the formal
            # bottom table, where a vanished row would look like a lost
            # ticket.
            street = streets.setdefault(
                action["street"],
                {"current_grams": 0, "adjustment_grams": 0, "seen": True},
            )
            street["seen"] = True
            street[bucket] += int(action["grams"])


def run_batch(
    rows: list[dict],
    tickets: dict[str, dict],
    streets: dict[str, dict],
    pending_month: str,
) -> dict:
    """Try one batch against the simulated state.

    On success the state is updated in place and the counts are returned.
    On rejection the state is untouched and :class:`BatchRejected` carries
    the row-level reasons.
    """

    verdict = evaluate_batch(rows, tickets, pending_month)
    apply_actions(verdict["actions"], tickets, streets, pending_month)
    return verdict["counts"]


def render_street_table(
    streets: dict[str, dict], pending_month: str
) -> dict:
    """Render the simulated aggregates in the same payload shape as the
    formal :func:`service._payload` bottom table."""

    rows = []
    for street in sorted(streets):
        entry = streets[street]
        if not entry.get("seen"):
            continue
        current = int(entry["current_grams"])
        adjustment = int(entry["adjustment_grams"])
        rows.append(
            {
                "street": street,
                "current_grams": current,
                "adjustment_grams": adjustment,
                "total_grams": current + adjustment,
            }
        )
    return {
        "schema_version": 1,
        "month": pending_month,
        "sealed_at": None,
        "rows": rows,
        "street_count": len(rows),
        "totals": {
            "current_grams": sum(row["current_grams"] for row in rows),
            "adjustment_grams": sum(row["adjustment_grams"] for row in rows),
            "total_grams": sum(row["total_grams"] for row in rows),
        },
    }
