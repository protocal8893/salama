"""Small app exercising dependencies, used by test_app.py."""
import sys

from salama import Depends, Header, Salama

app = Salama()
events: list[str] = []


def settings() -> dict:
    return {"prefix": "hi"}


def current_user(token: str = Header(None), cfg: dict = Depends(settings)) -> str:
    return f"{cfg['prefix']}:{token or 'anon'}"


def session():
    events.append("open")
    yield "sess"
    events.append("close")


async def async_session():
    events.append("aopen")
    yield "asess"
    events.append("aclose")


@app.get("/me")
def me(user: str = Depends(current_user), s: str = Depends(session), cfg: dict = Depends(settings)) -> dict:
    return {"user": user, "session": s, "prefix": cfg["prefix"]}


@app.get("/ame/{n}")
async def ame(n: int, user: str = Depends(current_user), s: str = Depends(async_session)) -> dict:
    return {"user": user, "session": s, "n": n}


@app.get("/events")
def get_events() -> list:
    return events


if __name__ == "__main__":
    app.run("127.0.0.1", int(sys.argv[1]), threads=2, loops=2)
