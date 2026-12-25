from fastapi import FastAPI, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException


class ShopError(Exception):
    def __init__(self, code: str, message: str, http_status: int = status.HTTP_409_CONFLICT):
        self.code, self.message, self.http_status = code, message, http_status


class OutOfStock(ShopError):
    def __init__(self, name: str):
        super().__init__("out_of_stock", f"{name} is out of stock")


def install(app: FastAPI) -> None:
    @app.exception_handler(ShopError)
    async def shop_error(request: Request, exc: ShopError):
        return JSONResponse(status_code=exc.http_status, content={"code": exc.code, "message": exc.message, "path": request.url.path})

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        return JSONResponse({"code": f"http_{exc.status_code}", "message": exc.detail}, status_code=exc.status_code, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError):
        return JSONResponse(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            content=jsonable_encoder({"code": "invalid", "fields": [".".join(map(str, e["loc"])) for e in exc.errors()]}))
