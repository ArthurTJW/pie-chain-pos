"""The till: ringing up a sale, taking payment, and the day's takings.

A till sale is one atomic unit: the sale record, its lines at the prices valid
at that moment, and one stock event that uses up the stock through the ledger.
Either all of it is saved or none of it is.

The till always accepts a sale, even when the ledger shows no stock: the stock
may not have been entered yet (bakes are typed in at close). The day check
shows any stock a sale took that was never entered.
"""

from __future__ import annotations

import sqlite3
from collections import OrderedDict

from . import catalog, products
from .db import transaction
from .errors import PosError
from .operations import _check_open, _insert_event, _insert_line, _times
from .timeutil import end_of_day, norm_date, now_ts

PAYMENT_METHODS = ("cash", "card")


def complete_sale(
    conn: sqlite3.Connection,
    store_id: int,
    items: list[tuple[str, int]] | dict[str, int],
    *,
    method: str,
    tendered_cents: int | None = None,
    happened_at=None,
    recorded_at=None,
) -> dict:
    """Ring up a sale and return a receipt.

    items:          [(product_code, qty), ...] or {product_code: qty}
    method:         'cash' or 'card'. Card payments happen on the separate card
                    machine; the till only records that the sale was paid by card.
    tendered_cents: cash handed over (cash only). Defaults to the exact amount.
    """
    if method not in PAYMENT_METHODS:
        raise PosError(f"payment method must be one of {', '.join(PAYMENT_METHODS)}")
    pairs = list(items.items()) if isinstance(items, dict) else list(items)
    merged: "OrderedDict[str, int]" = OrderedDict()
    for code, qty in pairs:
        if not isinstance(qty, int) or qty <= 0:
            raise PosError("quantities must be positive whole numbers")
        merged[code] = merged.get(code, 0) + qty
    if not merged:
        raise PosError("the sale is empty")

    if happened_at is None:
        happened_at = now_ts()
        if recorded_at is None:
            recorded_at = happened_at
    h, r = _times(happened_at, recorded_at)

    lines = []
    for code, qty in merged.items():
        product = products.product_by_code(conn, code)
        if not product["active"]:
            raise PosError(f"{code} is not on sale")
        unit = products.price_at(conn, product["id"], h)
        item = conn.execute("SELECT * FROM stock_items WHERE id = ?",
                            (product["stock_item_id"],)).fetchone()
        loc = catalog.location(conn, store_id, item["default_location"])
        lines.append({
            "product": product, "qty": qty, "unit": unit,
            "total": unit * qty, "item": item, "location": loc,
        })
    total = sum(line["total"] for line in lines)
    if total <= 0:
        raise PosError("a sale must have a total above R0.00")

    if method == "card":
        if tendered_cents not in (None, total):
            raise PosError("a card payment is always the exact total")
        tendered = total
    else:
        tendered = total if tendered_cents is None else products.check_price(tendered_cents)
        if tendered < total:
            raise PosError(
                f"not enough cash: {products.fmt_rands(tendered)} for a total of "
                f"{products.fmt_rands(total)}"
            )

    with transaction(conn):
        _check_open(conn, store_id, h)
        event_id = _insert_event(conn, store_id, "sale", h, r, note="till sale")
        for line in lines:
            _insert_line(conn, event_id, line["item"]["id"], line["location"]["id"],
                         -line["qty"] * line["product"]["stock_qty"])
        sale_id = conn.execute(
            "INSERT INTO sales (store_id, stock_event_id, happened_at, recorded_at, "
            "payment_method, total_cents, tendered_cents, change_cents) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (store_id, event_id, h, r, method, total, tendered, tendered - total),
        ).lastrowid
        for line in lines:
            conn.execute(
                "INSERT INTO sale_lines (sale_id, product_id, qty, unit_price_cents, "
                "line_total_cents) VALUES (?, ?, ?, ?, ?)",
                (sale_id, line["product"]["id"], line["qty"], line["unit"], line["total"]),
            )

    return {
        "sale_id": sale_id,
        "stock_event_id": event_id,
        "happened_at": h,
        "method": method,
        "lines": [
            {"code": l["product"]["code"], "name": l["product"]["name"], "qty": l["qty"],
             "unit_price_cents": l["unit"], "line_total_cents": l["total"]}
            for l in lines
        ],
        "total_cents": total,
        "tendered_cents": tendered,
        "change_cents": tendered - total,
    }


def list_sales(conn: sqlite3.Connection, store_id: int, business_date) -> list[dict]:
    day = norm_date(business_date)
    sales = conn.execute(
        "SELECT * FROM sales WHERE store_id = ? AND happened_at BETWEEN ? AND ? "
        "ORDER BY happened_at, id",
        (store_id, f"{day}T00:00:00", end_of_day(day)),
    ).fetchall()
    out = []
    for s in sales:
        lines = conn.execute(
            "SELECT p.code, p.name, l.qty, l.unit_price_cents, l.line_total_cents "
            "FROM sale_lines l JOIN products p ON p.id = l.product_id "
            "WHERE l.sale_id = ? ORDER BY l.id",
            (s["id"],),
        ).fetchall()
        out.append({
            "sale_id": s["id"],
            "happened_at": s["happened_at"],
            "method": s["payment_method"],
            "total_cents": s["total_cents"],
            "tendered_cents": s["tendered_cents"],
            "change_cents": s["change_cents"],
            "lines": [dict(l) for l in lines],
        })
    return out


def day_summary(conn: sqlite3.Connection, store_id: int, business_date) -> dict:
    """Gross sales for a day, split by cash and card and by product."""
    day = norm_date(business_date)
    bounds = (store_id, f"{day}T00:00:00", end_of_day(day))
    totals = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(total_cents), 0) AS gross, "
        "COALESCE(SUM(CASE WHEN payment_method = 'cash' THEN total_cents END), 0) AS cash, "
        "COALESCE(SUM(CASE WHEN payment_method = 'card' THEN total_cents END), 0) AS card "
        "FROM sales WHERE store_id = ? AND happened_at BETWEEN ? AND ?",
        bounds,
    ).fetchone()
    by_product = conn.execute(
        "SELECT p.code, p.name, c.name AS category, SUM(l.qty) AS qty, "
        "SUM(l.line_total_cents) AS total_cents "
        "FROM sales s JOIN sale_lines l ON l.sale_id = s.id "
        "JOIN products p ON p.id = l.product_id JOIN categories c ON c.id = p.category_id "
        "WHERE s.store_id = ? AND s.happened_at BETWEEN ? AND ? "
        "GROUP BY p.id ORDER BY c.id, p.id",
        bounds,
    ).fetchall()
    return {
        "business_date": day,
        "sales": totals["n"],
        "gross_cents": totals["gross"],
        "cash_cents": totals["cash"],
        "card_cents": totals["card"],
        "by_product": [dict(r) for r in by_product],
    }
