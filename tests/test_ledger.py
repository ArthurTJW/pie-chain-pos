import random
import sqlite3

import pytest

from pos import catalog
from pos import operations as ops
from pos.errors import ClosedDayError, DayNotBalanced, InsufficientStock, PosError
from pos.ledger import replay
from pos.reports import check_day, item_history, portioning_log, stock_report

D1 = "2026-03-02"
D2 = "2026-03-03"
D3 = "2026-03-04"


def at(day, hhmm):
    return f"{day}T{hhmm}:00"


def on_hand(conn, store, item_id, loc_id, until=None):
    return replay(conn, store, until=until).on_hand(item_id, loc_id)


# --------------------------------------------------------------------------
# Receiving and pack sizes
# --------------------------------------------------------------------------

def test_receive_counts_packs_and_loose(conn, store, item_id, loc_id):
    ops.receive(conn, store, "PIE-CHICK-FZ", happened_at=at(D1, "07:30"),
                recorded_at=at(D1, "07:31"), packs={"box": 2}, loose=11, expiry_date="2026-06-01")
    assert on_hand(conn, store, item_id("PIE-CHICK-FZ"), loc_id("freezer")) == 71


def test_pack_size_change_does_not_rewrite_history(conn, store, item_id, loc_id):
    ops.receive(conn, store, "PIE-CHICK-FZ", happened_at=at(D1, "07:30"),
                recorded_at=at(D1, "07:31"), packs={"box": 1}, expiry_date="2026-06-01")
    catalog.set_pack_size(conn, "PIE-CHICK-FZ", "box", 24, at(D2, "00:00"))
    ops.receive(conn, store, "PIE-CHICK-FZ", happened_at=at(D2, "07:30"),
                recorded_at=at(D2, "07:31"), packs={"box": 1}, expiry_date="2026-06-01")
    frozen, freezer = item_id("PIE-CHICK-FZ"), loc_id("freezer")
    assert on_hand(conn, store, frozen, freezer, until=at(D1, "23:59")) == 30
    assert on_hand(conn, store, frozen, freezer) == 54


def test_back_dated_receive_uses_pack_size_valid_then(conn, store, item_id, loc_id):
    catalog.set_pack_size(conn, "PIE-CHICK-FZ", "box", 24, at(D2, "00:00"))
    ops.receive(conn, store, "PIE-CHICK-FZ", happened_at=at(D1, "07:30"),
                recorded_at=at(D2, "09:00"), packs={"box": 1}, expiry_date="2026-06-01")
    assert on_hand(conn, store, item_id("PIE-CHICK-FZ"), loc_id("freezer")) == 30


def test_receive_rejects_nothing(conn, store):
    with pytest.raises(PosError):
        ops.receive(conn, store, "COLA-500G", happened_at=at(D1, "07:00"), recorded_at=at(D1, "07:00"))


def test_unknown_pack_name(conn, store):
    with pytest.raises(PosError):
        ops.receive(conn, store, "COLA-500G", happened_at=at(D1, "07:00"),
                    recorded_at=at(D1, "07:00"), packs={"crate": 1})


# --------------------------------------------------------------------------
# Oldest expiry first
# --------------------------------------------------------------------------

def test_sale_takes_earliest_expiry_first(conn, store, item_id, loc_id):
    late = ops.receive(conn, store, "COLA-500G", happened_at=at(D1, "07:00"),
                       recorded_at=at(D1, "07:00"), loose=5, expiry_date="2026-09-01")
    early = ops.receive(conn, store, "COLA-500G", happened_at=at(D1, "07:05"),
                        recorded_at=at(D1, "07:05"), loose=5, expiry_date="2026-05-01")
    ops.sell(conn, store, "COLA-500G", 7, happened_at=at(D1, "10:00"), recorded_at=at(D1, "10:00"))
    batch_of = lambda ev: conn.execute("SELECT id FROM batches WHERE created_event_id=?", (ev,)).fetchone()[0]
    state = replay(conn, store)
    key_item, key_loc = item_id("COLA-500G"), loc_id("fridge")
    assert state.batch_qty(key_item, key_loc, batch_of(early)) == 0
    assert state.batch_qty(key_item, key_loc, batch_of(late)) == 3


def test_expired_stock_is_never_sold(conn, store):
    ops.receive(conn, store, "COLA-500G", happened_at=at(D1, "07:00"),
                recorded_at=at(D1, "07:00"), loose=4, expiry_date=D1)
    ops.sell(conn, store, "COLA-500G", 1, happened_at=at(D2, "10:00"), recorded_at=at(D2, "10:00"))
    report = check_day(conn, store, D2)
    assert len(report.deficits) == 1
    assert report.deficits[0]["expired_available"] == 4
    assert report.overdue[0]["qty"] == 4


