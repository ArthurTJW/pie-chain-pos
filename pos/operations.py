"""Everything that changes stock. Each function writes one event atomically.

Every operation takes `happened_at` (when it happened in the shop) and an
optional `recorded_at` (when it was entered; defaults to now). Entering a bake
at close with the time from the paper bake sheet is just a call with an earlier
`happened_at`.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta
from fractions import Fraction

from . import catalog
from .db import transaction
from .errors import ClosedDayError, DayNotBalanced, NotFound, PosError
from .ledger import load_expiries, pick_batches, replay
from .reports import DayReport, check_day
from .timeutil import business_date, norm_date, norm_ts, now_ts


# --------------------------------------------------------------------------
# Internal helpers
# --------------------------------------------------------------------------

def _times(happened_at, recorded_at) -> tuple[str, str]:
    h = norm_ts(happened_at)
    r = norm_ts(recorded_at) if recorded_at is not None else now_ts()
    if h > r:
        raise PosError(f"happened_at {h} is after recorded_at {r}")
    return h, r


def _check_open(conn: sqlite3.Connection, store_id: int, happened_at: str) -> None:
    day = business_date(happened_at)
    row = conn.execute(
        "SELECT 1 FROM closed_days WHERE store_id = ? AND business_date = ?",
        (store_id, day),
    ).fetchone()
    if row:
        raise ClosedDayError(f"{day} is already closed for this store")


def _insert_event(
    conn, store_id, type_, happened_at, recorded_at,
    reason=None, note=None, details=None, reverses_event_id=None,
) -> int:
    cur = conn.execute(
        "INSERT INTO events (store_id, type, happened_at, recorded_at, reason, "
        "note, details, reverses_event_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            store_id, type_, happened_at, recorded_at, reason, note,
            json.dumps(details) if details is not None else None,
            reverses_event_id,
        ),
    )
    return cur.lastrowid


def _insert_batch(conn, item_id, store_id, event_id, expiry_date, code=None, parent=None) -> int:
    cur = conn.execute(
        "INSERT INTO batches (stock_item_id, store_id, code, expiry_date, "
        "created_event_id, parent_batch_id) VALUES (?, ?, ?, ?, ?, ?)",
        (item_id, store_id, code, expiry_date, event_id, parent),
    )
    return cur.lastrowid


def _insert_line(conn, event_id, item_id, location_id, qty, batch_id=None) -> None:
    conn.execute(
        "INSERT INTO event_lines (event_id, stock_item_id, location_id, batch_id, qty) "
        "VALUES (?, ?, ?, ?, ?)",
        (event_id, item_id, location_id, batch_id, qty),
    )


def _positive(qty: int, what: str = "quantity") -> int:
    if not isinstance(qty, int) or qty <= 0:
        raise PosError(f"{what} must be a positive whole number")
    return qty


# --------------------------------------------------------------------------
# Receiving
# --------------------------------------------------------------------------

def receive(
    conn: sqlite3.Connection,
    store_id: int,
    sku: str,
    *,
    happened_at,
    expiry_date=None,
    packs: dict[str, int] | None = None,
    loose: int = 0,
    location: str | None = None,
    batch_code: str | None = None,
    recorded_at=None,
    note: str | None = None,
) -> int:
    """Receive a delivery as one new batch. Quantity = packs x pack size + loose."""
    h, r = _times(happened_at, recorded_at)
    item = catalog.item_by_sku(conn, sku)
    loc = catalog.location(conn, store_id, location or item["default_location"])
    packs = packs or {}
    units = 0
    for pack_name, count in packs.items():
        if count < 0:
            raise PosError("pack counts can't be negative")
        units += count * catalog.pack_units(conn, item["id"], pack_name, h)
    if loose < 0:
        raise PosError("loose quantity can't be negative")
    units += loose
    _positive(units, "received quantity")
    expiry = norm_date(expiry_date) if expiry_date is not None else None

    with transaction(conn):
        _check_open(conn, store_id, h)
        event_id = _insert_event(
            conn, store_id, "receive", h, r, note=note,
            details={"packs": packs, "loose": loose, "units": units},
        )
        batch_id = _insert_batch(conn, item["id"], store_id, event_id, expiry, batch_code)
        _insert_line(conn, event_id, item["id"], loc["id"], units, batch_id)
    return event_id


# --------------------------------------------------------------------------
# Sales and write-offs
# --------------------------------------------------------------------------

def sell(
    conn: sqlite3.Connection,
    store_id: int,
    sku: str,
    qty: int,
    *,
    happened_at,
    location: str | None = None,
    recorded_at=None,
    note: str | None = None,
) -> int:
    """Take stock for a sale. The batch is chosen at replay time, oldest expiry first.

    A sale is always accepted, even if the ledger shows no stock: the stock may
    simply not have been entered yet (bakes entered at close). Missing stock
    shows up as a deficit in `check_day`.
    """
    _positive(qty)
    h, r = _times(happened_at, recorded_at)
    item = catalog.item_by_sku(conn, sku)
    loc = catalog.location(conn, store_id, location or item["default_location"])
    with transaction(conn):
        _check_open(conn, store_id, h)
        event_id = _insert_event(conn, store_id, "sale", h, r, note=note)
        _insert_line(conn, event_id, item["id"], loc["id"], -qty)
    return event_id


def write_off(
    conn: sqlite3.Connection,
    store_id: int,
    sku: str,
    qty: int,
    *,
    reason: str,
    happened_at,
    location: str | None = None,
    batch_id: int | None = None,
    recorded_at=None,
    note: str | None = None,
) -> int:
    """Remove stock with a reason (expired, damaged, dropped...).

    Give `batch_id` to write off a specific batch, such as expired day-old pies;
    otherwise the oldest sellable stock is used.
    """
    _positive(qty)
    if not reason or not reason.strip():
        raise PosError("a write-off needs a reason")
    h, r = _times(happened_at, recorded_at)
    item = catalog.item_by_sku(conn, sku)
    loc = catalog.location(conn, store_id, location or item["default_location"])
    if batch_id is not None:
        b = conn.execute(
            "SELECT stock_item_id, store_id FROM batches WHERE id = ?", (batch_id,)
        ).fetchone()
        if not b or b["stock_item_id"] != item["id"] or b["store_id"] != store_id:
            raise NotFound(f"batch {batch_id} is not a {sku} batch in this store")
    with transaction(conn):
        _check_open(conn, store_id, h)
        event_id = _insert_event(conn, store_id, "write_off", h, r, reason=reason.strip(), note=note)
        _insert_line(conn, event_id, item["id"], loc["id"], -qty, batch_id)
    return event_id


# --------------------------------------------------------------------------
# Moving stock between locations (e.g. storage -> fridge)
# --------------------------------------------------------------------------

def move(
    conn: sqlite3.Connection,
    store_id: int,
    sku: str,
    qty: int,
    *,
    from_location: str,
    to_location: str,
    happened_at,
    recorded_at=None,
    note: str | None = None,
) -> int:
    """Move stock between locations, keeping each unit's batch and expiry."""
    _positive(qty)
    if from_location == to_location:
        raise PosError("from and to locations are the same")
    h, r = _times(happened_at, recorded_at)
    item = catalog.item_by_sku(conn, sku)
    src = catalog.location(conn, store_id, from_location)
    dst = catalog.location(conn, store_id, to_location)
    with transaction(conn):
        _check_open(conn, store_id, h)
        picked = pick_batches(conn, store_id, item["id"], src["id"], qty, h)
        event_id = _insert_event(conn, store_id, "move", h, r, note=note)
        for batch_id, take in picked:
            _insert_line(conn, event_id, item["id"], src["id"], -take, batch_id)
            _insert_line(conn, event_id, item["id"], dst["id"], take, batch_id)
    return event_id


