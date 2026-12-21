"""Flash-sale logic, the same for veloapi and FastAPI (no web framework in here).

A buy is three steps:
  1. reserve  - one short transaction: take one item from stock and create a 'pending' order
  2. pay      - call the payment provider (outside any transaction: it can take a while)
  3. finish   - 'paid', or 'failed' and the item goes back to stock

What keeps it correct under any load:
  - stock: a CHECK (stock >= 0) in the table, and each strategy below takes an item atomically
  - one item per user: a unique index on (product_id, user_id) for orders that did not fail
  - the same request twice (double click, client retry): UNIQUE (user_id, idem_key); a repeat
    gets the first answer back and never pays twice
  - payment: the provider records at most one charge per order id; on a timeout we void it
    (refunding it if it had gone through) and give the item back
  - a crash between the steps leaves a 'pending' order: reconcile() settles it with the provider

Strategies to take an item (FS_STRATEGY):
  update        UPDATE ... SET stock = stock - 1 WHERE stock > 0 RETURNING   (recommended)
  for_update    SELECT ... FOR UPDATE, then UPDATE                            (row lock held longer)
  serializable  plain SELECT then UPDATE in a SERIALIZABLE transaction, run again on conflict
FS_GATE=1 adds a per-process "sold out" flag in front of the database: once a buy finds no
stock, other buys for that product are answered at once for FS_GATE_TTL seconds without a query.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import os
import random
import time

from db import RETRYABLE, sqlstate

STRATEGY = os.environ.get("FS_STRATEGY", "update")
GATE = os.environ.get("FS_GATE", "0") == "1"
GATE_TTL = float(os.environ.get("FS_GATE_TTL", "0.5"))

# the mock payment provider
PAY_LATENCY = float(os.environ.get("FS_PAY_LATENCY_MS", "30")) / 1000
PAY_FAIL = float(os.environ.get("FS_PAY_FAIL_RATE", "0.05"))       # card declined
PAY_HANG = float(os.environ.get("FS_PAY_TIMEOUT_RATE", "0.01"))    # charged, but the answer never comes
PAY_TIMEOUT = float(os.environ.get("FS_PAY_TIMEOUT_MS", "300")) / 1000


class Result(Exception):
    """The answer to a buy: HTTP status + body (raised out of a transaction to roll it back)."""

    def __init__(self, status: int, body: dict, replay: bool = False, retry_after: int | None = None):
        super().__init__(status, body)
        self.status, self.body, self.replay, self.retry_after = status, body, replay, retry_after

    def headers(self) -> dict | None:
        h = {}
        if self.replay:
            h["idempotent-replayed"] = "true"
        if self.retry_after:
            h["retry-after"] = str(self.retry_after)
        return h or None


# ------------------------------------------------------------------ the payment provider (mock)
# Stands in for an outside service. Its "database" is the fs_psp table, reached through its own
# pool (`psp`): a real provider is another service, the shop's connections being busy must not
# slow it down. Never inside the shop's transactions.

class Declined(Exception):
    pass


async def psp_charge(psp, order_id: int, amount: int) -> str:
    """Charge once per order id. Returns 'charged', or 'voided' if the shop voided it first."""
    r = random.random()
    await asyncio.sleep(PAY_LATENCY * random.uniform(0.5, 1.5))
    if r < PAY_FAIL:
        raise Declined()
    await psp.execute("INSERT INTO fs_psp (order_id, amount_cents, status, charged_at) VALUES ($1, $2, 'charged', now()) "
                      "ON CONFLICT (order_id) DO NOTHING", order_id, amount)
    if r < PAY_FAIL + PAY_HANG:
        await asyncio.sleep(PAY_TIMEOUT * 4)  # the money is taken but the reply is lost
    return await psp.fetchval("SELECT status FROM fs_psp WHERE order_id = $1", order_id)


async def psp_void(psp, order_id: int, amount: int) -> None:
    """Cancel: refund a charge that went through, or block one that has not arrived yet."""
    await psp.execute("INSERT INTO fs_psp (order_id, amount_cents, status) VALUES ($1, $2, 'voided') "
                     "ON CONFLICT (order_id) DO UPDATE SET status = 'refunded', updated_at = now() "
                     "WHERE fs_psp.status = 'charged'", order_id, amount)


# ------------------------------------------------------------------ reserve

INSERT_ORDER = ("INSERT INTO fs_orders (product_id, user_id, idem_key, status, amount_cents) "
                "VALUES ($1, $2, $3, 'pending', $4) ON CONFLICT DO NOTHING RETURNING id")


async def _order_or_conflict(tx, pid, user, key, price):
    oid = await tx.fetchval(INSERT_ORDER, pid, user, key, price)
    if oid is None:
        # a repeat of this request, or this user already has one: roll the stock back
        raise Result(409, {"error": "conflict"})
    return oid


async def reserve_update(tx, pid, user, key):
    price = await tx.fetchval("UPDATE fs_products SET stock = stock - 1 "
                              "WHERE id = $1 AND stock > 0 AND starts_at <= now() RETURNING price_cents", pid)
    if price is None:
        return None
    return await _order_or_conflict(tx, pid, user, key, price), price


async def reserve_for_update(tx, pid, user, key):
    p = await tx.fetchrow("SELECT stock, price_cents, starts_at <= now() AS live FROM fs_products "
                          "WHERE id = $1 FOR UPDATE", pid)
    if p is None or not p["live"] or p["stock"] <= 0:
        return None
    await tx.execute("UPDATE fs_products SET stock = $2 WHERE id = $1", pid, p["stock"] - 1)
    return await _order_or_conflict(tx, pid, user, key, p["price_cents"]), p["price_cents"]


async def reserve_serializable(tx, pid, user, key):
    # the code a beginner writes (read, then write what was read); SERIALIZABLE makes it safe
    p = await tx.fetchrow("SELECT stock, price_cents, starts_at <= now() AS live FROM fs_products WHERE id = $1", pid)
    if p is None or not p["live"] or p["stock"] <= 0:
        return None
    await tx.execute("UPDATE fs_products SET stock = $2 WHERE id = $1", pid, p["stock"] - 1)
    return await _order_or_conflict(tx, pid, user, key, p["price_cents"]), p["price_cents"]


RESERVE = {"update": (reserve_update, None), "for_update": (reserve_for_update, None),
           "serializable": (reserve_serializable, "serializable")}

_sold_out_until: dict[int, float] = {}  # FS_GATE: product id -> monotonic time


def _order_body(o: dict) -> tuple[int, dict]:
    body = {"order_id": o["id"], "status": o["status"], "product_id": o["product_id"], "amount_cents": o["amount_cents"]}
    if o["status"] == "failed":
        return 402, {**body, "error": "payment_failed", "reason": o["reason"]}
    return (201 if o["status"] == "paid" else 202), body


async def buy(db, psp, pid: int, user: str, key: str, strategy: str = STRATEGY) -> Result:
    old = await db.fetchrow("SELECT * FROM fs_orders WHERE user_id = $1 AND idem_key = $2", user, key)
    if old is not None:
        return _replay(old, pid)
    if GATE and _sold_out_until.get(pid, 0) > time.monotonic():
        return Result(409, {"error": "sold_out"})
    fn, isolation = RESERVE[strategy]
    try:
        got = await db.run_in_transaction(fn, pid, user, key, isolation=isolation)
    except Exception as e:
        if sqlstate(e) in RETRYABLE:
            # SERIALIZABLE under heavy contention: still conflicting after every retry
            return Result(503, {"error": "busy", "detail": "too many buyers at once, try again"}, retry_after=1)
        if not isinstance(e, Result):
            raise
        # the insert hit a unique index: the same request (answer as the first one), or a second order
        old = await db.fetchrow("SELECT * FROM fs_orders WHERE user_id = $1 AND idem_key = $2", user, key)
        if old is not None:
            return _replay(old, pid)
        return Result(409, {"error": "already_bought"})
    if got is None:
        return await _why_not(db, pid, user)
    oid, price = got
    # pay and finish even if the client goes away meanwhile
    return await asyncio.shield(_pay_and_finish(db, psp, pid, oid, price))


def _replay(o: dict, pid: int) -> Result:
    if o["product_id"] != pid:
        return Result(422, {"error": "idempotency_key_reused"})
    status, body = _order_body(o)
    return Result(200 if status == 201 else status, body, replay=True)


async def _why_not(db, pid: int, user: str) -> Result:
    p = await db.fetchrow("SELECT stock, starts_at <= now() AS live, EXISTS (SELECT 1 FROM fs_orders WHERE product_id = $1 "
                          "AND user_id = $2 AND status <> 'failed') AS mine FROM fs_products WHERE id = $1", pid, user)
    if p is None:
        return Result(404, {"error": "no_such_product"})
    if not p["live"]:
        return Result(409, {"error": "not_started"})
    if p["mine"]:
        return Result(409, {"error": "already_bought"})
    if GATE:
        _sold_out_until[pid] = time.monotonic() + GATE_TTL
    return Result(409, {"error": "sold_out"})


async def _pay_and_finish(db, psp, pid: int, oid: int, price: int) -> Result:
    try:
        st = await asyncio.wait_for(psp_charge(psp, oid, price), PAY_TIMEOUT)
        reason = None if st == "charged" else "voided"
    except Declined:
        reason = "declined"
    except TimeoutError:
        await psp_void(psp, oid, price)
        reason = "timeout"
    return await finish(db, pid, oid, price, reason)


async def finish(db, pid: int, oid: int, price: int, reason: str | None) -> Result:
    body = {"order_id": oid, "product_id": pid, "amount_cents": price}
    if reason is None:
        await db.execute("UPDATE fs_orders SET status = 'paid', updated_at = now() WHERE id = $1 AND status = 'pending'", oid)
        return Result(201, {**body, "status": "paid"})

    async def fail(tx):
        if await tx.execute("UPDATE fs_orders SET status = 'failed', reason = $2, updated_at = now() "
                            "WHERE id = $1 AND status = 'pending'", oid, reason):
            await tx.execute("UPDATE fs_products SET stock = stock + 1 WHERE id = $1", pid)  # back on sale

    await db.run_in_transaction(fail)
    _sold_out_until.pop(pid, None)
    return Result(402, {**body, "status": "failed", "error": "payment_failed", "reason": reason})


async def reconcile(db, psp, older_than: float = 30) -> dict:
    """Settles orders left 'pending' (the process died between reserve and finish): paid if the
    provider has the charge, otherwise voided at the provider and the item goes back on sale."""
    rows = await db.fetch("SELECT o.id, o.product_id, o.amount_cents, p.status AS psp FROM fs_orders o "
                          "LEFT JOIN fs_psp p ON p.order_id = o.id "
                          "WHERE o.status = 'pending' AND o.created_at < now() - make_interval(secs => $1)", older_than)
    paid = failed = 0
    for r in rows:
        if r["psp"] == "charged":
            await finish(db, r["product_id"], r["id"], r["amount_cents"], None)
            paid += 1
        else:
            await psp_void(psp, r["id"], r["amount_cents"])
            await finish(db, r["product_id"], r["id"], r["amount_cents"], "abandoned")
            failed += 1
    return {"paid": paid, "failed": failed}


# ------------------------------------------------------------------ reads and admin

async def product(db, pid: int) -> dict | None:
    p = await db.fetchrow("SELECT id, name, price_cents, stock, initial_stock, starts_at, now() AS now FROM fs_products WHERE id = $1", pid)
    if p is None:
        return None
    state = "upcoming" if p["now"] < p["starts_at"] else ("live" if p["stock"] > 0 else "sold_out")
    return {"id": p["id"], "name": p["name"], "price_cents": p["price_cents"], "stock": p["stock"],
            "initial_stock": p["initial_stock"], "starts_at": p["starts_at"].isoformat(), "state": state}


async def order(db, oid: int, user: str) -> dict | None:
    o = await db.fetchrow("SELECT * FROM fs_orders WHERE id = $1 AND user_id = $2", oid, user)
    if o is None:
        return None
    return {"order_id": o["id"], "product_id": o["product_id"], "status": o["status"],
            "amount_cents": o["amount_cents"], "reason": o["reason"], "created_at": o["created_at"].isoformat()}


async def reset(db, pid: int, stock: int, starts_in: float, price_cents: int, name: str) -> dict:
    starts = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=starts_in)

    async def go(tx):
        await tx.execute("DELETE FROM fs_psp WHERE order_id IN (SELECT id FROM fs_orders WHERE product_id = $1)", pid)
        await tx.execute("DELETE FROM fs_orders WHERE product_id = $1", pid)
        await tx.execute("INSERT INTO fs_products (id, name, price_cents, initial_stock, stock, starts_at) "
                         "VALUES ($1, $2, $3, $4, $4, $5) ON CONFLICT (id) DO UPDATE SET name = $2, "
                         "price_cents = $3, initial_stock = $4, stock = $4, starts_at = $5", pid, name, price_cents, stock, starts)

    await db.run_in_transaction(go)
    _sold_out_until.pop(pid, None)
    return await product(db, pid)


CHECK_SQL = """
SELECT
  p.id, p.initial_stock, p.stock,
  (SELECT count(*) FROM fs_orders o WHERE o.product_id = p.id AND o.status <> 'failed') AS held,
  (SELECT count(*) FROM fs_orders o WHERE o.product_id = p.id AND o.status = 'paid') AS paid,
  (SELECT count(*) FROM fs_orders o WHERE o.product_id = p.id AND o.status = 'pending') AS pending,
  (SELECT count(*) FROM fs_orders o WHERE o.product_id = p.id AND o.status = 'failed') AS failed,
  (SELECT coalesce(max(n), 0) FROM (SELECT count(*) AS n FROM fs_orders o WHERE o.product_id = p.id
      AND o.status <> 'failed' GROUP BY o.user_id) t) AS max_per_user,
  (SELECT count(*) FROM fs_orders o JOIN fs_psp s ON s.order_id = o.id
      WHERE o.product_id = p.id AND o.status = 'paid' AND s.status = 'charged' AND s.amount_cents = o.amount_cents) AS paid_and_charged,
  (SELECT count(*) FROM fs_orders o JOIN fs_psp s ON s.order_id = o.id
      WHERE o.product_id = p.id AND o.status = 'failed' AND s.status = 'charged') AS failed_but_charged,
  (SELECT coalesce(sum(o.amount_cents), 0) FROM fs_orders o WHERE o.product_id = p.id AND o.status = 'paid') AS paid_cents,
  (SELECT coalesce(sum(s.amount_cents), 0) FROM fs_psp s JOIN fs_orders o ON o.id = s.order_id
      WHERE o.product_id = p.id AND s.status = 'charged') AS charged_cents,
  (SELECT count(*) FROM fs_psp s WHERE s.status = 'charged'
      AND NOT EXISTS (SELECT 1 FROM fs_orders o WHERE o.id = s.order_id)) AS charges_without_order
FROM fs_products p WHERE p.id = $1
"""


async def check(db, pid: int) -> dict:
    """The invariants, from the database itself. ok is True when every one holds."""
    r = await db.fetchrow(CHECK_SQL, pid)
    if r is None:
        return {"ok": False, "error": "no_such_product"}
    r = {k: int(v) for k, v in r.items()}
    rules = {
        "never_oversold": r["stock"] >= 0 and r["held"] <= r["initial_stock"],
        "stock_matches_orders": r["initial_stock"] - r["stock"] == r["held"],
        "one_per_user": r["max_per_user"] <= 1,
        "every_paid_order_charged_once": r["paid_and_charged"] == r["paid"],
        "no_charge_on_failed_orders": r["failed_but_charged"] == 0,
        "money_matches": r["paid_cents"] == r["charged_cents"],
        "no_charge_without_order": r["charges_without_order"] == 0,
    }
    return {"ok": all(rules.values()), "rules": rules, **r}
