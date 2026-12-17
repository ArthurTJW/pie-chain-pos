"""Replaying the ledger.

Stock levels are never stored. `replay` walks every event line in the order the
events *happened* and rebuilds the balance of each (item, location, batch).

Negative lines without a batch (sales, bake inputs, most write-offs) are
allocated here, oldest expiry first, skipping batches that have expired by the
event's date. Because allocation happens at replay time, a bake entered at
18:40 but dated 10:15 automatically supplies a sale made at 12:00.

When a negative line can't be covered, the shortfall is recorded as a
*deficit*: stock was taken that, according to the ledger, wasn't there. During
a trading day that can be normal (the bakes haven't been entered yet); at close
it means an entry is missing or has the wrong time.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field

# Balances are keyed by (stock_item_id, location_id); inside, by batch_id.
# Batch None holds stock that was taken without being there (always <= 0).
Key = tuple[int, int]


@dataclass(frozen=True)
class Deficit:
    event_id: int
    line_id: int
    happened_at: str
    stock_item_id: int
    location_id: int
    qty: int                # how much was missing (positive)
    expired_available: int  # stock that was there but past its expiry date


@dataclass(frozen=True)
class Allocation:
    event_id: int
    line_id: int
    batch_id: int | None    # None = the part that was a deficit
    qty: int                # negative


@dataclass
class LedgerState:
    until: str | None
    balances: dict[Key, dict[int | None, int]] = field(
        default_factory=lambda: defaultdict(lambda: defaultdict(int))
    )
    deficits: list[Deficit] = field(default_factory=list)
    allocations: list[Allocation] = field(default_factory=list)
    events_applied: int = 0

    def on_hand(self, stock_item_id: int, location_id: int | None = None) -> int:
        return sum(
            qty
            for (item, loc), by_batch in self.balances.items()
            if item == stock_item_id and (location_id is None or loc == location_id)
            for qty in by_batch.values()
        )

    def batch_qty(self, stock_item_id: int, location_id: int, batch_id: int) -> int:
        return self.balances[(stock_item_id, location_id)].get(batch_id, 0)

    def nonzero(self):
        """Yield (item, location, batch, qty) for every non-zero balance."""
        for (item, loc), by_batch in self.balances.items():
            for batch, qty in by_batch.items():
                if qty:
                    yield item, loc, batch, qty


def load_expiries(conn: sqlite3.Connection, store_id: int) -> dict[int, str | None]:
    rows = conn.execute(
        "SELECT id, expiry_date FROM batches WHERE store_id = ?", (store_id,)
    )
    return {r["id"]: r["expiry_date"] for r in rows}


def _sellable(expiry: str | None, on_date: str) -> bool:
    return expiry is None or expiry >= on_date


def _fefo_order(batch_id: int, expiry: str | None):
    # Earliest expiry first; batches without expiry last; then oldest batch.
    return (expiry is None, expiry or "", batch_id)


def replay(
    conn: sqlite3.Connection, store_id: int, until: str | None = None
) -> LedgerState:
    """Rebuild stock for a store from its events, up to and including `until`.

    Reversals are corrections, so a reversed event is left out of every replay,
    whenever the reversal itself was recorded.
    """
    expiries = load_expiries(conn, store_id)
    reversed_ids = {
        r[0]
        for r in conn.execute(
            "SELECT reverses_event_id FROM events "
            "WHERE store_id = ? AND reverses_event_id IS NOT NULL",
            (store_id,),
        )
    }
    sql = (
        "SELECT e.id AS event_id, e.happened_at, l.id AS line_id, "
        "       l.stock_item_id, l.location_id, l.batch_id, l.qty "
        "FROM events e JOIN event_lines l ON l.event_id = e.id "
        "WHERE e.store_id = ? AND e.type != 'reversal'"
    )
    params: list = [store_id]
    if until is not None:
        sql += " AND e.happened_at <= ?"
        params.append(until)
    sql += " ORDER BY e.happened_at, e.id, l.id"

    state = LedgerState(until=until)
    seen_events: set[int] = set()
    for row in conn.execute(sql, params):
        if row["event_id"] in reversed_ids:
            continue
        seen_events.add(row["event_id"])
        _apply_line(state, row, expiries)
    state.events_applied = len(seen_events)
    return state


def _apply_line(state: LedgerState, row, expiries: dict[int, str | None]) -> None:
    key = (row["stock_item_id"], row["location_id"])
    by_batch = state.balances[key]
    qty = row["qty"]
    batch_id = row["batch_id"]

    if qty > 0:
        by_batch[batch_id] += qty
        return

    if batch_id is not None:
        before = by_batch[batch_id]
        by_batch[batch_id] = before + qty
        state.allocations.append(
            Allocation(row["event_id"], row["line_id"], batch_id, qty)
        )
        shortfall = min(-qty, -(before + qty)) if before + qty < 0 else 0
        if shortfall > 0:
            _record_deficit(state, row, shortfall, expired_available=0)
        return

    on_date = row["happened_at"][:10]
    needed = -qty
    candidates = sorted(
        (
            b
            for b, q in by_batch.items()
            if b is not None and q > 0 and _sellable(expiries.get(b), on_date)
        ),
        key=lambda b: _fefo_order(b, expiries.get(b)),
    )
    for b in candidates:
        if needed == 0:
            break
        take = min(needed, by_batch[b])
        by_batch[b] -= take
        needed -= take
        state.allocations.append(
            Allocation(row["event_id"], row["line_id"], b, -take)
        )
    if needed > 0:
        by_batch[None] -= needed
        state.allocations.append(
            Allocation(row["event_id"], row["line_id"], None, -needed)
        )
        expired = sum(
            q
            for b, q in by_batch.items()
            if b is not None and q > 0 and not _sellable(expiries.get(b), on_date)
        )
        _record_deficit(state, row, needed, expired_available=expired)


def _record_deficit(state: LedgerState, row, qty: int, expired_available: int) -> None:
    state.deficits.append(
        Deficit(
            event_id=row["event_id"],
            line_id=row["line_id"],
            happened_at=row["happened_at"],
            stock_item_id=row["stock_item_id"],
            location_id=row["location_id"],
            qty=qty,
            expired_available=expired_available,
        )
    )


def pick_batches(
    conn: sqlite3.Connection,
    store_id: int,
    stock_item_id: int,
    location_id: int,
    qty: int,
    at: str,
) -> list[tuple[int, int]]:
    """Choose batches for an explicit allocation (moves, portioning inputs).

    Returns [(batch_id, qty)], oldest expiry first, using stock as of `at`.
    Raises InsufficientStock if there isn't enough sellable stock.
    """
    from .errors import InsufficientStock

    state = replay(conn, store_id, until=at)
    expiries = load_expiries(conn, store_id)
    on_date = at[:10]
    by_batch = state.balances[(stock_item_id, location_id)]
    candidates = sorted(
        (
            b
            for b, q in by_batch.items()
            if b is not None and q > 0 and _sellable(expiries.get(b), on_date)
        ),
        key=lambda b: _fefo_order(b, expiries.get(b)),
    )
    picked: list[tuple[int, int]] = []
    needed = qty
    for b in candidates:
        if needed == 0:
            break
        take = min(needed, by_batch[b])
        picked.append((b, take))
        needed -= take
    if needed > 0:
        available = qty - needed
        raise InsufficientStock(
            f"needed {qty}, only {available} available at {at}"
        )
    return picked
