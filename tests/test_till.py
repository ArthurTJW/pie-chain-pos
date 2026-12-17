import sqlite3

import pytest

from pos import operations as ops
from pos import products, till
from pos.errors import ClosedDayError, PosError
from pos.ledger import replay
from pos.reports import check_day

D1 = "2026-03-02"
D2 = "2026-03-03"


def at(day, hhmm):
    return f"{day}T{hhmm}:00"


@pytest.fixture
def stocked(conn, store):
    """A morning's stock: baked chicken pies, chip portions and cola in the fridge."""
    ops.receive(conn, store, "PIE-CHICK-FZ", happened_at=at(D1, "07:00"), recorded_at=at(D1, "07:00"),
                packs={"box": 1}, expiry_date="2026-06-01")
    ops.bake(conn, store, "PIE-CHICK-FZ", 10, happened_at=at(D1, "09:00"), recorded_at=at(D1, "09:00"))
    ops.receive(conn, store, "CHIPS-BAG-2500", happened_at=at(D1, "07:00"), recorded_at=at(D1, "07:00"),
                loose=1, expiry_date="2026-08-01")
    ops.portion(conn, store, happened_at=at(D1, "08:30"), recorded_at=at(D1, "08:30"),
                bags={"CHIPS-BAG-2500": 1}, portions={"CHIPS-REG": 10})
    ops.receive(conn, store, "COLA-500G", happened_at=at(D1, "07:00"), recorded_at=at(D1, "07:00"), loose=12)
    return store


def sell(conn, store, items, method="card", hhmm="12:00", day=D1, **kw):
    return till.complete_sale(conn, store, items, method=method,
                              happened_at=at(day, hhmm), recorded_at=at(day, hhmm), **kw)


def test_sale_uses_stock_through_the_ledger(conn, stocked, item_id, loc_id):
    receipt = sell(conn, stocked, {"CHICKEN": 2, "CHIPS-R": 1, "COLA": 1})
    assert receipt["total_cents"] == 2 * 3800 + 2000 + 1600
    state = replay(conn, stocked)
    assert state.on_hand(item_id("PIE-CHICK"), loc_id("display")) == 8
    assert state.on_hand(item_id("CHIPS-REG"), loc_id("freezer")) == 9
    assert state.on_hand(item_id("COLA-500G"), loc_id("fridge")) == 11
    assert check_day(conn, stocked, D1).ok


def test_cash_change(conn, stocked):
    receipt = sell(conn, stocked, {"CHICKEN": 1, "COLA": 1}, method="cash", tendered_cents=10000)
    assert receipt["total_cents"] == 5400
    assert receipt["change_cents"] == 4600


def test_cash_defaults_to_exact_amount(conn, stocked):
    receipt = sell(conn, stocked, {"COLA": 2}, method="cash")
    assert receipt["tendered_cents"] == 3200 and receipt["change_cents"] == 0


def test_not_enough_cash_is_refused_and_nothing_is_saved(conn, stocked, item_id, loc_id):
    with pytest.raises(PosError):
        sell(conn, stocked, {"CHICKEN": 1}, method="cash", tendered_cents=2000)
    assert conn.execute("SELECT COUNT(*) FROM sales").fetchone()[0] == 0
    assert replay(conn, stocked).on_hand(item_id("PIE-CHICK"), loc_id("display")) == 10


def test_cash_must_be_multiple_of_10c(conn, stocked):
    with pytest.raises(PosError):
        sell(conn, stocked, {"COLA": 1}, method="cash", tendered_cents=1605)


def test_card_is_always_exact(conn, stocked):
    with pytest.raises(PosError):
        sell(conn, stocked, {"COLA": 1}, method="card", tendered_cents=2000)


def test_bad_inputs(conn, stocked):
    with pytest.raises(PosError):
        sell(conn, stocked, {}, method="card")
    with pytest.raises(PosError):
        sell(conn, stocked, {"COLA": 0}, method="card")
    with pytest.raises(PosError):
        sell(conn, stocked, {"NOPE": 1}, method="card")
    with pytest.raises(PosError):
        sell(conn, stocked, {"COLA": 1}, method="cheque")


def test_duplicate_lines_are_merged(conn, stocked):
    receipt = sell(conn, stocked, [("COLA", 1), ("COLA", 2)])
    assert receipt["lines"] == [{"code": "COLA", "name": "Cola 500ml glass", "qty": 3,
                                 "unit_price_cents": 1600, "line_total_cents": 4800}]


def test_prices_must_be_multiples_of_10c(conn):
    with pytest.raises(PosError):
        products.set_price(conn, "COLA", 1695, at(D1, "00:00"))


def test_price_change_applies_from_its_moment_and_history_keeps_old_price(conn, stocked):
    products.set_price(conn, "COLA", 1800, at(D1, "13:00"))
    before = sell(conn, stocked, {"COLA": 1}, hhmm="12:59")
    after = sell(conn, stocked, {"COLA": 1}, hhmm="13:00")
    assert before["total_cents"] == 1600 and after["total_cents"] == 1800
    lines = till.list_sales(conn, stocked, D1)
    assert [s["lines"][0]["unit_price_cents"] for s in lines] == [1600, 1800]


def test_day_summary_splits_cash_and_card(conn, stocked):
    sell(conn, stocked, {"CHICKEN": 1}, method="card", hhmm="11:00")
    sell(conn, stocked, {"COLA": 2}, method="cash", tendered_cents=5000, hhmm="11:30")
    sell(conn, stocked, {"CHIPS-R": 1}, method="cash", hhmm="12:00")
    summary = till.day_summary(conn, stocked, D1)
    assert summary["sales"] == 3
    assert summary["card_cents"] == 3800
    assert summary["cash_cents"] == 3200 + 2000
    assert summary["gross_cents"] == summary["cash_cents"] + summary["card_cents"]
    assert {r["code"]: r["qty"] for r in summary["by_product"]} == {"CHICKEN": 1, "CHIPS-R": 1, "COLA": 2}


def test_sale_before_bake_entry_is_flagged_until_bake_is_entered(conn, store):
    ops.receive(conn, store, "PIE-CHICK-FZ", happened_at=at(D1, "07:00"), recorded_at=at(D1, "07:00"),
                packs={"box": 1})
    sell(conn, store, {"CHICKEN": 2}, hhmm="11:00")
    assert not check_day(conn, store, D1).ok
    ops.bake(conn, store, "PIE-CHICK-FZ", 12, happened_at=at(D1, "09:30"), recorded_at=at(D1, "17:40"))
    assert check_day(conn, store, D1).ok


def test_till_sale_stock_event_cannot_be_reversed_alone(conn, stocked):
    receipt = sell(conn, stocked, {"COLA": 1})
    with pytest.raises(PosError):
        ops.reverse(conn, stocked, receipt["stock_event_id"], reason="mistake", recorded_at=at(D1, "12:01"))


def test_sales_are_append_only(conn, stocked):
    sell(conn, stocked, {"COLA": 1})
    for sql in ("UPDATE sales SET total_cents = 0", "DELETE FROM sales",
                "UPDATE sale_lines SET qty = 5", "DELETE FROM sale_lines"):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(sql)


def test_no_sales_on_a_closed_day(conn, stocked):
    ops.close_day(conn, stocked, D1, closed_at=at(D1, "18:00"))
    with pytest.raises(ClosedDayError):
        sell(conn, stocked, {"COLA": 1}, hhmm="17:00")
    sell(conn, stocked, {"COLA": 1}, day=D2, hhmm="09:00")