# --------------------------------------------------------------------------
# Baking, and bakes entered late from the paper sheet
# --------------------------------------------------------------------------

def stock_frozen(conn, store, sku="PIE-CHICK-FZ", boxes=2):
    ops.receive(conn, store, sku, happened_at=at(D1, "07:00"), recorded_at=at(D1, "07:00"),
                packs={"box": boxes}, expiry_date="2026-06-01")


def test_bake_converts_frozen_to_baked_with_two_day_life(conn, store, item_id, loc_id):
    stock_frozen(conn, store)
    ops.bake(conn, store, "PIE-CHICK-FZ", 12, happened_at=at(D1, "09:00"), recorded_at=at(D1, "09:00"))
    assert on_hand(conn, store, item_id("PIE-CHICK-FZ"), loc_id("freezer")) == 48
    assert on_hand(conn, store, item_id("PIE-CHICK"), loc_id("display")) == 12
    expiry = conn.execute(
        "SELECT expiry_date FROM batches WHERE stock_item_id = ?", (item_id("PIE-CHICK"),)
    ).fetchone()[0]
    assert expiry == D2  # baked on D1, last sold on D2


def test_late_bake_entry_covers_earlier_sales(conn, store):
    stock_frozen(conn, store)
    ops.sell(conn, store, "PIE-CHICK", 3, happened_at=at(D1, "12:00"), recorded_at=at(D1, "12:00"))
    # During the day the sale has no stock behind it yet.
    assert len(check_day(conn, store, D1).deficits) == 1
    # At close the bake is typed in from the paper sheet with its real time.
    ops.bake(conn, store, "PIE-CHICK-FZ", 10, happened_at=at(D1, "10:15"), recorded_at=at(D1, "17:45"))
    assert check_day(conn, store, D1).ok
    ops.close_day(conn, store, D1, closed_at=at(D1, "18:00"))


def test_missing_bake_blocks_close(conn, store):
    stock_frozen(conn, store)
    ops.sell(conn, store, "PIE-CHICK", 2, happened_at=at(D1, "12:00"), recorded_at=at(D1, "12:00"))
    with pytest.raises(DayNotBalanced) as exc:
        ops.close_day(conn, store, D1, closed_at=at(D1, "18:00"))
    assert exc.value.report.deficits[0]["missing_qty"] == 2


def test_bake_with_wrong_time_is_caught(conn, store):
    stock_frozen(conn, store)
    ops.sell(conn, store, "PIE-CHICK", 2, happened_at=at(D1, "12:00"), recorded_at=at(D1, "12:00"))
    ops.bake(conn, store, "PIE-CHICK-FZ", 10, happened_at=at(D1, "13:00"), recorded_at=at(D1, "17:45"))
    assert not check_day(conn, store, D1).ok


def test_day_old_pies_sell_first_and_expire_after_two_days(conn, store, item_id, loc_id):
    stock_frozen(conn, store)
    ops.bake(conn, store, "PIE-CHICK-FZ", 10, happened_at=at(D1, "09:00"), recorded_at=at(D1, "09:00"))
    ops.sell(conn, store, "PIE-CHICK", 6, happened_at=at(D1, "12:00"), recorded_at=at(D1, "12:00"))
    ops.bake(conn, store, "PIE-CHICK-FZ", 10, happened_at=at(D2, "09:00"), recorded_at=at(D2, "09:00"))
    ops.sell(conn, store, "PIE-CHICK", 3, happened_at=at(D2, "12:00"), recorded_at=at(D2, "12:00"))
    report = check_day(conn, store, D2)
    # 4 day-old pies left after D1; 3 sold from them on D2; 1 must be binned tonight.
    assert [(e["qty"], e["expiry_date"]) for e in report.expiring_today] == [(1, D2)]
    ops.write_off(conn, store, "PIE-CHICK", 1, reason="expired", batch_id=report.expiring_today[0]["batch_id"],
                  happened_at=at(D2, "17:50"), recorded_at=at(D2, "17:50"))
    assert on_hand(conn, store, item_id("PIE-CHICK"), loc_id("display")) == 10


# --------------------------------------------------------------------------
# Chip portioning
# --------------------------------------------------------------------------

def stock_chips(conn, store):
    ops.receive(conn, store, "CHIPS-BAG-2500", happened_at=at(D1, "07:00"), recorded_at=at(D1, "07:00"),
                packs={"box": 1}, expiry_date="2026-08-01")
    ops.receive(conn, store, "CHIPS-BAG-2000", happened_at=at(D1, "07:00"), recorded_at=at(D1, "07:00"),
                loose=2, expiry_date="2026-07-01")


