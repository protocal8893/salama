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

## Encrypted connections (TLS)

Set it in the DSN, with the names libpq and psql use:

```python
db = Postgres("postgresql://user:pass@db.example.com/shop?sslmode=verify-full&sslrootcert=/etc/ssl/db-ca.pem")
```

| `sslmode` | Encrypted | Checks who the server is |
|---|---|---|
| `disable` | no | no |
| `prefer` (the default) | when the server can | no |
| `require` | always, or no connection | no (with `sslrootcert`: like `verify-ca`) |
| `verify-ca` | always | its certificate comes from a CA you trust |
| `verify-full` | always | ... and is for the host name in the DSN |

**Use `verify-full` for a database on another machine.** `prefer` and `require` stop somebody who only
listens, not somebody who answers in the server's place.

- `sslrootcert`: a PEM file with the CA (cloud providers offer theirs for download), or the server's
  own self-signed certificate. Without it, or with `sslrootcert=system`, the CAs of the operating
  system count. (libpq differs: it looks for `~/.postgresql/root.crt`.)
- The host name must be in the certificate's *subject alternative names*; the old CN field is not
  used. An IP address in the DSN needs an IP entry.
- A wrong option or an unreadable file raises `ValueError` when the pool is made. A certificate that
  is refused makes queries raise `DatabaseUnavailable` (503); the reason is in the server's log.
- `channel_binding=require` also ties the password exchange to the connection (SCRAM only).
- Unlike libpq, `prefer` does not try again without TLS when the handshake itself fails. Use
  `disable` for a server with broken TLS.
- Not supported: client certificates (`sslcert`, `sslkey`) and revocation lists (`sslcrl`).

To see what you have: `SELECT ssl, version FROM pg_stat_ssl WHERE pid = pg_backend_pid()`.

TLS is rustls: TLS 1.2 and 1.3, no OpenSSL to install.

## Rows straight to JSON

`fetch_json` / `fetchrow_json` turn rows into JSON in Rust, without Python objects in between.
Return the result from a handler as it is: for long lists this is the fastest path.

```python
@app.get("/api/products")
async def products():
    return await db.fetch_json("SELECT id, name, price FROM products ORDER BY id")
```

## Related rows without N+1 queries

The mistake: one query for a list, then one more for every row of it. 50 posts are 51 queries.

```python
posts = await db.fetch("SELECT id, author_id, title FROM posts ORDER BY id DESC LIMIT 50")
for p in posts:
    p["comments"] = await db.fetch("SELECT ... FROM comments WHERE post_id = $1", p["id"])   # N+1
```

`asyncio.gather` only hides it: the queries are still sent, and take connections from everyone else.

**Children of a list**: `fetch_children` gets them all with one query and hands them out.

```python
await db.fetch_children(posts, "comments",
    "SELECT post_id, id, text FROM comments WHERE post_id = ANY($1) ORDER BY id", key="post_id")
# every post now has post["comments"], [] when there are none
```

**Lookups by key**: a loader collects the `load` calls made at about the same time and sends one query.

```python
users = db.loader("SELECT id, name FROM users WHERE id = ANY($1)")     # once, next to db

async def with_author(p):
    return {**p, "author": await users.load(p["author_id"])}           # dict, or None

return await asyncio.gather(*map(with_author, posts))                   # one query for all authors
```

- `load` calls must run together (`asyncio.gather`, or `users.load_many(ids)`). In a plain
  `for ... await users.load(...)` each one waits for the one before: N queries again.
- Requests that arrive together on one event loop share a query too, and each key is sent once.
- It is not a cache: rows are asked for again every time, so they are never stale. Each caller gets
  its own dicts.
- `many=True` gives the list of rows of each key; `key="post_id"` names the key column when it is not
  `id`; more values go to `$2`, `$3`...: `db.loader(sql, user_id, key="episode_id")`.
- Keys are `int` or `str`. For a uuid column write `SELECT id::text AS id ... WHERE id = ANY($1::text[]::uuid[])`.
- In a transaction use `tx.loader(...)` and `tx.fetch_children(...)`.

A "newest 3 of each" query needs `LATERAL`: see `examples/anime/loadtest/nplus1_app.py`, which loads
one page five ways.

Measured on that page (24 anime with studios, reviews and reviewers; 32 connections, no response
cache; one 8-second run each on a laptop that also ran Postgres and the client, so read them as rough):

| | Queries per request | Requests/s | p50 |
|---|---|---|---|
| loop (N+1) | 121 | 65 | 415 ms |
| `asyncio.gather` (N+1) | 121 | 72 | 439 ms |
| `db.loader` | 2.2 (4 when alone) | 265 | 102 ms |
| `fetch_children` | 4 | 729 | 38 ms |
| one SQL statement with `jsonb_agg` | 1 | 353 | 70 ms |

`fetch_children` is the first choice for a list and its children: the loader makes a Python task and
future for every lookup. Fewer queries is not always faster, as the last row shows.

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
