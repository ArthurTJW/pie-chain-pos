"""Products (what customers buy), their categories and their prices.

Money is always in cents. Prices must be multiples of 10c.
"""

from __future__ import annotations

import sqlite3

from . import catalog
from .db import transaction
from .errors import NotFound, PosError
from .timeutil import norm_ts


def check_price(cents: int) -> int:
    if not isinstance(cents, int) or cents < 0:
        raise PosError("a price must be zero or more, in cents")
    if cents % 10:
        raise PosError(f"R{cents / 100:.2f} is not a multiple of 10c")
    return cents


def fmt_rands(cents: int) -> str:
    return f"R{cents / 100:,.2f}"


def add_category(conn: sqlite3.Connection, name: str) -> int:
    with transaction(conn):
        return conn.execute("INSERT INTO categories (name) VALUES (?)", (name,)).lastrowid


def add_product(
    conn: sqlite3.Connection,
    code: str,
    name: str,
    *,
    category: str,
    stock_sku: str,
    price_cents: int,
    stock_qty: int = 1,
    valid_from="2020-01-01T00:00:00",
) -> int:
    check_price(price_cents)
    cat = conn.execute("SELECT id FROM categories WHERE name = ?", (category,)).fetchone()
    if not cat:
        raise NotFound(f"unknown category {category!r}")
    item = catalog.item_by_sku(conn, stock_sku)
    with transaction(conn):
        product_id = conn.execute(
            "INSERT INTO products (code, name, category_id, stock_item_id, stock_qty) "
            "VALUES (?, ?, ?, ?, ?)",
            (code, name, cat["id"], item["id"], stock_qty),
        ).lastrowid
        conn.execute(
            "INSERT INTO product_prices (product_id, price_cents, valid_from) VALUES (?, ?, ?)",
            (product_id, price_cents, norm_ts(valid_from)),
        )
    return product_id


def product_by_code(conn: sqlite3.Connection, code: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM products WHERE code = ?", (code,)).fetchone()
    if not row:
        raise NotFound(f"unknown product {code!r}")
    return row


def set_price(conn: sqlite3.Connection, code: str, price_cents: int, valid_from) -> None:
    """Set a product's price from a moment on. Past sales keep the price they were charged."""
    check_price(price_cents)
    product = product_by_code(conn, code)
    with transaction(conn):
        conn.execute(
            "INSERT INTO product_prices (product_id, price_cents, valid_from) VALUES (?, ?, ?)",
            (product["id"], price_cents, norm_ts(valid_from)),
        )


def price_at(conn: sqlite3.Connection, product_id: int, at: str) -> int:
    row = conn.execute(
        "SELECT price_cents FROM product_prices WHERE product_id = ? AND valid_from <= ? "
        "ORDER BY valid_from DESC LIMIT 1",
        (product_id, at),
    ).fetchone()
    if not row:
        raise NotFound("this product has no price yet")
    return row["price_cents"]


def list_products(conn: sqlite3.Connection, at: str) -> list[dict]:
    rows = conn.execute(
        "SELECT p.id, p.code, p.name, p.stock_qty, c.name AS category, s.sku AS stock_sku "
        "FROM products p JOIN categories c ON c.id = p.category_id "
        "JOIN stock_items s ON s.id = p.stock_item_id "
        "WHERE p.active = 1 ORDER BY c.id, p.id"
    ).fetchall()
    out = []
    for r in rows:
        try:
            price = price_at(conn, r["id"], at)
        except NotFound:
            continue  # not on sale yet
        out.append({
            "code": r["code"],
            "name": r["name"],
            "category": r["category"],
            "price_cents": price,
            "stock_sku": r["stock_sku"],
            "stock_qty": r["stock_qty"],
        })
    return out