# --------------------------------------------------------------------------
# Conversions: baking and chip portioning
# --------------------------------------------------------------------------

def bake(
    conn: sqlite3.Connection,
    store_id: int,
    frozen_sku: str,
    qty: int,
    *,
    happened_at,
    recorded_at=None,
    note: str | None = None,
) -> int:
    """Bake frozen pies: frozen stock goes down, a new baked batch appears.

    The baked batch can be sold until close of day N + sellable_days - 1
    (sellable_days = 2 means: baked today, last sold tomorrow).
    """
    _positive(qty)
    h, r = _times(happened_at, recorded_at)
    frozen = catalog.item_by_sku(conn, frozen_sku)
    baked = catalog.baked_item_for(conn, frozen["id"])
    src = catalog.location(conn, store_id, frozen["default_location"])
    dst = catalog.location(conn, store_id, baked["default_location"])
    expiry = (
        date.fromisoformat(business_date(h)) + timedelta(days=baked["sellable_days"] - 1)
    ).isoformat()
    with transaction(conn):
        _check_open(conn, store_id, h)
        event_id = _insert_event(conn, store_id, "bake", h, r, note=note)
        batch_id = _insert_batch(conn, baked["id"], store_id, event_id, expiry)
        _insert_line(conn, event_id, frozen["id"], src["id"], -qty)
        _insert_line(conn, event_id, baked["id"], dst["id"], qty, batch_id)
    return event_id


