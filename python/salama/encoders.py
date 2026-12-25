"""As `fastapi.encoders`."""
import dataclasses
from collections import deque
from typing import Any

__all__ = ["jsonable_encoder"]


def jsonable_encoder(obj: Any, include: Any = None, exclude: Any = None, by_alias: bool = True, exclude_unset: bool = False,
                     exclude_defaults: bool = False, exclude_none: bool = False, custom_encoder: dict | None = None,
                     sqlalchemy_safe: bool = True) -> Any:
    """`obj` (models, dataclasses, dates, Decimals, sets... in dicts and lists) as plain JSON data."""
    from pydantic import BaseModel
    from pydantic_core import PydanticSerializationError, to_jsonable_python

    custom = custom_encoder or {}
    dump = {"by_alias": by_alias, "exclude_unset": exclude_unset, "exclude_defaults": exclude_defaults, "exclude_none": exclude_none}

    def walk(o: Any, include: Any = None, exclude: Any = None) -> Any:
        for tp, encode in custom.items():
            if isinstance(o, tp):
                return encode(o)
        if o is None or type(o) in (str, int, float, bool):
            return o
        if isinstance(o, BaseModel):
            if custom:
                return walk(o.model_dump(include=include, exclude=exclude, **dump))
            return o.model_dump(mode="json", include=include, exclude=exclude, **dump)
        if dataclasses.is_dataclass(o) and not isinstance(o, type):
            o = {f.name: getattr(o, f.name) for f in dataclasses.fields(o)}
        if isinstance(o, dict):
            return {walk(k): walk(v) for k, v in o.items()
                    if (include is None or k in include) and (exclude is None or k not in exclude)
                    and not (exclude_none and v is None)
                    and not (sqlalchemy_safe and isinstance(k, str) and k.startswith("_sa"))}
        if isinstance(o, (list, tuple, set, frozenset, deque)) or hasattr(o, "__next__"):
            return [walk(v) for v in o]
        try:
            return to_jsonable_python(o, by_alias=by_alias)
        except PydanticSerializationError:
            try:
                data = dict(o)
            except (TypeError, ValueError):
                try:
                    data = vars(o)
                except TypeError:
                    raise ValueError(f"cannot make JSON of {type(o).__name__}: {o!r}") from None
            return walk(data, include, exclude)

    return walk(obj, include, exclude)
