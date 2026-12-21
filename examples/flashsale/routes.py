"""The shop's HTTP API, one definition for veloapi and FastAPI (fw is either module).

GET  /api/products/{id}            product, stock left, state (upcoming / live / sold_out)
POST /api/products/{id}/buy        headers X-User-Id and Idempotency-Key; no body
       201 paid | 200 the same request again (first answer) | 202 still paying
       402 payment failed (the item went back on sale) | 409 sold_out / already_bought / not_started
GET  /api/orders/{id}              the buyer's own order (X-User-Id)
POST /api/admin/reset              X-Admin-Token; new sale: stock, price, start time
GET  /api/admin/check/{id}         X-Admin-Token; the invariants, checked in SQL
POST /api/admin/reconcile          X-Admin-Token; settles orders left pending by a crash

X-User-Id stands in for a logged-in user (a real shop takes it from the session).
"""
from __future__ import annotations

import os

from pydantic import BaseModel, Field

import shop

ADMIN_TOKEN = os.environ.get("FS_ADMIN_TOKEN", "dev-admin")


class SaleIn(BaseModel):
    product_id: int = Field(1, ge=1)
    stock: int = Field(1000, ge=0, le=10_000_000)
    starts_in: float = Field(0, ge=-86400, le=86400)
    price_cents: int = Field(99_000, ge=1)
    name: str = Field("Limited sneakers", min_length=1, max_length=200)


def make_router(fw, db, psp, cache: bool = False):
    """db: the shop's database; psp: the mock payment provider's own pool."""
    APIRouter, Header, HTTPException = fw.APIRouter, fw.Header, fw.HTTPException
    JSONResponse = getattr(fw, "JSONResponse", None) or fw.responses.JSONResponse
    api = APIRouter(prefix="/api")
    pid_path = lambda: fw.Path(ge=1, le=2_147_483_647)  # noqa: E731

    def admin(token: str | None) -> None:
        if token != ADMIN_TOKEN:
            raise HTTPException(403, "admin token required")

    # the product page is read by everyone at the start of a sale: veloapi answers it from its
    # Rust cache for 1 s (stock shown may be 1 s old; buying always checks the database)
    @api.get("/products/{pid}", tags=["shop"], **({"cache": 1} if cache else {}))
    async def get_product(pid: int = pid_path()) -> dict:
        p = await shop.product(db, pid)
        if p is None:
            raise HTTPException(404, "no such product")
        return p

    @api.post("/products/{pid}/buy", tags=["shop"])
    async def buy(pid: int = pid_path(), x_user_id: str = Header(...), idempotency_key: str = Header(...)):
        if not (0 < len(x_user_id) <= 64 and 0 < len(idempotency_key) <= 100):
            raise HTTPException(400, "X-User-Id (1-64 chars) and Idempotency-Key (1-100 chars) are required")
        r = await shop.buy(db, psp, pid, x_user_id, idempotency_key)
        return JSONResponse(r.body, status_code=r.status, headers=r.headers())

    @api.get("/orders/{oid}", tags=["shop"])
    async def get_order(oid: int = fw.Path(ge=1, le=2**62), x_user_id: str = Header(...)) -> dict:
        o = await shop.order(db, oid, x_user_id)
        if o is None:
            raise HTTPException(404, "no such order")
        return o

    @api.post("/admin/reset", tags=["admin"])
    async def reset(sale: SaleIn, x_admin_token: str | None = Header(None)) -> dict:
        admin(x_admin_token)
        return await shop.reset(db, sale.product_id, sale.stock, sale.starts_in, sale.price_cents, sale.name)

    @api.get("/admin/check/{pid}", tags=["admin"])
    async def check(pid: int = pid_path(), x_admin_token: str | None = Header(None)) -> dict:
        admin(x_admin_token)
        return await shop.check(db, pid)

    @api.post("/admin/reconcile", tags=["admin"])
    async def reconcile(older_than: float = fw.Query(30, ge=0), x_admin_token: str | None = Header(None)) -> dict:
        admin(x_admin_token)
        return await shop.reconcile(db, psp, older_than)

    @api.get("/health", tags=["meta"])
    def health() -> dict:
        return {"ok": True, "pid": os.getpid(), "strategy": shop.STRATEGY, "gate": shop.GATE, "driver": db.kind}

    return api
