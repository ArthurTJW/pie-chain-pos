"""Stores, locations, stock items, pack sizes and bake recipes."""

from __future__ import annotations

import sqlite3

from .db import transaction
from .errors import NotFound, PosError
from .timeutil import norm_ts

DEFAULT_LOCATIONS = {
    "freezer": "Freezer",
    "display": "Warmer / display",
    "fridge": "Drinks fridge",
    "storage": "Storage",
}


# --------------------------------------------------------------------------
# Lookups
# --------------------------------------------------------------------------

def store_by_code(conn: sqlite3.Connection, code: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM stores WHERE code = ?", (code,)).fetchone()
    if not row:
        raise NotFound(f"unknown store {code!r}")
    return row


def item_by_sku(conn: sqlite3.Connection, sku: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM stock_items WHERE sku = ?", (sku,)).fetchone()
    if not row:
        raise NotFound(f"unknown stock item {sku!r}")
    return row


def location(conn: sqlite3.Connection, store_id: int, code: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM locations WHERE store_id = ? AND code = ?", (store_id, code)
    ).fetchone()
    if not row:
        raise NotFound(f"store has no location {code!r}")
    return row


def pack_units(conn: sqlite3.Connection, item_id: int, pack_name: str, at: str) -> int:
    """Units in a pack, using the pack size that was valid at `at`."""
    row = conn.execute(
        "SELECT units FROM pack_sizes WHERE stock_item_id = ? AND name = ? "
        "AND valid_from <= ? ORDER BY valid_from DESC LIMIT 1",
        (item_id, pack_name, at),
    ).fetchone()
    if not row:
        raise NotFound(f"no {pack_name!r} pack size for this item at {at}")
    return row["units"]


def baked_item_for(conn: sqlite3.Connection, frozen_item_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT s.* FROM bake_recipes r JOIN stock_items s ON s.id = r.baked_item_id "
        "WHERE r.frozen_item_id = ?",
        (frozen_item_id,),
    ).fetchone()
    if not row:
        raise NotFound("this item has no bake recipe (is it a frozen pie?)")
    return row


def opened_bag_item(conn: sqlite3.Connection) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM stock_items WHERE kind = 'opened_bag' ORDER BY id LIMIT 1"
    ).fetchone()
    if not row:
        raise NotFound("no opened-bag stock item is set up")
    return row


# --------------------------------------------------------------------------
# Setup
# --------------------------------------------------------------------------

def add_store(conn: sqlite3.Connection, code: str, name: str,
              locations: dict[str, str] | None = None) -> int:
    with transaction(conn):
        store_id = conn.execute(
            "INSERT INTO stores (code, name) VALUES (?, ?)", (code, name)
        ).lastrowid
        for loc_code, loc_name in (locations or DEFAULT_LOCATIONS).items():
            conn.execute(
                "INSERT INTO locations (store_id, code, name) VALUES (?, ?, ?)",
                (store_id, loc_code, loc_name),
            )
    return store_id


def add_item(
    conn: sqlite3.Connection,
    sku: str,
    name: str,
    kind: str,
    *,
    unit: str = "each",
    default_location: str,
    bag_weight_g: int | None = None,
    standard_weight_mg: int | None = None,
    sellable_days: int | None = None,
) -> int:
    with transaction(conn):
        return conn.execute(
            "INSERT INTO stock_items (sku, name, kind, unit, default_location, "
            "bag_weight_g, standard_weight_mg, sellable_days) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (sku, name, kind, unit, default_location, bag_weight_g,
             standard_weight_mg, sellable_days),
        ).lastrowid


def set_pack_size(conn: sqlite3.Connection, sku: str, name: str, units: int,
                  valid_from) -> None:
    """Set a pack size from a moment on. Earlier records keep their quantities."""
    if units <= 0:
        raise PosError("a pack must hold at least one unit")
    item = item_by_sku(conn, sku)
    with transaction(conn):
        conn.execute(
            "INSERT INTO pack_sizes (stock_item_id, name, units, valid_from) VALUES (?, ?, ?, ?)",
            (item["id"], name, units, norm_ts(valid_from)),
        )


def add_bake_recipe(conn: sqlite3.Connection, frozen_sku: str, baked_sku: str) -> None:
    frozen = item_by_sku(conn, frozen_sku)
    baked = item_by_sku(conn, baked_sku)
    if frozen["kind"] != "frozen_pie" or baked["kind"] != "baked_pie":
        raise PosError("a bake recipe turns a frozen pie into a baked pie")
    with transaction(conn):
        conn.execute(
            "INSERT INTO bake_recipes (frozen_item_id, baked_item_id) VALUES (?, ?)",
            (frozen["id"], baked["id"]),
        )
