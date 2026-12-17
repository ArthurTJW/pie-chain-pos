-- Stock ledger schema.
--
-- Stock is never stored as a quantity column. Every movement is an event with
-- one or more lines, and stock levels are computed by replaying the lines in
-- the order the events *happened* (happened_at), not the order they were
-- recorded (recorded_at). Events, lines and batches can't be changed or deleted:
-- a mistake is corrected with a reversal event.
--
-- Quantities are integers in the item's base unit: 'each' for counted items,
-- 'g' (grams) for weighed items such as opened chip bags.

CREATE TABLE IF NOT EXISTS stores (
    id   INTEGER PRIMARY KEY,
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS locations (
    id       INTEGER PRIMARY KEY,
    store_id INTEGER NOT NULL REFERENCES stores(id),
    code     TEXT NOT NULL,          -- freezer, display, fridge, storage
    name     TEXT NOT NULL,
    UNIQUE (store_id, code)
);

CREATE TABLE IF NOT EXISTS stock_items (
    id                 INTEGER PRIMARY KEY,
    sku                TEXT NOT NULL UNIQUE,
    name               TEXT NOT NULL,
    kind               TEXT NOT NULL CHECK (kind IN (
                           'frozen_pie', 'baked_pie', 'chip_bag', 'opened_bag',
                           'chip_portion', 'drink', 'empty_bottle', 'other')),
    unit               TEXT NOT NULL CHECK (unit IN ('each', 'g')),
    default_location   TEXT NOT NULL,
    bag_weight_g       INTEGER CHECK (bag_weight_g IS NULL OR bag_weight_g > 0),
    standard_weight_mg INTEGER CHECK (standard_weight_mg IS NULL OR standard_weight_mg > 0),
    sellable_days      INTEGER CHECK (sellable_days IS NULL OR sellable_days > 0),
    CHECK (kind != 'chip_bag'     OR bag_weight_g IS NOT NULL),
    CHECK (kind != 'chip_portion' OR standard_weight_mg IS NOT NULL),
    CHECK (kind != 'baked_pie'    OR sellable_days IS NOT NULL),
    CHECK (kind != 'opened_bag'   OR unit = 'g')
);

-- Pack sizes are versioned: a new row with a later valid_from replaces the old
-- size from that moment on. Events store resulting units, so history never
-- changes when a pack size does.
CREATE TABLE IF NOT EXISTS pack_sizes (
    id            INTEGER PRIMARY KEY,
    stock_item_id INTEGER NOT NULL REFERENCES stock_items(id),
    name          TEXT NOT NULL,      -- e.g. 'box'
    units         INTEGER NOT NULL CHECK (units > 0),
    valid_from    TEXT NOT NULL,
    UNIQUE (stock_item_id, name, valid_from)
);

-- Which frozen pie bakes into which baked pie.
CREATE TABLE IF NOT EXISTS bake_recipes (
    frozen_item_id INTEGER PRIMARY KEY REFERENCES stock_items(id),
    baked_item_id  INTEGER NOT NULL UNIQUE REFERENCES stock_items(id)
);

CREATE TABLE IF NOT EXISTS events (
    id                INTEGER PRIMARY KEY,
    store_id          INTEGER NOT NULL REFERENCES stores(id),
    type              TEXT NOT NULL CHECK (type IN (
                          'receive', 'sale', 'write_off', 'move',
                          'bake', 'portion', 'reversal')),
    happened_at       TEXT NOT NULL,  -- when it happened in the shop
    recorded_at       TEXT NOT NULL,  -- when it was entered into the system
    reason            TEXT,
    note              TEXT,
    details           TEXT,           -- JSON, e.g. portioning yield figures
    reverses_event_id INTEGER UNIQUE REFERENCES events(id),
    CHECK (happened_at <= recorded_at),
    CHECK ((type = 'reversal') = (reverses_event_id IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS batches (
    id               INTEGER PRIMARY KEY,
    stock_item_id    INTEGER NOT NULL REFERENCES stock_items(id),
    store_id         INTEGER NOT NULL REFERENCES stores(id),
    code             TEXT,
    expiry_date      TEXT,            -- last date the batch may be sold; NULL = no expiry
    created_event_id INTEGER NOT NULL REFERENCES events(id),
    parent_batch_id  INTEGER REFERENCES batches(id)
);

-- A negative line without a batch is allocated at replay time, oldest expiry
-- first. Positive lines always name the batch they add to.
CREATE TABLE IF NOT EXISTS event_lines (
    id            INTEGER PRIMARY KEY,
    event_id      INTEGER NOT NULL REFERENCES events(id),
    stock_item_id INTEGER NOT NULL REFERENCES stock_items(id),
    location_id   INTEGER NOT NULL REFERENCES locations(id),
    batch_id      INTEGER REFERENCES batches(id),
    qty           INTEGER NOT NULL CHECK (qty != 0),
    CHECK (qty < 0 OR batch_id IS NOT NULL)
);

CREATE TABLE IF NOT EXISTS closed_days (
    store_id      INTEGER NOT NULL REFERENCES stores(id),
    business_date TEXT NOT NULL,
    closed_at     TEXT NOT NULL,
    PRIMARY KEY (store_id, business_date)
);

CREATE INDEX IF NOT EXISTS idx_events_store_time ON events (store_id, happened_at, id);
CREATE INDEX IF NOT EXISTS idx_lines_event       ON event_lines (event_id);
CREATE INDEX IF NOT EXISTS idx_lines_item        ON event_lines (stock_item_id);

-- The ledger is append-only.
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'events are immutable'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'events are immutable'); END;
CREATE TRIGGER IF NOT EXISTS lines_no_update BEFORE UPDATE ON event_lines
BEGIN SELECT RAISE(ABORT, 'event lines are immutable'); END;
CREATE TRIGGER IF NOT EXISTS lines_no_delete BEFORE DELETE ON event_lines
BEGIN SELECT RAISE(ABORT, 'event lines are immutable'); END;
CREATE TRIGGER IF NOT EXISTS batches_no_update BEFORE UPDATE ON batches
BEGIN SELECT RAISE(ABORT, 'batches are immutable'); END;
CREATE TRIGGER IF NOT EXISTS batches_no_delete BEFORE DELETE ON batches
BEGIN SELECT RAISE(ABORT, 'batches are immutable'); END;

-- --------------------------------------------------------------------------
-- The till: what is sold, at what price, and the sales themselves.
-- Money is stored in cents. Every price and total is a multiple of 10c,
-- because there's no 5c in circulation.
-- --------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS categories (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE
);

-- A product is what the customer buys. Selling one uses up stock_qty of one
-- stock item (meals and platters, which use several, come later).
CREATE TABLE IF NOT EXISTS products (
    id            INTEGER PRIMARY KEY,
    code          TEXT NOT NULL UNIQUE,
    name          TEXT NOT NULL,
    category_id   INTEGER NOT NULL REFERENCES categories(id),
    stock_item_id INTEGER NOT NULL REFERENCES stock_items(id),
    stock_qty     INTEGER NOT NULL DEFAULT 1 CHECK (stock_qty > 0),
    active        INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1))
);

-- Prices are versioned like pack sizes: a sale is charged the price valid when
-- it happened, and the price actually charged is stored on the sale line.
CREATE TABLE IF NOT EXISTS product_prices (
    id          INTEGER PRIMARY KEY,
    product_id  INTEGER NOT NULL REFERENCES products(id),
    price_cents INTEGER NOT NULL CHECK (price_cents >= 0 AND price_cents % 10 = 0),
    valid_from  TEXT NOT NULL,
    UNIQUE (product_id, valid_from)
);

CREATE TABLE IF NOT EXISTS sales (
    id             INTEGER PRIMARY KEY,
    store_id       INTEGER NOT NULL REFERENCES stores(id),
    stock_event_id INTEGER NOT NULL UNIQUE REFERENCES events(id),
    happened_at    TEXT NOT NULL,
    recorded_at    TEXT NOT NULL,
    payment_method TEXT NOT NULL CHECK (payment_method IN ('cash', 'card')),
    total_cents    INTEGER NOT NULL CHECK (total_cents > 0 AND total_cents % 10 = 0),
    tendered_cents INTEGER NOT NULL CHECK (tendered_cents % 10 = 0),
    change_cents   INTEGER NOT NULL,
    CHECK (payment_method = 'cash' OR tendered_cents = total_cents),
    CHECK (tendered_cents >= total_cents),
    CHECK (change_cents = tendered_cents - total_cents)
);

CREATE TABLE IF NOT EXISTS sale_lines (
    id               INTEGER PRIMARY KEY,
    sale_id          INTEGER NOT NULL REFERENCES sales(id),
    product_id       INTEGER NOT NULL REFERENCES products(id),
    qty              INTEGER NOT NULL CHECK (qty > 0),
    unit_price_cents INTEGER NOT NULL CHECK (unit_price_cents % 10 = 0),
    line_total_cents INTEGER NOT NULL,
    CHECK (line_total_cents = qty * unit_price_cents)
);

CREATE INDEX IF NOT EXISTS idx_sales_store_time ON sales (store_id, happened_at);
CREATE INDEX IF NOT EXISTS idx_sale_lines_sale  ON sale_lines (sale_id);

CREATE TRIGGER IF NOT EXISTS sales_no_update BEFORE UPDATE ON sales
BEGIN SELECT RAISE(ABORT, 'sales are immutable'); END;
CREATE TRIGGER IF NOT EXISTS sales_no_delete BEFORE DELETE ON sales
BEGIN SELECT RAISE(ABORT, 'sales are immutable'); END;
CREATE TRIGGER IF NOT EXISTS sale_lines_no_update BEFORE UPDATE ON sale_lines
BEGIN SELECT RAISE(ABORT, 'sale lines are immutable'); END;
CREATE TRIGGER IF NOT EXISTS sale_lines_no_delete BEFORE DELETE ON sale_lines
BEGIN SELECT RAISE(ABORT, 'sale lines are immutable'); END;