def test_portioning_full_bag_yield(conn, store, item_id, loc_id):
    stock_chips(conn, store)
    ops.portion(conn, store, happened_at=at(D1, "08:30"), recorded_at=at(D1, "17:45"),
                bags={"CHIPS-BAG-2500": 1}, portions={"CHIPS-REG": 10})
    log = portioning_log(conn, store, D1)[0]
    assert log["grams_used"] == 2500 and log["expected_g"] == 2500.0 and log["yield_pct"] == 100.0
    assert on_hand(conn, store, item_id("CHIPS-BAG-2500"), loc_id("freezer")) == 5
    assert on_hand(conn, store, item_id("CHIPS-REG"), loc_id("freezer")) == 10


def test_portioning_mixed_sizes_with_leftover(conn, store, item_id, loc_id):
    stock_chips(conn, store)
    ops.portion(conn, store, happened_at=at(D1, "08:30"), recorded_at=at(D1, "17:45"),
                bags={"CHIPS-BAG-2500": 1}, portions={"CHIPS-REG": 6, "CHIPS-LRG": 2}, leftover_g=250)
    log = portioning_log(conn, store, D1)[0]
    # 6 x 250 g + 2 x 312.5 g = 2125 g expected from 2250 g used.
    assert log["grams_used"] == 2250
    assert log["expected_g"] == 2125.0
    assert log["yield_pct"] == 94.4
    assert on_hand(conn, store, item_id("CHIPS-OPEN"), loc_id("freezer")) == 250


def test_opened_bag_keeps_expiry_and_is_used_next_time(conn, store, item_id, loc_id):
    stock_chips(conn, store)
    ops.portion(conn, store, happened_at=at(D1, "08:30"), recorded_at=at(D1, "08:40"),
                bags={"CHIPS-BAG-2000": 1}, portions={"CHIPS-REG": 6}, leftover_g=500)
    opened_expiry = conn.execute(
        "SELECT expiry_date FROM batches WHERE stock_item_id = ?", (item_id("CHIPS-OPEN"),)
    ).fetchone()[0]
    assert opened_expiry == "2026-07-01"
    ops.portion(conn, store, happened_at=at(D2, "08:30"), recorded_at=at(D2, "08:40"),
                from_opened_g=500, bags={"CHIPS-BAG-2500": 1}, portions={"CHIPS-REG": 12})
    assert on_hand(conn, store, item_id("CHIPS-OPEN"), loc_id("freezer")) == 0
    assert on_hand(conn, store, item_id("CHIPS-REG"), loc_id("freezer")) == 18


def test_portioning_needs_bags_in_stock(conn, store):
    with pytest.raises(InsufficientStock):
        ops.portion(conn, store, happened_at=at(D1, "08:30"), recorded_at=at(D1, "08:40"),
                    bags={"CHIPS-BAG-2500": 1}, portions={"CHIPS-REG": 10})


def test_leftover_must_be_less_than_input(conn, store):
    stock_chips(conn, store)
    with pytest.raises(PosError):
        ops.portion(conn, store, happened_at=at(D1, "08:30"), recorded_at=at(D1, "08:40"),
                    bags={"CHIPS-BAG-2000": 1}, portions={"CHIPS-REG": 1}, leftover_g=2000)


# --------------------------------------------------------------------------
# Locations
# --------------------------------------------------------------------------

def test_move_keeps_batches(conn, store, item_id, loc_id):
    ops.receive(conn, store, "ENERGY-ORIG", happened_at=at(D1, "07:00"), recorded_at=at(D1, "07:00"),
                packs={"tray": 1}, location="storage", expiry_date="2026-09-01")
    ops.move(conn, store, "ENERGY-ORIG", 6, from_location="storage", to_location="fridge",
             happened_at=at(D1, "07:10"), recorded_at=at(D1, "07:10"))
    energy = item_id("ENERGY-ORIG")
    assert on_hand(conn, store, energy, loc_id("storage")) == 18
    assert on_hand(conn, store, energy, loc_id("fridge")) == 6
    rows = [r for r in stock_report(conn, store) if r["sku"] == "ENERGY-ORIG"]
    assert {r["expiry_date"] for r in rows} == {"2026-09-01"}


def test_move_more_than_available_is_refused(conn, store):
    ops.receive(conn, store, "ENERGY-ORIG", happened_at=at(D1, "07:00"), recorded_at=at(D1, "07:00"),
                loose=2, location="storage")
    with pytest.raises(InsufficientStock):
        ops.move(conn, store, "ENERGY-ORIG", 3, from_location="storage", to_location="fridge",
                 happened_at=at(D1, "07:10"), recorded_at=at(D1, "07:10"))


