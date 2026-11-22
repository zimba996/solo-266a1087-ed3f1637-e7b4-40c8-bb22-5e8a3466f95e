"""The ledger: initialization, batch upload, sealing and snapshot reads.

Rules implemented here
----------------------
* The current pending month is the only month that can be sealed.  All
  bookings land in it: rows whose collection month equals it count as
  current-month weight, older collection months count as old-month
  adjustment.  That is how late tickets and corrections to sealed months
  roll into the following report.
* A ticket number has one immutable collection month.  Its revision only
  moves forward.
* Re-sending an older revision, or the current revision with identical
  content, is a no-op.  Re-sending the current revision with changed
  content rejects the whole batch.  A higher revision is a correction:
  the previously booked version is reversed on its old street and the new
  version is booked on its new street, atomically, into the current
  pending month.
* Sealing freezes a snapshot.  Downloads and repeated seals always return
  that stored snapshot; post-seal corrections never touch it.
* Every mutation is one ``BEGIN IMMEDIATE`` transaction, so uploads and
  seals are serialised by commit order and a failed batch leaves both the
  tickets and the bottom tables exactly as they were.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3

from .csvio import parse_upload
from . import drill as drill_mod
from .errors import (
    AlreadyInitializedError,
    BatchRejected,
    ConflictError,
    NotInitializedError,
    NotFoundError,
    ValidationError,
)
from .rules import (
    BOOK,
    INSERT_TICKET,
    REVERSE,
    UPDATE_REVISION,
    UPDATE_TICKET,
    evaluate_batch,
)
from .storage import read_tx, write_tx
from .utils import InputError, next_month, now_iso, parse_month

# ---------------------------------------------------------------- helpers


def _state_row(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM state WHERE id = 1").fetchone()


def _require_state(conn: sqlite3.Connection) -> sqlite3.Row:
    row = _state_row(conn)
    if row is None:
        raise NotInitializedError("尚未选定首个待封月，请先完成初始化")
    return row


def _sealed_months(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT month, seq, sealed_at, total_grams FROM snapshots ORDER BY seq"
    ).fetchall()


def _table_rows(conn: sqlite3.Connection, month: str) -> list[dict]:
    rows = conn.execute(
        """
        SELECT street,
               COALESCE(SUM(CASE WHEN collection_month = :m THEN grams END), 0)
                   AS current_grams,
               COALESCE(SUM(CASE WHEN collection_month <> :m THEN grams END), 0)
                   AS adjustment_grams
          FROM bookings
         WHERE target_month = :m
         GROUP BY street
         ORDER BY street
        """,
        {"m": month},
    ).fetchall()
    # Every street with any booking in the target month is listed, even if
    # its net is zero: a row silently disappearing would look like a lost
    # ticket to the clerk.  Zero-net streets therefore stay visible.
    return [
        {
            "street": row["street"],
            "current_grams": int(row["current_grams"] or 0),
            "adjustment_grams": int(row["adjustment_grams"] or 0),
            "total_grams": int(row["current_grams"] or 0)
            + int(row["adjustment_grams"] or 0),
        }
        for row in rows
    ]


def _payload(month: str, sealed_at: str | None, rows: list[dict]) -> dict:
    totals = {
        "current_grams": sum(row["current_grams"] for row in rows),
        "adjustment_grams": sum(row["adjustment_grams"] for row in rows),
        "total_grams": sum(row["total_grams"] for row in rows),
    }
    return {
        "schema_version": 1,
        "month": month,
        "sealed_at": sealed_at,
        "rows": rows,
        "street_count": len(rows),
        "totals": totals,
    }


def _load_json(text: str) -> dict:
    return json.loads(text)


def _safe_filename(name: str) -> str:
    base = os.path.basename(name or "").strip() or "upload.csv"
    base = re.sub(r"[\x00-\x1f\x7f]", "", base)
    return base[:200]


def _batch_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "filename": row["filename"],
        "target_month": row["pending_month"],
        "uploaded_at": row["uploaded_at"],
        "row_count": row["row_count"],
        "new_count": row["new_count"],
        "corrected_count": row["corrected_count"],
        "noop_count": row["noop_count"],
        "digest": row["digest"],
    }


# ------------------------------------------------------------ state / init


def state_view(db_path: str) -> dict:
    with read_tx(db_path) as conn:
        state = _state_row(conn)
        if state is None:
            return {
                "initialized": False,
                "first_pending_month": None,
                "current_pending_month": None,
                "sealed_months": [],
                "batches": [],
            }
        sealed = [
            {
                "month": row["month"],
                "seq": row["seq"],
                "sealed_at": row["sealed_at"],
                "total_grams": row["total_grams"],
            }
            for row in _sealed_months(conn)
        ]
        batches = [
            _batch_dict(row)
            for row in conn.execute(
                "SELECT * FROM batches ORDER BY id DESC LIMIT 20"
            ).fetchall()
        ]
        return {
            "initialized": True,
            "first_pending_month": state["first_pending_month"],
            "current_pending_month": state["current_pending_month"],
            "created_at": state["created_at"],
            "updated_at": state["updated_at"],
            "sealed_months": sealed,
            "batches": batches,
        }


def initialize(db_path: str, month: object) -> dict:
    try:
        first = parse_month(month)
    except InputError as exc:
        raise ValidationError(str(exc)) from None
    stamp = now_iso()
    with write_tx(db_path) as conn:
        if _state_row(conn) is not None:
            raise AlreadyInitializedError("已经选定过首个待封月，不能重复初始化")
        conn.execute(
            """
            INSERT INTO state (id, first_pending_month, current_pending_month,
                               created_at, updated_at)
            VALUES (1, ?, ?, ?, ?)
            """,
            (first, first, stamp, stamp),
        )
    return state_view(db_path)


# ------------------------------------------------------------------ upload


def upload_batch(
    db_path: str,
    filename: str,
    data: bytes,
    target_month: object | None = None,
) -> dict:
    # Cheap precondition check so "not initialised" wins over CSV errors.
    with read_tx(db_path) as conn:
        _require_state(conn)

    try:
        rows = parse_upload(data, filename)
        requested_target = parse_month(target_month) if target_month else None
    except InputError as exc:
        raise ValidationError(str(exc)) from None

    digest = hashlib.sha256(data).hexdigest()
    stamp = now_iso()

    with write_tx(db_path) as conn:
        state = _require_state(conn)
        pending = state["current_pending_month"]

        if requested_target is not None:
            if requested_target > pending:
                raise ConflictError(
                    f"批次月份 {requested_target} 尚未开启；当前待封月为 {pending}"
                )
            sealed = {
                row["month"] for row in _sealed_months(conn)
            }
            if requested_target != pending and requested_target not in sealed:
                raise ConflictError(
                    f"批次月份 {requested_target} 既不是当前待封月，也不是已封月"
                )

        seen: dict[str, int] = {}
        for row in rows:
            seen.setdefault(row["ticket_no"], row["line"])

        existing = {}
        ticket_numbers = list(seen)
        # SQLite's default variable limit is high enough for 50k rows on
        # modern builds, but chunk to stay safely under older limits.
        for start in range(0, len(ticket_numbers), 500):
            chunk = ticket_numbers[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            for record in conn.execute(
                f"SELECT * FROM tickets WHERE ticket_no IN ({placeholders})",
                chunk,
            ):
                existing[record["ticket_no"]] = record

        # All row-level rules live in the shared engine, so a drill run and
        # a formal upload of the same CSVs reach identical verdicts.  The
        # evaluation is pure: until it succeeds nothing has been written.
        verdict = evaluate_batch(rows, existing, pending)
        actions = verdict["actions"]
        counts = verdict["counts"]
        new_count = counts["new"]
        corrected_count = counts["corrected"]
        noop_count = counts["noop"]

        # The batch row exists from the start so every booking can point at
        # it directly; counts are filled in before commit.
        batch_cursor = conn.execute(
            """
            INSERT INTO batches (filename, pending_month, uploaded_at,
                                 row_count, new_count, corrected_count,
                                 noop_count, digest)
            VALUES (?, ?, ?, ?, 0, 0, 0, ?)
            """,
            (_safe_filename(filename), pending, stamp, len(rows), digest),
        )
        batch_id = int(batch_cursor.lastrowid)

        for action in actions:
            kind = action["kind"]
            if kind == INSERT_TICKET:
                conn.execute(
                    """
                    INSERT INTO tickets (ticket_no, collection_month,
                                         current_revision, street,
                                         weight_grams, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        action["ticket_no"],
                        action["collection_month"],
                        action["revision"],
                        action["street"],
                        action["grams"],
                        stamp,
                        stamp,
                    ),
                )
            elif kind == UPDATE_REVISION:
                conn.execute(
                    "UPDATE tickets SET current_revision = ?, updated_at = ? "
                    "WHERE ticket_no = ?",
                    (action["revision"], stamp, action["ticket_no"]),
                )
            elif kind == UPDATE_TICKET:
                conn.execute(
                    """
                    UPDATE tickets
                       SET current_revision = ?, street = ?, weight_grams = ?,
                           updated_at = ?
                     WHERE ticket_no = ?
                    """,
                    (
                        action["revision"],
                        action["street"],
                        action["grams"],
                        stamp,
                        action["ticket_no"],
                    ),
                )
            elif kind == BOOK:
                _insert_booking(
                    conn,
                    batch_id=batch_id,
                    ticket_no=action["ticket_no"],
                    revision=action["revision"],
                    collection_month=action["collection_month"],
                    target_month=pending,
                    street=action["street"],
                    grams=action["grams"],
                    kind="book",
                    stamp=stamp,
                )
            elif kind == REVERSE:
                _insert_booking(
                    conn,
                    batch_id=batch_id,
                    ticket_no=action["ticket_no"],
                    revision=action["old_revision"],
                    collection_month=action["collection_month"],
                    target_month=pending,
                    street=action["street"],
                    grams=action["grams"],
                    kind="reverse",
                    stamp=stamp,
                )

        conn.execute(
            """
            UPDATE batches
               SET new_count = ?, corrected_count = ?, noop_count = ?
             WHERE id = ?
            """,
            (new_count, corrected_count, noop_count, batch_id),
        )

        batch = _batch_dict(
            conn.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
        )
        payload = _payload(pending, None, _table_rows(conn, pending))

    return {
        "batch": batch,
        "pending_month": pending,
        "target_month": batch["target_month"],
        "summary": {
            "rows": len(rows),
            "new": new_count,
            "corrected": corrected_count,
            "noop": noop_count,
        },
        "table": payload,
    }