def portion(
    conn: sqlite3.Connection,
    store_id: int,
    *,
    happened_at,
    portions: dict[str, int],
    bags: dict[str, int] | None = None,
    from_opened_g: int = 0,
    leftover_g: int = 0,
    location: str = "freezer",
    recorded_at=None,
    note: str | None = None,
) -> int:
    """Portion frozen chips.

    bags:          sealed bags opened, by SKU, e.g. {"CHIPS-BAG-2500": 1}
    from_opened_g: grams taken from already-opened bags
    portions:      portions made, by SKU, e.g. {"CHIPS-REG": 6, "CHIPS-LRG": 2}
    leftover_g:    weight of what's left; it becomes an opened bag

    Portions and the leftover keep the earliest expiry of the chips used.
    Yield = expected grams for the portions made / grams actually used.
    """
    bags = {k: v for k, v in (bags or {}).items() if v}
    portions = {k: v for k, v in portions.items() if v}
    if not portions:
        raise PosError("record at least one portion")
    if not bags and from_opened_g <= 0:
        raise PosError("portioning needs chips: open a bag or use an opened bag")
    if from_opened_g < 0 or leftover_g < 0:
        raise PosError("weights can't be negative")
    h, r = _times(happened_at, recorded_at)
    loc = catalog.location(conn, store_id, location)

    bag_items = []
    grams_in = from_opened_g
    for sku, count in bags.items():
        _positive(count, "bag count")
        item = catalog.item_by_sku(conn, sku)
        if item["kind"] != "chip_bag":
            raise PosError(f"{sku} is not a chip bag")
        bag_items.append((item, count))
        grams_in += count * item["bag_weight_g"]

    portion_items = []
    expected_mg = 0
    for sku, count in portions.items():
        _positive(count, "portion count")
        item = catalog.item_by_sku(conn, sku)
        if item["kind"] != "chip_portion":
            raise PosError(f"{sku} is not a chip portion")
        portion_items.append((item, count))
        expected_mg += count * item["standard_weight_mg"]

    if leftover_g >= grams_in:
        raise PosError(f"leftover ({leftover_g} g) must be less than chips used ({grams_in} g)")
    grams_used = grams_in - leftover_g
    opened = catalog.opened_bag_item(conn)
    yield_ratio = Fraction(expected_mg, grams_used * 1000)

    with transaction(conn):
        _check_open(conn, store_id, h)
        expiries = load_expiries(conn, store_id)
        consumed: list[tuple[int, int, int]] = []  # (item_id, batch_id, qty)
        for item, count in bag_items:
            for batch_id, take in pick_batches(conn, store_id, item["id"], loc["id"], count, h):
                consumed.append((item["id"], batch_id, take))
        if from_opened_g:
            for batch_id, take in pick_batches(conn, store_id, opened["id"], loc["id"], from_opened_g, h):
                consumed.append((opened["id"], batch_id, take))

        dated = [expiries[b] for _, b, _ in consumed if expiries.get(b)]
        out_expiry = min(dated) if dated else None
        parent = consumed[0][1] if consumed else None

        details = {
            "grams_in": grams_in,
            "grams_used": grams_used,
            "leftover_g": leftover_g,
            "expected_g": round(expected_mg / 1000, 1),
            "yield_pct": round(float(yield_ratio) * 100, 1),
            "portions": portions,
            "bags": bags,
            "from_opened_g": from_opened_g,
        }
        event_id = _insert_event(conn, store_id, "portion", h, r, note=note, details=details)
        for item_id, batch_id, take in consumed:
            _insert_line(conn, event_id, item_id, loc["id"], -take, batch_id)
        for item, count in portion_items:
            batch_id = _insert_batch(conn, item["id"], store_id, event_id, out_expiry, parent=parent)
            _insert_line(conn, event_id, item["id"], loc["id"], count, batch_id)
        if leftover_g:
            batch_id = _insert_batch(conn, opened["id"], store_id, event_id, out_expiry, parent=parent)
            _insert_line(conn, event_id, opened["id"], loc["id"], leftover_g, batch_id)
    return event_id


