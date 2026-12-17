"""HTTP API, the till screen and the stock page.

    uvicorn pos.api:app --reload

The database path comes from the POS_DB environment variable (default pos.db).
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from . import catalog, products, reports, till
from . import operations as ops
from .db import connect, init_db
from .errors import DayNotBalanced, NotFound, PosError
from .timeutil import norm_ts, now_ts

STATIC = Path(__file__).with_name("static")


def db_path() -> str:
    return os.environ.get("POS_DB", "pos.db")


@asynccontextmanager
async def lifespan(_: FastAPI):
    conn = connect(db_path())
    init_db(conn)
    conn.close()
    yield


app = FastAPI(title="Pie shop POS", version="0.1.0", lifespan=lifespan)


def get_conn() -> Iterator:
    conn = connect(db_path())
    try:
        yield conn
    finally:
        conn.close()


@app.exception_handler(DayNotBalanced)
def _day_not_balanced(_: Request, exc: DayNotBalanced):
    return JSONResponse(status_code=409, content={"detail": str(exc), "report": exc.report.to_dict()})


@app.exception_handler(NotFound)
def _not_found(_: Request, exc: NotFound):
    return JSONResponse(status_code=404, content={"detail": str(exc)})


@app.exception_handler(PosError)
def _pos_error(_: Request, exc: PosError):
    return JSONResponse(status_code=400, content={"detail": str(exc)})


def _store_id(conn, code: str) -> int:
    return catalog.store_by_code(conn, code)["id"]


# --------------------------------------------------------------------------
# Request bodies
# --------------------------------------------------------------------------

class Timed(BaseModel):
    happened_at: str
    recorded_at: str | None = None
    note: str | None = None


class ReceiveIn(Timed):
    sku: str
    packs: dict[str, int] = Field(default_factory=dict)
    loose: int = 0
    expiry_date: str | None = None
    location: str | None = None
    batch_code: str | None = None


class SaleIn(Timed):
    sku: str
    qty: int
    location: str | None = None


class WriteOffIn(SaleIn):
    reason: str
    batch_id: int | None = None


class MoveIn(Timed):
    sku: str
    qty: int
    from_location: str
    to_location: str


class BakeIn(Timed):
    frozen_sku: str
    qty: int


class PortionIn(Timed):
    portions: dict[str, int]
    bags: dict[str, int] = Field(default_factory=dict)
    from_opened_g: int = 0
    leftover_g: int = 0


class TillItem(BaseModel):
    product: str
    qty: int = 1


class TillSaleIn(BaseModel):
    items: list[TillItem]
    method: str
    tendered_cents: int | None = None
    happened_at: str | None = None


class PriceIn(BaseModel):
    price_cents: int
    valid_from: str | None = None


class ReversalIn(BaseModel):
    event_id: int
    reason: str


# --------------------------------------------------------------------------
# Reading
# --------------------------------------------------------------------------

@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/till", include_in_schema=False)
def till_page():
    return FileResponse(STATIC / "till.html")


@app.get("/api/stores")
def list_stores(conn=Depends(get_conn)):
    return [dict(r) for r in conn.execute("SELECT code, name FROM stores ORDER BY id")]


@app.get("/api/items")
def list_items(conn=Depends(get_conn)):
    return [dict(r) for r in conn.execute("SELECT * FROM stock_items ORDER BY kind, sku")]


@app.get("/api/stores/{code}/stock")
def stock(code: str, as_of: str | None = None, conn=Depends(get_conn)):
    return reports.stock_report(conn, _store_id(conn, code), as_of=as_of)


@app.get("/api/stores/{code}/items/{sku}/history")
def history(code: str, sku: str, as_of: str | None = None, conn=Depends(get_conn)):
    catalog.item_by_sku(conn, sku)
    return reports.item_history(conn, _store_id(conn, code), sku, as_of=as_of)


@app.get("/api/stores/{code}/portioning")
def portioning(code: str, date: str | None = None, conn=Depends(get_conn)):
    return reports.portioning_log(conn, _store_id(conn, code), business_date=date)


@app.get("/api/stores/{code}/days/{day}/check")
def day_check(code: str, day: str, conn=Depends(get_conn)):
    return reports.check_day(conn, _store_id(conn, code), day).to_dict()


# --------------------------------------------------------------------------
# Writing
# --------------------------------------------------------------------------

@app.post("/api/stores/{code}/receive", status_code=201)
def post_receive(code: str, body: ReceiveIn, conn=Depends(get_conn)):
    event_id = ops.receive(conn, _store_id(conn, code), body.sku, **body.model_dump(exclude={"sku"}))
    return {"event_id": event_id}


@app.post("/api/stores/{code}/stock-sales", status_code=201)
def post_sale(code: str, body: SaleIn, conn=Depends(get_conn)):
    event_id = ops.sell(conn, _store_id(conn, code), body.sku, body.qty,
                        **body.model_dump(exclude={"sku", "qty"}))
    return {"event_id": event_id}


@app.post("/api/stores/{code}/write-offs", status_code=201)
def post_write_off(code: str, body: WriteOffIn, conn=Depends(get_conn)):
    event_id = ops.write_off(conn, _store_id(conn, code), body.sku, body.qty,
                             **body.model_dump(exclude={"sku", "qty"}))
    return {"event_id": event_id}


@app.post("/api/stores/{code}/moves", status_code=201)
def post_move(code: str, body: MoveIn, conn=Depends(get_conn)):
    event_id = ops.move(conn, _store_id(conn, code), body.sku, body.qty,
                        **body.model_dump(exclude={"sku", "qty"}))
    return {"event_id": event_id}


@app.post("/api/stores/{code}/bakes", status_code=201)
def post_bake(code: str, body: BakeIn, conn=Depends(get_conn)):
    event_id = ops.bake(conn, _store_id(conn, code), body.frozen_sku, body.qty,
                        **body.model_dump(exclude={"frozen_sku", "qty"}))
    return {"event_id": event_id}


@app.post("/api/stores/{code}/portioning", status_code=201)
def post_portion(code: str, body: PortionIn, conn=Depends(get_conn)):
    event_id = ops.portion(conn, _store_id(conn, code), **body.model_dump())
    return {"event_id": event_id}


@app.post("/api/stores/{code}/reversals", status_code=201)
def post_reversal(code: str, body: ReversalIn, conn=Depends(get_conn)):
    event_id = ops.reverse(conn, _store_id(conn, code), body.event_id, reason=body.reason)
    return {"event_id": event_id}


@app.post("/api/stores/{code}/days/{day}/close")
def post_close(code: str, day: str, conn=Depends(get_conn)):
    return ops.close_day(conn, _store_id(conn, code), day).to_dict()


# --------------------------------------------------------------------------
# Till
# --------------------------------------------------------------------------

@app.get("/api/products")
def list_products(at: str | None = None, conn=Depends(get_conn)):
    return products.list_products(conn, norm_ts(at) if at else now_ts())


@app.post("/api/products/{code}/prices", status_code=201)
def post_price(code: str, body: PriceIn, conn=Depends(get_conn)):
    products.set_price(conn, code, body.price_cents, body.valid_from or now_ts())
    return {"code": code, "price_cents": body.price_cents}


@app.post("/api/stores/{code}/till/sales", status_code=201)
def post_till_sale(code: str, body: TillSaleIn, conn=Depends(get_conn)):
    return till.complete_sale(
        conn, _store_id(conn, code), [(i.product, i.qty) for i in body.items],
        method=body.method, tendered_cents=body.tendered_cents, happened_at=body.happened_at,
    )


@app.get("/api/stores/{code}/till/sales")
def get_till_sales(code: str, date: str | None = None, conn=Depends(get_conn)):
    return till.list_sales(conn, _store_id(conn, code), date or now_ts()[:10])


@app.get("/api/stores/{code}/till/summary")
def get_till_summary(code: str, date: str | None = None, conn=Depends(get_conn)):
    return till.day_summary(conn, _store_id(conn, code), date or now_ts()[:10])