def _insert_booking(
    conn: sqlite3.Connection,
    *,
    batch_id: int | None,
    ticket_no: str,
    revision: int,
    collection_month: str,
    target_month: str,
    street: str,
    grams: int,
    kind: str,
    stamp: str,
) -> None:
    conn.execute(
        """
        INSERT INTO bookings (batch_id, ticket_no, revision, target_month,
                              collection_month, street, grams, kind, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            batch_id,
            ticket_no,
            revision,
            target_month,
            collection_month,
            street,
            grams,
            kind,
            stamp,
        ),
    )


# -------------------------------------------------------------------- drill


DRILL_MAX_FILES = 5
_DRILL_DETAIL_LIMIT = 100


def run_drill(db_path: str, files: list[tuple[str, bytes]]) -> dict:
    """Run an ordered, fully in-memory intake rehearsal.

    ``files`` is the already-ordered list of ``(filename, raw_bytes)``.
    The formal database is opened for one consistent read only: it provides
    the starting pending month, the current values of every ticket the CSVs
    mention and the pending month's per-street bottom-table aggregates.
    Nothing is ever written back, so concurrent formal uploads and seals
    keep working and the drill's accounting stays anchored to the month that
    was pending when the drill started.
    """

    if not files:
        raise ValidationError("请至少选择一份 CSV 再开始演练")
    if len(files) > DRILL_MAX_FILES:
        raise ValidationError(f"一次演练最多选择 {DRILL_MAX_FILES} 份 CSV")

    # Parse every file first: a file that is not a valid batch is itself a
    # rejected drill batch, and the ticket snapshot must cover all files.
    parsed_batches: list[dict] = []
    ticket_numbers: list[str] = []
    for index, (filename, data) in enumerate(files, start=1):
        entry = {"index": index, "filename": _safe_filename(filename)}
        try:
            rows = parse_upload(data, filename)
        except ValidationError as exc:
            entry.update(
                {
                    "status": "rejected",
                    "error": exc.message,
                    "code": exc.code,
                    "details": list(exc.details),
                    "rows": [],
                }
            )
            parsed_batches.append(entry)
            continue
        entry["rows"] = rows
        for row in rows:
            ticket_numbers.append(row["ticket_no"])
        parsed_batches.append(entry)

    with read_tx(db_path) as conn:
        state = _require_state(conn)
        pending = state["current_pending_month"]
        baseline_rows = _table_rows(conn, pending)

        existing: dict[str, dict] = {}
        unique_numbers = list(dict.fromkeys(ticket_numbers))
        for start in range(0, len(unique_numbers), 500):
            chunk = unique_numbers[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            for record in conn.execute(
                f"SELECT * FROM tickets WHERE ticket_no IN ({placeholders})",
                chunk,
            ):
                existing[record["ticket_no"]] = {
                    "ticket_no": record["ticket_no"],
                    "collection_month": record["collection_month"],
                    "current_revision": int(record["current_revision"]),
                    "street": record["street"],
                    "weight_grams": int(record["weight_grams"]),
                }

    # Everything below is pure memory work against copies of the snapshot.
    sim_tickets = dict(existing)
    sim_streets = drill_mod.make_street_table(baseline_rows)
    baseline_table = drill_mod.render_street_table(sim_streets, pending)

    results: list[dict] = []
    accepted = 0
    rejected = 0
    for entry in parsed_batches:
        result = {
            "index": entry["index"],
            "filename": entry["filename"],
            "row_count": len(entry["rows"]),
        }
        if entry.get("status") == "rejected":
            result.update(
                {
                    "status": "rejected",
                    "error": entry["error"],
                    "code": entry["code"],
                    "details": entry["details"][:_DRILL_DETAIL_LIMIT],
                    "detail_count": len(entry["details"]),
                    "details_truncated": len(entry["details"])
                    > _DRILL_DETAIL_LIMIT,
                }
            )
            rejected += 1
            results.append(result)
            continue

        try:
            counts = drill_mod.run_batch(
                entry["rows"], sim_tickets, sim_streets, pending
            )
        except BatchRejected as exc:
            # run_batch evaluates before it mutates, so every trial change
            # of this batch is withdrawn and the next batch starts from the
            # state left by the last accepted one.
            result.update(
                {
                    "status": "rejected",
                    "error": exc.message,
                    "code": exc.code,
                    "details": exc.details[:_DRILL_DETAIL_LIMIT],
                    "detail_count": len(exc.details),
                    "details_truncated": len(exc.details) > _DRILL_DETAIL_LIMIT,
                    "summary": {
                        "rows": len(entry["rows"]),
                        "new": 0,
                        "corrected": 0,
                        "noop": 0,
                    },
                }
            )
            rejected += 1
        else:
            result.update(
                {
                    "status": "accepted",
                    "summary": {
                        "rows": len(entry["rows"]),
                        "new": counts["new"],
                        "corrected": counts["corrected"],
                        "noop": counts["noop"],
                    },
                }
            )
            accepted += 1
        results.append(result)

    final_table = drill_mod.render_street_table(sim_streets, pending)
    return {
        "pending_month": pending,
        "accepted_count": accepted,
        "rejected_count": rejected,
        "batch_count": len(results),
        "results": results,
        "baseline_table": baseline_table,
        "final_table": final_table,
    }


# -------------------------------------------------------------------- seal


def seal_month(db_path: str, month: object) -> tuple[dict, bool]:
    try:
        target = parse_month(month)
    except InputError as exc:
        raise ValidationError(str(exc)) from None

    stamp = now_iso()
    with write_tx(db_path) as conn:
        state = _require_state(conn)
        pending = state["current_pending_month"]

        stored = conn.execute(
            "SELECT seq, sealed_at, payload_json FROM snapshots WHERE month = ?",
            (target,),
        ).fetchone()
        if stored is not None:
            # Re-sealing a sealed month returns the original table and does
            # not move the calendar again.
            return _load_json(stored["payload_json"]), False

        if target > pending:
            raise ConflictError(
                f"不能封存 {target}：当前待封月为 {pending}，只能封存当前待封月"
            )
        if target != pending:
            raise ConflictError(f"{target} 未处于待封状态，无法封存")

        payload = _payload(target, stamp, _table_rows(conn, pending))
        seq = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 AS next FROM snapshots"
        ).fetchone()["next"]
        conn.execute(
            """
            INSERT INTO snapshots (month, seq, sealed_at, total_current_grams,
                                   total_adjustment_grams, total_grams,
                                   payload_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                target,
                seq,
                stamp,
                payload["totals"]["current_grams"],
                payload["totals"]["adjustment_grams"],
                payload["totals"]["total_grams"],
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
            ),
        )
        conn.execute(
            "UPDATE state SET current_pending_month = ?, updated_at = ? WHERE id = 1",
            (next_month(target), stamp),
        )
        return payload, True