# --------------------------------------------------------------------------
# Write-offs, reversals, immutability, closed days, history
# --------------------------------------------------------------------------

def test_write_off_needs_reason(conn, store):
    with pytest.raises(PosError):
        ops.write_off(conn, store, "COLA-500G", 1, reason=" ", happened_at=at(D1, "10:00"),
                      recorded_at=at(D1, "10:00"))


def test_reversal_cancels_event_but_keeps_it(conn, store, item_id, loc_id):
    ev = ops.receive(conn, store, "COLA-500G", happened_at=at(D1, "07:00"), recorded_at=at(D1, "07:00"),
                     loose=24)
    ops.reverse(conn, store, ev, reason="entered twice", recorded_at=at(D1, "07:05"))
    assert on_hand(conn, store, item_id("COLA-500G"), loc_id("fridge")) == 0
    history = item_history(conn, store, "COLA-500G")
    assert history[0]["reversed"] is True
    with pytest.raises(PosError):
        ops.reverse(conn, store, ev, reason="again", recorded_at=at(D1, "07:06"))


def test_ledger_is_append_only(conn, store):
    ops.receive(conn, store, "COLA-500G", happened_at=at(D1, "07:00"), recorded_at=at(D1, "07:00"), loose=1)
    for sql in ("UPDATE events SET note = 'x'", "DELETE FROM events",
                "UPDATE event_lines SET qty = 99", "DELETE FROM event_lines",
                "UPDATE batches SET expiry_date = '2099-01-01'", "DELETE FROM batches"):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(sql)


def test_closed_day_rejects_back_dated_entries(conn, store):
    ops.close_day(conn, store, D1, closed_at=at(D1, "18:00"))
    with pytest.raises(ClosedDayError):
        ops.receive(conn, store, "COLA-500G", happened_at=at(D1, "12:00"), recorded_at=at(D2, "08:00"), loose=1)
    with pytest.raises(ClosedDayError):
        ops.close_day(conn, store, D1)


def test_happened_after_recorded_is_refused(conn, store):
    with pytest.raises(PosError):
        ops.receive(conn, store, "COLA-500G", happened_at=at(D2, "12:00"), recorded_at=at(D1, "12:00"), loose=1)


def test_history_as_of_a_past_moment(conn, store, item_id, loc_id):
    ops.receive(conn, store, "COLA-500G", happened_at=at(D1, "07:00"), recorded_at=at(D1, "07:00"), loose=10)
    ops.sell(conn, store, "COLA-500G", 4, happened_at=at(D1, "14:00"), recorded_at=at(D1, "14:00"))
    cola, fridge = item_id("COLA-500G"), loc_id("fridge")
    assert on_hand(conn, store, cola, fridge, until=at(D1, "13:59")) == 10
    assert on_hand(conn, store, cola, fridge, until=at(D1, "14:00")) == 6
    assert len(item_history(conn, store, "COLA-500G", as_of=at(D1, "13:59"))) == 1


def test_stores_are_separate(conn, store, item_id, loc_id):
    other = catalog.store_by_code(conn, "STATION")["id"]
    ops.receive(conn, store, "COLA-500G", happened_at=at(D1, "07:00"), recorded_at=at(D1, "07:00"), loose=10)
    assert replay(conn, other).on_hand(item_id("COLA-500G")) == 0


# --------------------------------------------------------------------------
# Randomised check: replay always equals the sum of the lines
# --------------------------------------------------------------------------

def test_random_events_reconcile(conn, store, item_id, loc_id):
    rng = random.Random(1234)
    drinks = ["COLA-500G", "ENERGY-ORIG", "WATER-500"]
    expected = {sku: 0 for sku in drinks}
    for day in (D1, D2, D3):
        for minute in range(0, 600, 7):
            ts = f"{day}T{8 + minute // 60:02d}:{minute % 60:02d}:00"
            sku = rng.choice(drinks)
            if rng.random() < 0.3 or expected[sku] == 0:
                qty = rng.randint(1, 24)
                ops.receive(conn, store, sku, happened_at=ts, recorded_at=ts, loose=qty,
                            expiry_date=f"2026-{rng.randint(5, 12):02d}-01")
                expected[sku] += qty
            else:
                qty = rng.randint(1, expected[sku])
                ops.sell(conn, store, sku, qty, happened_at=ts, recorded_at=ts)
                expected[sku] -= qty
        assert check_day(conn, store, day).ok
    state = replay(conn, store)
    assert not state.deficits
    for sku in drinks:
        assert state.on_hand(item_id(sku), loc_id("fridge")) == expected[sku]
    total_lines = conn.execute("SELECT SUM(qty) FROM event_lines").fetchone()[0]
    assert sum(q for *_, q in state.nonzero()) == total_lines
