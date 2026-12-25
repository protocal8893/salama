import csv
import io
import json
import sqlite3
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, HTTPException, Path, Query, Request, Response, UploadFile, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ..auth import current_user, Admin
from ..config import get_settings
from ..db import Db
from ..schemas import Category, Page, Problem, ProductIn, ProductOut, ProductPatch

router = APIRouter(prefix="/products", tags=["products"], responses={404: {"model": Problem, "description": "No such product"}})


class Paging:
    def __init__(self, limit: Annotated[int, Query(ge=1, le=100)] = get_settings().page_size, offset: Annotated[int, Query(ge=0)] = 0):
        self.limit, self.offset = limit, offset


class Filters(BaseModel):
    model_config = {"extra": "forbid"}
    q: str | None = Field(None, max_length=50)
    category: Category | None = None
    min_price: Decimal | None = None
    tag: list[str] = []


def out(request: Request, r: sqlite3.Row) -> ProductOut:
    return ProductOut(**{k: r[k] for k in ("id", "name", "price", "stock", "category")}, tags=json.loads(r["tags"]),
                      image_url=str(request.url_for("product_image", product_id=r["id"])) if r["image_type"] else None)


def get_product(product_id: Annotated[int, Path(ge=1, title="Product id")], db: Db) -> sqlite3.Row:
    r = db.execute("select * from products where id=?", (product_id,)).fetchone()
    if r is None:
        raise HTTPException(status_code=404, detail="Product not found")
    return r


Product = Annotated[sqlite3.Row, Depends(get_product)]


@router.get("", response_model=Page[ProductOut])
@router.get("/", response_model=Page[ProductOut], include_in_schema=False)
def list_products(request: Request, db: Db, page: Annotated[Paging, Depends()], tag: Annotated[list[str] | None, Query()] = None,
                  q: str | None = None, category: Category | None = None, sort: Annotated[str, Query(pattern="^-?(name|price)$")] = "name"):
    rows = db.execute("select * from products").fetchall()
    rows = [r for r in rows if (not q or q.lower() in r["name"].lower()) and (not category or r["category"] == category.value)
            and (not tag or set(tag) <= set(json.loads(r["tags"])))]
    key = sort.lstrip("-")
    rows.sort(key=lambda r: Decimal(r[key]) if key == "price" else r[key], reverse=sort.startswith("-"))
    part = rows[page.offset:page.offset + page.limit]
    more = page.offset + page.limit < len(rows)
    return {"items": [out(request, r) for r in part], "total": len(rows),
            "next": str(request.url.include_query_params(offset=page.offset + page.limit)) if more else None}


@router.get("/search")
def search(filters: Annotated[Filters, Query()]) -> Filters:
    return filters


@router.get("/export.csv", response_class=StreamingResponse, dependencies=[Depends(current_user)])
def export(db: Db):
    rows = db.execute("select id,name,price from products order by id").fetchall()

    def lines():
        for r in [("id", "name", "price"), *map(tuple, rows)]:
            f = io.StringIO()
            csv.writer(f).writerow(r)
            yield f.getvalue()
    return StreamingResponse(lines(), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=products.csv"})


@router.post("", status_code=201, response_model=ProductOut)
def create(product: ProductIn, admin: Admin, db: Db, request: Request, response: Response):
    cur = db.execute("insert into products(name,price,stock,category,tags) values(?,?,?,?,?)",
                     (product.name, str(product.price), product.stock, product.category.value, json.dumps(sorted(product.tags))))
    response.headers["Location"] = str(request.url_for("read_product", product_id=cur.lastrowid))
    return out(request, get_product(cur.lastrowid, db))


@router.get("/{product_id}", response_model=ProductOut, name="read_product")
def read(request: Request, response: Response, product: Product):
    response.headers["Cache-Control"] = "max-age=60"
    return out(request, product)


@router.patch("/{product_id}", response_model=ProductOut)
def patch(change: ProductPatch, product: Product, admin: Admin, db: Db, request: Request):
    for k, v in change.model_dump(exclude_unset=True).items():
        db.execute(f"update products set {k}=? where id=?", (str(v) if isinstance(v, Decimal) else v, product["id"]))
    return out(request, get_product(product["id"], db))


@router.delete("/{product_id}", status_code=status.HTTP_204_NO_CONTENT, response_class=Response)
def delete(product: Product, admin: Admin, db: Db):
    db.execute("delete from products where id=?", (product["id"],))


@router.put("/{product_id}/image")
async def upload(product: Product, admin: Admin, db: Db, image: Annotated[UploadFile, File(description="PNG or JPEG")],
                 alt: Annotated[str, Form(max_length=40)] = ""):
    if image.content_type not in ("image/png", "image/jpeg"):
        raise HTTPException(415, detail={"allowed": ["image/png", "image/jpeg"], "got": image.content_type})
    data = await image.read()
    db.execute("update products set image=?, image_type=? where id=?", (data, image.content_type, product["id"]))
    return {"name": image.filename, "size": len(data), "alt": alt}


@router.get("/{product_id}/image", name="product_image")
def image(product: Product):
    if not product["image_type"]:
        raise HTTPException(404, "no image")
    return Response(content=product["image"], media_type=product["image_type"])
