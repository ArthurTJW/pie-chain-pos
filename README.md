# Pie shop POS

A point-of-sale system for a small chain of pie shops: a working till on top
of a stock ledger you can trust.

All data in this repository is made up. "Flaky Fox Pies" is a fictional chain,
and its products and prices are invented.

## What it does

### The till
- **Products and categories,** each product using up one stock item (a pie
  sells a baked pie, chips sell a frozen portion, a drink sells a can or bottle).
- **Prices in cents, always multiples of 10c.** Prices are versioned: a price
  change applies from its moment on, and each sale line stores the price
  actually charged.
- **Cash or card.** Cash sales calculate change; card sales are recorded as paid
  on the separate card machine.
- **One atomic sale:** the sale, its lines and the stock it uses are saved
  together, or not at all.
- **Today's takings:** gross, cash and card, and sales per product.

### The stock ledger
- **Stock is never a stored number.** Every movement (receiving, sale, write-off,
  move, bake, chip portioning) is an event that can't be changed or deleted.
  Stock is computed by replaying events in the order they *happened*.
- **Two times on every event:** when it happened in the shop and when it was
  entered. Bakes written on the paper sheet and typed in at close are back-dated
  to their real time, and earlier sales are covered automatically.
- **Batches and expiry.** Sales take the batch with the earliest expiry first
  and never take expired stock. Baked pies are sellable until close of the day
  after baking (a setting per item).
- **Conversions.** Baking turns a frozen pie into a baked pie. Portioning turns
  chip bags (2.5 kg or 2 kg) into regular and large portions. A weighed
  leftover becomes an opened bag that keeps its original expiry. Yield =
  expected grams for the portions / grams actually used.
- **Locations** within a store: freezer, display, fridge, storage.
- **Pack sizes** (box of 30, tray of 24) are versioned: changing a pack size never
  changes past quantities.
- **Day check and close.** A day can't be closed if any movement took stock that
  the ledger didn't have at that moment, which usually means a missing or wrongly
  timed bake entry. The check also lists stock on its last selling day and stock
  past expiry.
- **Corrections** are reversal events, and the original stays visible.

## Run it

Requires Python 3.12+.

```powershell
python -m venv .venv
.venv\Scripts\activate          # Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"
python -m pos.seed --db pos.db --reset
uvicorn pos.api:app --reload
```

- **Till:** http://localhost:8000/till
- **Stock ledger:** http://localhost:8000
- **API docs:** http://localhost:8000/docs

The demo data has three trading days ending today, for two stores. Its sales
are timed through the whole day, so some may be later than your clock. At Main
Road, today's Mince & Cheese bake was "forgotten", so the day check shows the
sales it can't cover. Enter the bake through the API
(`POST /api/stores/MAIN/bakes` with `happened_at` set to the morning) and the
day becomes closable.

## Tests

```powershell
pytest
```

## Layout

| Path | What |
|---|---|
| `pos/schema.sql` | Tables, plus triggers that make the ledger and sales append-only |
| `pos/till.py` | Ringing up sales, payment, daily takings |
| `pos/products.py` | Products, categories, versioned prices |
| `pos/ledger.py` | Replay engine: balances, earliest-expiry allocation, deficits |
| `pos/operations.py` | Everything that changes stock, one event per call |
| `pos/reports.py` | Stock levels, item history, day check, portioning log |
| `pos/catalog.py` | Stores, locations, stock items, pack sizes, bake recipes |
| `pos/api.py`, `pos/static/` | HTTP API, till screen and stock page |
| `pos/seed.py` | Fictional demo chain |

## Design notes

- Quantities are whole numbers in the item's base unit: `each`, or grams for
  opened bags. Portion standard weights are in milligrams (312.5 g = 312500 mg),
  and money is in cents, so there's no floating point in the ledger or the till.
- Sales, bake inputs and write-offs without a batch are allocated at replay time.
  Moves and portioning inputs are allocated when entered, because their output
  batches need to know which input they came from.
- The till accepts a sale even when the ledger shows no stock, because the stock
  may not be entered yet. The day check is where missing stock is caught.
- Replays start from the beginning every time. That's simple and correct, but
  it won't stay fast with a year of data for several stores.

## Not built yet

- Meals with slots and upsizes, platters, staff prices, refunds and voids.
- Cash-up: shifts, float, paid-outs, counting by denomination.
- Stocktakes, fridge restocking, the close-of-day checklist.
- Several stores working together, transfers, owner controls, offline tills.
- A simulator generating 100,000+ realistic events, and replay performance.

## License

MIT. See `LICENSE`.
