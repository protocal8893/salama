import sqlite3
from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, Request

SCHEMA = """
create table if not exists users(id integer primary key, email text unique, name text, password text, role text, created text);
create table if not exists products(id integer primary key, name text, price text, stock integer, category text, tags text, image blob, image_type text);
create table if not exists orders(id integer primary key, user_id integer, status text, total text, created text);
create table if not exists order_items(order_id integer, product_id integer, quantity integer, price text);
"""


def connect(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(path, check_same_thread=False, timeout=10)
    con.row_factory = sqlite3.Row
    return con


def get_db(request: Request) -> Iterator[sqlite3.Connection]:
    con = connect(request.app.state.settings.database)
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


Db = Annotated[sqlite3.Connection, Depends(get_db)]
