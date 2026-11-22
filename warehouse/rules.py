"""Pure intake rule engine shared by the formal ledger and the drill (dry run).

The formal path applies the returned actions against SQLite inside one
``BEGIN IMMEDIATE`` transaction; the drill applies them against in-memory
state.  Both therefore run byte-for-byte identical row-level rules:

* a ticket number has one immutable collection month;
* revisions only move forward -- an older revision, or the current revision
  re-sent with identical content, is a no-op;
* the current revision with changed content rejects the whole batch;
* a newer revision with changed content reverses the old street/weight and
  books the corrected ones;
* a newer revision with identical content only advances the revision number;
* collection months later than the intake month cannot be booked.

The evaluator never performs I/O and never mutates its inputs.  When any row
fails, :class:`BatchRejected` carries every row-level reason and no actions
are returned, so callers can keep their state exactly as it was.
"""

from __future__ import annotations

from typing import Mapping, Sequence

from .errors import BatchRejected

# Action kinds -----------------------------------------------------------
INSERT_TICKET = "insert_ticket"
UPDATE_REVISION = "update_revision"
UPDATE_TICKET = "update_ticket"
BOOK = "book"
REVERSE = "reverse"

# Bottom-table buckets, mirroring the formal ``_table_rows`` CASE branches.
CURRENT = "current_grams"
ADJUSTMENT = "adjustment_grams"


def _bucket(collection_month: str, pending_month: str) -> str:
    return CURRENT if collection_month == pending_month else ADJUSTMENT


def evaluate_batch(
    rows: Sequence[dict],
    tickets: Mapping[str, Mapping],
    pending_month: str,
) -> dict:
    """Classify every parsed CSV row against the currently known tickets.

    ``tickets`` maps ticket number to a mapping exposing
    ``collection_month``, ``current_revision``, ``street`` and
    ``weight_grams`` (a :class:`sqlite3.Row` or a plain dict both work).

    Returns ``{"actions": [...], "counts": {"new", "corrected", "noop"}}``.
    Raises :class:`BatchRejected` with the full list of row errors when at
    least one row is invalid; in that case no actions are emitted.
    """

    seen: dict[str, int] = {}
    duplicates: list[dict] = []
    for row in rows:
        if row["ticket_no"] in seen:
            duplicates.append(
                {
                    "line": row["line"],
                    "ticket_no": row["ticket_no"],
                    "message": (
                        f"单号 {row['ticket_no']} 在同一批次中重复"
                        f"（首次出现在第 {seen[row['ticket_no']]} 行）"
                    ),
                }
            )
        else:
            seen[row["ticket_no"]] = row["line"]

    errors: list[dict] = list(duplicates)
    actions: list[dict] = []
    new_count = corrected_count = noop_count = 0

    for row in rows:
        collection_month = row["collection_month"]
        if collection_month > pending_month:
            errors.append(
                {
                    "line": row["line"],
                    "ticket_no": row["ticket_no"],
                    "message": (
                        f"清运月 {collection_month} 晚于当前待封月 {pending_month}，"
                        "不能提前入账"
                    ),
                }
            )
            continue

        record = tickets.get(row["ticket_no"])
        if record is None:
            actions.append(
                {
                    "kind": INSERT_TICKET,
                    "ticket_no": row["ticket_no"],
                    "collection_month": collection_month,
                    "revision": row["revision"],
                    "street": row["street"],
                    "grams": row["grams"],
                }
            )
            actions.append(
                {
                    "kind": BOOK,
                    "ticket_no": row["ticket_no"],
                    "revision": row["revision"],
                    "collection_month": collection_month,
                    "street": row["street"],
                    "grams": row["grams"],
                    # A new ticket booked into the pending month counts as
                    # current-month weight only when its own collection month
                    # equals that month; older collection months are late
                    # tickets and become old-month adjustments.
                    "bucket": _bucket(collection_month, pending_month),
                }
            )
            new_count += 1
            continue

        record_month = record["collection_month"]
        if record_month != collection_month:
            errors.append(
                {
                    "line": row["line"],
                    "ticket_no": row["ticket_no"],
                    "message": (
                        f"单号 {row['ticket_no']} 的清运月固定为 "
                        f"{record_month}，不能改为 {collection_month}"
                    ),
                }
            )
            continue

        current_revision = int(record["current_revision"])
        if row["revision"] < current_revision:
            # An older version is superseded; keep the current values.
            noop_count += 1
            continue
        if row["revision"] == current_revision:
            if (
                row["street"] == record["street"]
                and row["grams"] == int(record["weight_grams"])
            ):
                noop_count += 1
            else:
                errors.append(
                    {
                        "line": row["line"],
                        "ticket_no": row["ticket_no"],
                        "message": (
                            f"单号 {row['ticket_no']} 提交的修订号 "
                            f"{current_revision} 已是当前版本，但街道或净重与已入账"
                            "内容不一致，整批退回"
                        ),
                    }
                )
            continue

        # A genuinely newer revision.
        if (
            row["street"] == record["street"]
            and row["grams"] == int(record["weight_grams"])
        ):
            actions.append(
                {
                    "kind": UPDATE_REVISION,
                    "ticket_no": row["ticket_no"],
                    "revision": row["revision"],
                }
            )
            noop_count += 1
            continue

        # Both legs of a correction land in the intake (pending) month;
        # their bucket follows the ticket's collection month versus that
        # intake month, so correcting a sealed-month ticket feeds the
        # old-month adjustment, exactly like the formal bottom table.
        correction_bucket = _bucket(collection_month, pending_month)
        actions.append(
            {
                "kind": REVERSE,
                "ticket_no": row["ticket_no"],
                "collection_month": collection_month,
                "street": record["street"],
                "grams": -int(record["weight_grams"]),
                "old_revision": current_revision,
                "bucket": correction_bucket,
            }
        )
        actions.append(
            {
                "kind": BOOK,
                "ticket_no": row["ticket_no"],
                "revision": row["revision"],
                "collection_month": collection_month,
                "street": row["street"],
                "grams": row["grams"],
                "bucket": correction_bucket,
            }
        )
        actions.append(
            {
                "kind": UPDATE_TICKET,
                "ticket_no": row["ticket_no"],
                "revision": row["revision"],
                "street": row["street"],
                "grams": row["grams"],
            }
        )
        corrected_count += 1

    if errors:
        # Nothing is returned: the caller's state stays exactly as it was.
        raise BatchRejected("批次校验未通过，整批退回，未写入任何数据", errors)

    return {
        "actions": actions,
        "counts": {
            "new": new_count,
            "corrected": corrected_count,
            "noop": noop_count,
        },
    }