# ------------------------------------------------------------------- reads


def get_snapshot(db_path: str, month: object) -> dict | None:
    try:
        target = parse_month(month)
    except InputError as exc:
        raise ValidationError(str(exc)) from None
    with read_tx(db_path) as conn:
        row = conn.execute(
            "SELECT payload_json FROM snapshots WHERE month = ?", (target,)
        ).fetchone()
        return _load_json(row["payload_json"]) if row else None


def month_view(db_path: str, month: object) -> dict:
    try:
        target = parse_month(month)
    except InputError as exc:
        raise ValidationError(str(exc)) from None
    with read_tx(db_path) as conn:
        state = _require_state(conn)
        row = conn.execute(
            "SELECT payload_json FROM snapshots WHERE month = ?", (target,)
        ).fetchone()
        if row is not None:
            payload = _load_json(row["payload_json"])
            return {"status": "sealed", "month": target, "table": payload}
        if target == state["current_pending_month"]:
            payload = _payload(target, None, _table_rows(conn, target))
            return {"status": "pending", "month": target, "table": payload}
        if target > state["current_pending_month"]:
            raise NotFoundError(f"{target} 尚未开启")
        raise NotFoundError(f"{target} 没有封存记录")


def snapshot_csv(db_path: str, month: object):
    from .csvio import snapshot_csv as render

    payload = get_snapshot(db_path, month)
    if payload is None:
        try:
            target = parse_month(month)
        except InputError as exc:
            raise ValidationError(str(exc)) from None
        raise ConflictError(f"{target} 尚未封存，暂无原表可下载")
    return render(payload)


def recent_batches(db_path: str, limit: int = 20) -> list[dict]:
    with read_tx(db_path) as conn:
        return [
            _batch_dict(row)
            for row in conn.execute(
                "SELECT * FROM batches ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        ]
