from functools import lru_cache

from pydantic import BaseModel


class Settings(BaseModel):
    app_name: str = "Shop API"
    secret: str = "test-secret"
    database: str = "shop.db"
    page_size: int = 20


@lru_cache
def get_settings() -> Settings:
    return Settings()
