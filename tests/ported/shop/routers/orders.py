import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Body, Depends, Header, Query, WebSocket, WebSocketDisconnect, WebSocketException, status

from ..auth import Buyer, Admin, read_token
from ..db import Db
from ..errors import OutOfStock, ShopError
from ..schemas import OrderIn, OrderLine, OrderOut

router = APIRouter(tags=["orders"])


class Feed:
    def __init__(self) -> None:
        self.clients: list[WebSocket] = []

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self.clients.append(ws)

    async def broadcast(self, message: dict) -> None:
        for ws in list(self.clients):
            await ws.send_json(message)


feed = Feed()


def load(db, order_id: int) -> OrderOut:
    o = db.execute("select * from orders where id=?", (order_id,)).fetchone()
    if not o:
        raise ShopError("no_order", "no such order", 404)
    lines = db.execute("select product_id, quantity from order_items where order_id=? order by product_id", (order_id,)).fetchall()
    return OrderOut(**dict(o), lines=[OrderLine(**dict(x)) for x in lines])


@router.post("/orders", status_code=201)
async def place(order: OrderIn, user: Buyer, db: Db, idempotency_key: Annotated[str | None, Header()] = None) -> OrderOut:
    total = Decimal(0)
    cur = db.execute("insert into orders(user_id,status,created) values(?,?,?)", (user["id"], "new", datetime.now(timezone.utc).isoformat()))
    for line in order.lines:
        p = db.execute("select * from products where id=?", (line.product_id,)).fetchone()
        if not p:
            raise ShopError("no_product", f"no product {line.product_id}", 404)
        if p["stock"] < line.quantity:
            raise OutOfStock(p["name"])
        db.execute("update products set stock=stock-? where id=?", (line.quantity, line.product_id))
        db.execute("insert into order_items values(?,?,?,?)", (cur.lastrowid, line.product_id, line.quantity, p["price"]))
        total += Decimal(p["price"]) * line.quantity
    db.execute("update orders set total=? where id=?", (str(total), cur.lastrowid))
    await feed.broadcast({"event": "order", "id": cur.lastrowid, "total": str(total)})
    return load(db, cur.lastrowid)


@router.get("/orders", response_model=list[OrderOut])
async def mine(user: Buyer, db: Db, since: datetime | None = None, state: Annotated[list[str], Query(alias="status")] = ["new", "sent"]):
    ids = db.execute("select id,status,created from orders where user_id=?", (user["id"],)).fetchall()
    return [load(db, r["id"]) for r in ids if r["status"] in state and (not since or datetime.fromisoformat(r["created"]) >= since)]


@router.post("/orders/{order_id}/status")
async def set_status(order_id: int, value: Annotated[str, Body(embed=True, pattern="^(new|sent|cancelled)$")], admin: Admin, db: Db) -> OrderOut:
    load(db, order_id)
    db.execute("update orders set status=? where id=?", (value, order_id))
    return load(db, order_id)


async def ws_user(ws: WebSocket, token: str | None = None) -> int:
    data = token and read_token(token, ws.app.state.settings.secret)
    if not data:
        raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="login first")
    return data["sub"]


@router.websocket("/orders/feed")
async def orders_feed(ws: WebSocket, user_id: Annotated[int, Depends(ws_user)]):
    await feed.connect(ws)
    try:
        while True:
            text = await ws.receive_text()
            await ws.send_text(f"{user_id}: {text}")
    except WebSocketDisconnect:
        feed.clients.remove(ws)
