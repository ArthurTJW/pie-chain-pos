"""Read-only views of the ledger: stock levels, item history, day checks."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import datetime

from .ledger import Deficit, replay
from .timeutil import end_of_day, norm_date, norm_ts


# An entry recorded more than this long after it happened is shown as a late entry.
LATE_AFTER_MINUTES = 10


def _minutes_between(earlier: str, later: str) -> float:
    return (datetime.fromisoformat(later) - datetime.fromisoformat(earlier)).total_seconds() / 60


def _names(conn: sqlite3.Connection, store_id: int):
    items = {r["id"]: r for r in conn.execute("SELECT * FROM stock_items")}
    locs = {
        r["id"]: r
        for r in conn.execute("SELECT * FROM locations WHERE store_id = ?", (store_id,))
    }
    batches = {
        r["id"]: r
        for r in conn.execute("SELECT * FROM batches WHERE store_id = ?", (store_id,))
    }
    return items, locs, batches


# --------------------------------------------------------------------------
# Stock levels
# --------------------------------------------------------------------------

def stock_report(conn: sqlite3.Connection, store_id: int, as_of=None) -> list[dict]:
    """Stock per item, location and batch, as of a moment (default: everything entered)."""
    until = norm_ts(as_of) if as_of is not None else None
    state = replay(conn, store_id, until=until)
    items, locs, batches = _names(conn, store_id)
    rows = []
    for item_id, loc_id, batch_id, qty in state.nonzero():
        item, loc = items[item_id], locs[loc_id]
        batch = batches.get(batch_id) if batch_id is not None else None
        rows.append({
            "sku": item["sku"],
            "item": item["name"],
            "kind": item["kind"],
            "unit": item["unit"],
            "location": loc["code"],
            "batch_id": batch_id,
            "batch_code": batch["code"] if batch else None,
            "expiry_date": batch["expiry_date"] if batch else None,
            "qty": qty,
            "missing": batch_id is None,  # taken without being in the ledger
        })
    rows.sort(key=lambda r: (r["kind"], r["sku"], r["location"],
                             r["expiry_date"] is None, r["expiry_date"] or "",
                             r["batch_id"] or 0))
    return rows


# --------------------------------------------------------------------------
# Item history
# --------------------------------------------------------------------------

def item_history(conn: sqlite3.Connection, store_id: int, sku: str, as_of=None) -> list[dict]:
    """Every event that touched an item, in the order it happened, with batch allocations."""
    until = norm_ts(as_of) if as_of is not None else None
    item = conn.execute("SELECT * FROM stock_items WHERE sku = ?", (sku,)).fetchone()
    if not item:
        return []
    state = replay(conn, store_id, until=until)
    alloc_by_line: dict[int, list] = {}
    for a in state.allocations:
        alloc_by_line.setdefault(a.line_id, []).append(a)
    reversed_ids = {
        r[0] for r in conn.execute(
            "SELECT reverses_event_id FROM events WHERE store_id = ? "
            "AND reverses_event_id IS NOT NULL", (store_id,))
    }
    _, locs, batches = _names(conn, store_id)

    sql = (
        "SELECT e.*, l.id AS line_id, l.location_id, l.batch_id, l.qty "
        "FROM events e JOIN event_lines l ON l.event_id = e.id "
        "WHERE e.store_id = ? AND l.stock_item_id = ?"
    )
    params: list = [store_id, item["id"]]
    if until is not None:
        sql += " AND e.happened_at <= ?"
        params.append(until)
    sql += " ORDER BY e.happened_at, e.id, l.id"

    out = []
    for r in conn.execute(sql, params):
        allocations = []
        for a in alloc_by_line.get(r["line_id"], []):
            b = batches.get(a.batch_id) if a.batch_id is not None else None
            allocations.append({
                "batch_id": a.batch_id,
                "expiry_date": b["expiry_date"] if b else None,
                "qty": a.qty,
            })
        batch = batches.get(r["batch_id"]) if r["batch_id"] is not None else None
        out.append({
            "event_id": r["id"],
            "type": r["type"],
            "happened_at": r["happened_at"],
            "recorded_at": r["recorded_at"],
            "late_entry": _minutes_between(r["happened_at"], r["recorded_at"]) > LATE_AFTER_MINUTES,
            "reversed": r["id"] in reversed_ids,
            "location": locs[r["location_id"]]["code"],
            "qty": r["qty"],
            "batch_id": r["batch_id"],
            "expiry_date": batch["expiry_date"] if batch else None,
            "allocations": allocations,
            "reason": r["reason"],
            "note": r["note"],
            "details": json.loads(r["details"]) if r["details"] else None,
        })
    return out


# --------------------------------------------------------------------------
# Day check (what close_day enforces)
# --------------------------------------------------------------------------

@dataclass
class DayReport:
    business_date: str
    deficits: list[dict] = field(default_factory=list)
    expiring_today: list[dict] = field(default_factory=list)   # last selling day
    overdue: list[dict] = field(default_factory=list)          # past expiry, still on hand

    @property
    def ok(self) -> bool:
        return not self.deficits

    def to_dict(self) -> dict:
        d = asdict(self)
        d["ok"] = self.ok
        return d


def check_day(conn: sqlite3.Connection, store_id: int, business_date) -> DayReport:
    """Check a trading day as if closing it now.

    deficits:        movements that took stock the ledger didn't have at that
                     moment: usually a missing or wrongly timed bake/portioning
                     entry. These block closing.
    expiring_today:  stock whose last selling day is today (bin if unsold).
    overdue:         stock already past its expiry date and still on hand.
    """
    day = norm_date(business_date)
    state = replay(conn, store_id, until=end_of_day(day))
    items, locs, batches = _names(conn, store_id)
    report = DayReport(business_date=day)

    def describe(d: Deficit) -> dict:
        return {
            "event_id": d.event_id,
            "happened_at": d.happened_at,
            "sku": items[d.stock_item_id]["sku"],
            "item": items[d.stock_item_id]["name"],
            "location": locs[d.location_id]["code"],
            "missing_qty": d.qty,
            "expired_available": d.expired_available,
        }

    report.deficits = [describe(d) for d in state.deficits if d.happened_at[:10] == day]

    for item_id, loc_id, batch_id, qty in state.nonzero():
        if batch_id is None or qty <= 0:
            continue
        expiry = batches[batch_id]["expiry_date"]
        if expiry is None:
            continue
        entry = {
            "sku": items[item_id]["sku"],
            "item": items[item_id]["name"],
            "location": locs[loc_id]["code"],
            "batch_id": batch_id,
            "expiry_date": expiry,
            "qty": qty,
        }
        if expiry == day:
            report.expiring_today.append(entry)
        elif expiry < day:
            report.overdue.append(entry)
    return report


# --------------------------------------------------------------------------
# Portioning log
# --------------------------------------------------------------------------

def portioning_log(conn: sqlite3.Connection, store_id: int, business_date=None) -> list[dict]:
    sql = (
        "SELECT e.id, e.happened_at, e.recorded_at, e.details, "
        "       EXISTS (SELECT 1 FROM events r WHERE r.reverses_event_id = e.id) AS reversed "
        "FROM events e WHERE e.store_id = ? AND e.type = 'portion'"
    )
    params: list = [store_id]
    if business_date is not None:
        sql += " AND substr(e.happened_at, 1, 10) = ?"
        params.append(norm_date(business_date))
    sql += " ORDER BY e.happened_at, e.id"
    return [
        {
            "event_id": r["id"],
            "happened_at": r["happened_at"],
            "recorded_at": r["recorded_at"],
            "reversed": bool(r["reversed"]),
            **json.loads(r["details"]),
        }
        for r in conn.execute(sql, params)
    ]