# --------------------------------------------------------------------------
# Corrections and closing
# --------------------------------------------------------------------------

def reverse(
    conn: sqlite3.Connection,
    store_id: int,
    event_id: int,
    *,
    reason: str,
    recorded_at=None,
) -> int:
    """Cancel an event that was entered by mistake. The original stays in the ledger."""
    if not reason or not reason.strip():
        raise PosError("a reversal needs a reason")
    r = norm_ts(recorded_at) if recorded_at is not None else now_ts()
    original = conn.execute(
        "SELECT * FROM events WHERE id = ? AND store_id = ?", (event_id, store_id)
    ).fetchone()
    if not original:
        raise NotFound(f"event {event_id} not found in this store")
    if original["type"] == "reversal":
        raise PosError("a reversal can't be reversed; enter the event again instead")
    if conn.execute("SELECT 1 FROM sales WHERE stock_event_id = ?", (event_id,)).fetchone():
        raise PosError(
            "this stock event belongs to a till sale; till sales need a refund or void "
            "(not built yet), which reverses the money as well as the stock"
        )
    with transaction(conn):
        _check_open(conn, store_id, original["happened_at"])
        if conn.execute(
            "SELECT 1 FROM events WHERE reverses_event_id = ?", (event_id,)
        ).fetchone():
            raise PosError(f"event {event_id} is already reversed")
        return _insert_event(
            conn, store_id, "reversal", r, r, reason=reason.strip(),
            reverses_event_id=event_id,
        )


def close_day(
    conn: sqlite3.Connection, store_id: int, business_date_, *, closed_at=None
) -> DayReport:
    """Close a trading day. Refused if any movement took stock that wasn't there."""
    day = norm_date(business_date_)
    closed = norm_ts(closed_at) if closed_at is not None else now_ts()
    with transaction(conn):
        _check_open(conn, store_id, f"{day}T00:00:00")
        report = check_day(conn, store_id, day)
        if report.deficits:
            raise DayNotBalanced(report)
        conn.execute(
            "INSERT INTO closed_days (store_id, business_date, closed_at) VALUES (?, ?, ?)",
            (store_id, day, closed),
        )
    return report


__all__ = [
    "receive", "sell", "write_off", "move", "bake", "portion",
    "reverse", "close_day", "replay",
]
