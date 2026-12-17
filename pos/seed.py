"""Demo data for a fictional two-store chain, "Flaky Fox Pies". All data is made up.

    python -m pos.seed --db pos.db --reset

Creates the catalog and three trading days ending today. Today's bakes are
entered late (as if typed in from the paper bake sheet at close), and one bake
is deliberately left out, so the day check on the page shows what it catches.
"""

from __future__ import annotations

import argparse
import random
import sqlite3
from datetime import date, timedelta
from pathlib import Path

from . import catalog, products, till
from . import operations as ops
from .db import connect, init_db
from .ledger import load_expiries, replay
from .reports import check_day

STORES = [("MAIN", "Flaky Fox - Main Road"), ("STATION", "Flaky Fox - Station Square")]

PIES = [
    # frozen sku, baked sku, name, box size
    ("PIE-STEAK-FZ", "PIE-STEAK", "Steak & Pepper", 24),
    ("PIE-CHICK-FZ", "PIE-CHICK", "Chicken & Mushroom", 30),
    ("PIE-MINCE-FZ", "PIE-MINCE", "Mince & Cheese", 30),
]

DRINKS = [
    # sku, name, tray size
    ("COLA-500G", "Cola 500ml glass", 24),
    ("ENERGY-ORIG", "Volt Energy Original", 24),
    ("WATER-500", "Still water 500ml", 24),
]


PRODUCTS = [
    # code, name, category, stock item used, price in cents (all made up)
    ("STEAK", "Steak & Pepper pie", "Premium pies", "PIE-STEAK", 4200),
    ("CHICKEN", "Chicken & Mushroom pie", "Classic pies", "PIE-CHICK", 3800),
    ("MINCE", "Mince & Cheese pie", "Classic pies", "PIE-MINCE", 3600),
    ("CHIPS-R", "Chips, regular", "Chips", "CHIPS-REG", 2000),
    ("CHIPS-L", "Chips, large", "Chips", "CHIPS-LRG", 2600),
    ("COLA", "Cola 500ml glass", "Glass bottles", "COLA-500G", 1600),
    ("ENERGY", "Volt Energy Original", "Energy", "ENERGY-ORIG", 2400),
    ("WATER", "Still water 500ml", "Water", "WATER-500", 1200),
]
PRODUCT_FOR_STOCK = {stock: code for code, _, _, stock, _ in PRODUCTS}


def seed_catalog(conn: sqlite3.Connection, valid_from: str = "2020-01-01T00:00:00") -> None:
    for code, name in STORES:
        catalog.add_store(conn, code, name)

    for frozen_sku, baked_sku, name, box in PIES:
        catalog.add_item(conn, frozen_sku, f"{name} (frozen)", "frozen_pie",
                         default_location="freezer")
        catalog.add_item(conn, baked_sku, f"{name} (baked)", "baked_pie",
                         default_location="display", sellable_days=2)
        catalog.add_bake_recipe(conn, frozen_sku, baked_sku)
        catalog.set_pack_size(conn, frozen_sku, "box", box, valid_from)

    catalog.add_item(conn, "CHIPS-BAG-2500", "Frozen chips 2.5 kg bag", "chip_bag",
                     default_location="freezer", bag_weight_g=2500)
    catalog.add_item(conn, "CHIPS-BAG-2000", "Frozen chips 2 kg bag", "chip_bag",
                     default_location="freezer", bag_weight_g=2000)
    catalog.set_pack_size(conn, "CHIPS-BAG-2500", "box", 6, valid_from)
    catalog.add_item(conn, "CHIPS-OPEN", "Frozen chips, opened bag", "opened_bag",
                     unit="g", default_location="freezer")
    # Standard weights come from the shop's rule: 10 regular or 8 large per 2.5 kg.
    catalog.add_item(conn, "CHIPS-REG", "Chip portion, regular", "chip_portion",
                     default_location="freezer", standard_weight_mg=250_000)
    catalog.add_item(conn, "CHIPS-LRG", "Chip portion, large", "chip_portion",
                     default_location="freezer", standard_weight_mg=312_500)

    for sku, name, tray in DRINKS:
        catalog.add_item(conn, sku, name, "drink", default_location="fridge")
        catalog.set_pack_size(conn, sku, "tray", tray, valid_from)
    catalog.add_item(conn, "EMPTY-500G", "Empty 500ml glass bottle", "empty_bottle",
                     default_location="storage")

    for category in ("Classic pies", "Premium pies", "Chips", "Glass bottles", "Energy", "Water"):
        products.add_category(conn, category)
    for code, name, category, stock_sku, price in PRODUCTS:
        products.add_product(conn, code, name, category=category, stock_sku=stock_sku,
                             price_cents=price, valid_from=valid_from)


def _ts(day: date, hhmm: str) -> str:
    return f"{day.isoformat()}T{hhmm}:00"


def _on_hand(conn: sqlite3.Connection, store_id: int, sku: str, at: str) -> int:
    """Sellable stock of an item at a moment (all locations, unexpired batches)."""
    item = catalog.item_by_sku(conn, sku)
    loc = catalog.location(conn, store_id, item["default_location"])
    state = replay(conn, store_id, until=at)
    expiries = load_expiries(conn, store_id)
    return sum(
        qty
        for batch, qty in state.balances[(item["id"], loc["id"])].items()
        if batch is not None and qty > 0
        and (expiries.get(batch) is None or expiries[batch] >= at[:10])
    )


