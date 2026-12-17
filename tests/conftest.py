import pytest

from pos import catalog
from pos.db import connect, init_db
from pos.seed import seed_catalog


@pytest.fixture
def conn():
    c = connect(":memory:")
    init_db(c)
    seed_catalog(c)
    yield c
    c.close()


@pytest.fixture
def store(conn):
    return catalog.store_by_code(conn, "MAIN")["id"]


@pytest.fixture
def item_id(conn):
    return lambda sku: catalog.item_by_sku(conn, sku)["id"]


@pytest.fixture
def loc_id(conn, store):
    return lambda code: catalog.location(conn, store, code)["id"]
