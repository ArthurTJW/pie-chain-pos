from datetime import date

import pytest
from fastapi.testclient import TestClient

from pos.db import connect, init_db
from pos.seed import seed_catalog, seed_demo


@pytest.fixture
def client(tmp_path, monkeypatch):
    db = tmp_path / "pos.db"
    conn = connect(db)
    init_db(conn)
    seed_catalog(conn)
    seed_demo(conn, today=date(2026, 3, 4))
    conn.close()
    monkeypatch.setenv("POS_DB", str(db))
    from pos.api import app
    with TestClient(app) as c:
        yield c


def test_page_and_stores(client):
    assert "Stock ledger" in client.get("/").text
    assert [s["code"] for s in client.get("/api/stores").json()] == ["MAIN", "STATION"]


def test_demo_day_check_finds_forgotten_bake(client):
    r = client.get("/api/stores/MAIN/days/2026-03-04/check").json()
    assert not r["ok"]
    assert {d["sku"] for d in r["deficits"]} == {"PIE-MINCE"}
    assert client.get("/api/stores/STATION/days/2026-03-04/check").json()["ok"]


def test_entering_the_forgotten_bake_lets_the_day_close(client):
    check = client.get("/api/stores/MAIN/days/2026-03-04/check").json()
    missing = sum(d["missing_qty"] for d in check["deficits"])
    res = client.post("/api/stores/MAIN/bakes", json={
        "frozen_sku": "PIE-MINCE-FZ", "qty": missing,
        "happened_at": "2026-03-04T09:25:00", "recorded_at": "2026-03-04T17:55:00"})
    assert res.status_code == 201
    res = client.post("/api/stores/MAIN/days/2026-03-04/close")
    assert res.status_code == 200, res.json()


def test_close_refused_with_report(client):
    res = client.post("/api/stores/MAIN/days/2026-03-04/close")
    assert res.status_code == 409
    assert res.json()["report"]["deficits"]


def test_history_and_portioning(client):
    hist = client.get("/api/stores/MAIN/items/PIE-CHICK/history").json()
    assert any(h["type"] == "bake" and h["late_entry"] for h in hist)
    log = client.get("/api/stores/MAIN/portioning").json()
    assert len(log) == 3 and all("yield_pct" in p for p in log)


def test_till_sale_over_http(client):
    products = {p["code"]: p for p in client.get("/api/products?at=2026-03-04T12:00:00").json()}
    assert products["STEAK"]["price_cents"] == 4200
    res = client.post("/api/stores/STATION/till/sales", json={
        "items": [{"product": "COLA", "qty": 2}], "method": "cash", "tendered_cents": 5000,
        "happened_at": "2026-03-04T17:00:00"})
    assert res.status_code == 201, res.json()
    assert res.json()["change_cents"] == 5000 - 3200
    summary = client.get("/api/stores/STATION/till/summary?date=2026-03-04").json()
    assert summary["gross_cents"] == summary["cash_cents"] + summary["card_cents"]
    assert "Till" in client.get("/till").text


def test_price_change_over_http(client):
    res = client.post("/api/products/COLA/prices", json={"price_cents": 1695})
    assert res.status_code == 400
    res = client.post("/api/products/COLA/prices",
                      json={"price_cents": 1800, "valid_from": "2026-03-05T00:00:00"})
    assert res.status_code == 201


def test_errors_are_readable(client):
    assert client.get("/api/stores/NOPE/stock").status_code == 404
    res = client.post("/api/stores/MAIN/write-offs", json={
        "sku": "COLA-500G", "qty": 1, "reason": "", "happened_at": "2026-03-04T10:00:00"})
    assert res.status_code == 400