def _ring_up(conn, store_id, basket, at, rng) -> None:
    if rng.random() < 0.55:
        till.complete_sale(conn, store_id, basket, method="card", happened_at=at, recorded_at=at)
        return
    total = sum(products.price_at(conn, products.product_by_code(conn, c)["id"], at) * q
                for c, q in basket.items())
    note = next((n for n in (5000, 10000, 20000) if n >= total), total)
    tendered = rng.choice([total, -(-total // 1000) * 1000, note])
    till.complete_sale(conn, store_id, basket, method="cash", tendered_cents=tendered,
                       happened_at=at, recorded_at=at)


def seed_demo(conn: sqlite3.Connection, today: date | None = None, rng_seed: int = 7) -> None:
    today = today or date.today()
    rng = random.Random(rng_seed)
    days = [today - timedelta(days=2), today - timedelta(days=1), today]
    store_ids = {code: catalog.store_by_code(conn, code)["id"] for code, _ in STORES}

    for code, store_id in store_ids.items():
        scale = 1.0 if code == "MAIN" else 0.6
        d0 = days[0]

        # Deliveries on the first morning.
        for frozen_sku, _, _, _ in PIES:
            ops.receive(conn, store_id, frozen_sku, happened_at=_ts(d0, "07:30"),
                        recorded_at=_ts(d0, "07:40"), packs={"box": 3},
                        expiry_date=d0 + timedelta(days=90), batch_code=f"F{d0:%m%d}")
        ops.receive(conn, store_id, "CHIPS-BAG-2500", happened_at=_ts(d0, "07:35"),
                    recorded_at=_ts(d0, "07:40"), packs={"box": 2},
                    expiry_date=d0 + timedelta(days=180))
        ops.receive(conn, store_id, "CHIPS-BAG-2000", happened_at=_ts(d0, "07:35"),
                    recorded_at=_ts(d0, "07:40"), loose=3,
                    expiry_date=d0 + timedelta(days=150))
        for sku, _, _ in DRINKS:
            ops.receive(conn, store_id, sku, happened_at=_ts(d0, "07:45"),
                        recorded_at=_ts(d0, "07:50"), packs={"tray": 2}, location="storage",
                        expiry_date=d0 + timedelta(days=200))
            ops.move(conn, store_id, sku, 12, from_location="storage", to_location="fridge",
                     happened_at=_ts(d0, "07:55"), recorded_at=_ts(d0, "07:56"))

        for i, day in enumerate(days):
            is_today = day == today
            close = _ts(day, "17:45")

            # Bakes: written on the paper sheet, typed in at close.
            bakes = [("09:15", "PIE-STEAK-FZ", 12), ("09:20", "PIE-CHICK-FZ", 15),
                     ("09:25", "PIE-MINCE-FZ", 10), ("12:30", "PIE-CHICK-FZ", 10)]
            for hhmm, sku, qty in bakes:
                if is_today and code == "MAIN" and hhmm == "09:25":
                    continue  # deliberately forgotten: the day check will flag it
                ops.bake(conn, store_id, sku, max(1, round(qty * scale)),
                         happened_at=_ts(day, hhmm), recorded_at=close)

            # Chips portioned in the morning, also entered at close.
            ops.portion(conn, store_id, happened_at=_ts(day, "08:45"), recorded_at=close,
                        bags={"CHIPS-BAG-2500": 1}, portions={"CHIPS-REG": 6, "CHIPS-LRG": 2},
                        leftover_g=320 if i != 1 else 0)

            # Customers through the day, rung up on the till. Demand is capped
            # at what's on hand, except for the forgotten bake, whose sales
            # must show up as missing stock.
            for hhmm in ("10:05", "11:20", "12:10", "12:45", "13:30", "15:10", "16:40"):
                at = _ts(day, hhmm)
                basket: dict[str, int] = {}
                for _, baked_sku, _, _ in PIES:
                    want = rng.randint(0, 3) if scale == 1.0 else rng.randint(0, 2)
                    forgotten = is_today and code == "MAIN" and baked_sku == "PIE-MINCE"
                    qty = want if forgotten else min(want, _on_hand(conn, store_id, baked_sku, at))
                    if qty:
                        basket[PRODUCT_FOR_STOCK[baked_sku]] = qty
                chips = "CHIPS-LRG" if rng.random() < 0.3 else "CHIPS-REG"
                if rng.random() < 0.6 and _on_hand(conn, store_id, chips, at) > 0:
                    basket[PRODUCT_FOR_STOCK[chips]] = 1
                for sku, _, _ in DRINKS:
                    if rng.random() < 0.4 and _on_hand(conn, store_id, sku, at) > 0:
                        basket[PRODUCT_FOR_STOCK[sku]] = 1
                if basket:
                    _ring_up(conn, store_id, basket, at, rng)

            if i == 1:
                ops.write_off(conn, store_id, "PIE-STEAK", 1, reason="dropped",
                              happened_at=_ts(day, "13:05"), recorded_at=_ts(day, "13:06"))

            if not is_today:
                # Bin baked pies on their last selling day, then close.
                report = check_day(conn, store_id, day)
                for entry in report.expiring_today:
                    if entry["sku"].startswith("PIE-"):
                        ops.write_off(conn, store_id, entry["sku"], entry["qty"],
                                      reason="expired (day-old, unsold)",
                                      batch_id=entry["batch_id"],
                                      happened_at=_ts(day, "17:50"), recorded_at=_ts(day, "17:50"))
                ops.close_day(conn, store_id, day, closed_at=_ts(day, "18:00"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default="pos.db")
    parser.add_argument("--reset", action="store_true", help="delete the database first")
    args = parser.parse_args()
    path = Path(args.db)
    if args.reset and path.exists():
        path.unlink()
    conn = connect(path)
    init_db(conn)
    if conn.execute("SELECT COUNT(*) FROM stores").fetchone()[0]:
        raise SystemExit(f"{path} already has data; use --reset to start again")
    seed_catalog(conn)
    seed_demo(conn)
    print(f"Seeded {path}")


if __name__ == "__main__":
    main()
