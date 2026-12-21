# Postgres with veloapi

[ภาษาไทย](database.th.md)

`veloapi.Postgres` is a Postgres driver written in Rust (tokio-postgres). One pool serves every
thread and event loop of the process; the API follows asyncpg, so code moves over unchanged.

```python
from veloapi import Postgres

db = Postgres("postgresql://user:pass@127.0.0.1:5432/shop", max_size=20)

rows = await db.fetch("SELECT id, name FROM products WHERE price < $1", 1000)   # list of dicts
row  = await db.fetchrow("SELECT * FROM products WHERE id = $1", 7)             # dict or None
n    = await db.fetchval("SELECT count(*) FROM orders")                         # one value
done = await db.execute("UPDATE products SET stock = 0 WHERE id = $1", 7)       # rows changed
```

Open it in the app's lifespan and close it at shutdown (`db.close()`).

## Rows straight to JSON

`fetch_json` / `fetchrow_json` turn rows into JSON in Rust, without Python objects in between.
Return the result from a handler as it is: for long lists this is the fastest path.

```python
@app.get("/api/products")
async def products():
    return await db.fetch_json("SELECT id, name, price FROM products ORDER BY id")
```

## Transactions

```python
async with db.transaction() as tx:          # COMMIT at the end, ROLLBACK if the block raises
    await tx.execute("UPDATE accounts SET balance = balance - $1 WHERE id = $2", 100, a)
    await tx.execute("UPDATE accounts SET balance = balance + $1 WHERE id = $2", 100, b)
```

- Use `tx` inside the block, not `db` (`db` takes another connection: outside the transaction).
- `db.transaction(isolation="repeatable read")` or `"serializable"`; the default is the server's
  (read committed).
- If the task is cancelled (client gone, timeout), the transaction is rolled back. A connection
  whose state is unknown afterwards is not returned to the pool.

### Run again on conflict

Under `serializable` (and sometimes `repeatable read`), Postgres aborts one of two transactions
that conflict (SQLSTATE 40001), and two transactions can deadlock (40P01). The right answer is to
run the whole transaction again; `run_in_transaction` does that:

```python
async def transfer(tx, a, b, amount):
    bal = await tx.fetchval("SELECT balance FROM accounts WHERE id = $1", a)
    if bal < amount:
        raise HTTPException(409, "not enough money")
    await tx.execute("UPDATE accounts SET balance = $1 WHERE id = $2", bal - amount, a)
    await tx.execute("UPDATE accounts SET balance = balance + $1 WHERE id = $2", amount, b)

await db.run_in_transaction(transfer, a, b, 100, isolation="serializable")
```

It calls `transfer(tx, ...)`, and on 40001/40P01 rolls back, waits a few random milliseconds
and calls it again (up to `retries=10` times). So the function must only change the database
through `tx`. Other errors are raised at once.

## Many rows at once

```python
await db.executemany("INSERT INTO views (product_id, at) VALUES ($1, $2)", rows)
```

All rows go to the server in one round trip and are applied all or none (inside
`transaction()`, they join it).

## Errors

Errors from Postgres raise `veloapi.PgError` (a `RuntimeError`) with:

- `e.sqlstate`: the five-character code, e.g. `"23505"` (unique violation)
- `e.constraint`: the constraint named in the message, e.g. `"orders_user_key"`

```python
try:
    await db.execute("INSERT INTO users (email) VALUES ($1)", email)
except PgError as e:
    if e.sqlstate == "23505":
        raise HTTPException(409, "email already registered")
    raise
```

When the database cannot be reached (down, restarting, no free connection in time), queries
raise `veloapi.DatabaseUnavailable`, which answers **503** with `Retry-After` unless the handler
catches it. The pool reconnects on its own once the database is back.

## Types

| Postgres | Python |
|---|---|
| bool, int2/4/8, float4/8 | bool, int, float |
| numeric | float; exact `decimal.Decimal` with `Postgres(url, numeric="decimal")` |
| text, varchar, char, name | str |
| timestamptz / timestamp / date | datetime (aware) / datetime / date |
| json, jsonb | dict / list |
| text[], int4[], int8[] | list |
| void (e.g. `SELECT pg_sleep(1)`) | None |

`Decimal` parameters are always sent exactly. With `numeric="decimal"`, `fetch_json` writes
numeric values with every digit (`0.1 + 0.2` is `0.3`). For other column types, cast in SQL
(`::text`).

## Example

`examples/flashsale` (a flash-sale shop that must never oversell) uses conditional updates,
transactions, `run_in_transaction` and unique constraints together, and compares three ways to
take an item from stock under thousands of buyers at once.
