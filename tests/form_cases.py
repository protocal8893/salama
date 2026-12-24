"""Requests for tests/app_form.py and their answers: (name, path, httpx arguments, status, answer).
The answer of a 422 is its [(type, loc)]."""
BLOB = bytes(range(256)) * 4096  # 1 MB with every byte, CR LF and "--" in it
MP = {"content-type": "multipart/form-data; boundary=XX"}


def part(disposition: str, content: bytes = b"1", end: bytes = b"\r\n--XX--\r\n") -> bytes:
    return b"--XX\r\nContent-Disposition: form-data" + disposition.encode() + b"\r\n\r\n" + content + end


def info(name: str, kind: str, data: bytes) -> dict:
    return {"name": name, "type": kind, "size": len(data), "len": len(data), "sum": sum(data) % 65521}


T = {"n": 1, "price": 1.5, "color": "red", "note": None, "tags": [], "nums": None, "code": "ab", "item": ""}
CASES = [
    ("login", "/login", {"data": {"username": "ann", "password": "p&=+% ก", "remember": "on"}}, 200,
     {"username": "ann", "password": "p&=+% ก", "remember": True}),
    ("login as multipart", "/login", {"files": {"username": (None, "ann"), "password": (None, "x\r\ny")}}, 200,
     {"username": "ann", "password": "x\r\ny", "remember": False}),
    ("missing fields", "/login", {"data": {"username": "a"}}, 422,
     [("string_too_short", ["body", "username"]), ("missing", ["body", "password"])]),
    ("no body", "/login", {}, 422, [("missing", ["body", "username"]), ("missing", ["body", "password"])]),
    ("JSON sent to a form", "/login", {"json": {"username": "ann", "password": "p"}}, 422,
     [("missing", ["body", "username"]), ("missing", ["body", "password"])]),
    ("an empty field counts as missing", "/login", {"data": {"username": "ann", "password": ""}}, 422,
     [("missing", ["body", "password"])]),
    ("a file for a text field", "/login", {"files": {"username": ("a.txt", b"ann"), "password": (None, "p")}}, 422,
     [("string_type", ["body", "username"])]),
    ("types: defaults", "/types", {"data": {"n": "1"}}, 200, T),
    ("types: all", "/types", {"data": {"n": "2", "price": "3", "color": "blue", "note": "hi", "tags": ["a", "b"],
                                       "nums": ["1", "2"], "code": "xyz", "item-name": "z"}}, 200,
     {"n": 2, "price": 3.0, "color": "blue", "note": "hi", "tags": ["a", "b"], "nums": [1, 2], "code": "xyz", "item": "z"}),
    ("types: one value for a list", "/types", {"data": {"n": "1", "tags": "a"}}, 200, {**T, "tags": ["a"]}),
    ("types: empty fields use the default", "/types", {"data": {"n": "1", "price": "", "note": "", "code": ""}}, 200, T),
    ("types: the last value wins", "/types", {"data": {"n": ["7", "8"]}}, 200, {**T, "n": 8}),
    ("types: errors", "/types", {"data": {"n": "0", "price": "x", "color": "green", "nums": ["1", "x"]}}, 422,
     [("greater_than_equal", ["body", "n"]), ("float_parsing", ["body", "price"]), ("enum", ["body", "color"]),
      ("int_parsing", ["body", "nums", 1])]),
    ("types: pattern", "/types", {"data": {"n": "1", "code": "A1"}}, 422, [("string_pattern_mismatch", ["body", "code"])]),
    ("model", "/model", {"data": {"name": "ann", "age": "30", "langs": ["th", "en"]}}, 200,
     {"name": "ann", "age": 30, "langs": ["th", "en"]}),
    ("model: one value for a list", "/model", {"data": {"name": "ann", "langs": "th"}}, 200,
     {"name": "ann", "age": None, "langs": ["th"]}),
    ("model: validator", "/model", {"data": {"name": "a b"}}, 422, [("value_error", ["body", "name"])]),
    ("model: missing", "/model", {}, 422, [("missing", ["body", "name"])]),
    ("model: extra='forbid'", "/strict", {"data": {"a": "1", "b": "2"}}, 422, [("extra_forbidden", ["body", "b"])]),
    ("upload", "/upload", {"files": {"file": ("รูป.bin", BLOB, "image/png")}, "data": {"title": "t"}}, 200,
     {**info("รูป.bin", "image/png", BLOB), "title": "t"}),
    ("upload: empty file", "/upload", {"files": {"file": ("e.txt", b"")}}, 200, {**info("e.txt", "text/plain", b""), "title": "none"}),
    ("upload: missing", "/upload", {"data": {"title": "t"}}, 422, [("missing", ["body", "file"])]),
    ("upload: text for a file", "/upload", {"files": {"file": (None, "text")}}, 422, [("value_error", ["body", "file"])]),
    ("upload: def handler", "/upload/sync", {"files": {"file": ("a.txt", b"hello")}}, 200,
     {"first": "hel", "len": 5, "header": "text/plain"}),
    ("upload: bytes", "/upload/bytes", {"files": {"file": ("a", b"12345")}}, 200, {"len": 5}),
    ("upload: bytes, max_length", "/upload/small", {"files": {"file": ("a", b"12345")}}, 422, [("bytes_too_long", ["body", "file"])]),
    ("upload: several", "/upload/many", {"files": [("files", ("a.txt", b"a")), ("files", ("b.txt", b"bb")), ("parts", ("c", b"ccc"))]},
     200, {"files": [info("a.txt", "text/plain", b"a"), info("b.txt", "text/plain", b"bb")], "parts": [3]}),
    ("upload: optional, none", "/upload/optional", {}, 200, {"got": False}),
    ("upload: optional", "/upload/optional", {"files": {"file": ("a.txt", b"a")}}, 200, {"got": "a.txt"}),
    ("upload: file input left empty", "/upload/optional", {"content": part('; name="file"; filename=""', b""), "headers": MP}, 200, {"got": False}),
    ("upload: required, input left empty", "/upload", {"content": part('; name="file"; filename=""', b""), "headers": MP}, 422,
     [("missing", ["body", "file"])]),
    ("upload: several, one input left empty", "/upload/many", {"content": part('; name="files"; filename=""', b"", b"\r\n")
     + part('; name="files"; filename="a"\r\nContent-Type: text/plain', b"x"), "headers": MP}, 200,
     {"files": [info("a", "text/plain", b"x")], "parts": []}),
    ("model with a file", "/model/file", {"data": {"title": "t"}, "files": {"file": ("a.txt", b"abc")}}, 200, {"title": "t", "len": 3}),
    ("model with a file, input left empty", "/model/file", {"content": part('; name="file"; filename=""', b"", b"\r\n")
     + part('; name="title"', b"t"), "headers": MP}, 200, {"title": "t", "len": None}),
    ("dependency with a form field", "/dep", {"data": {"user": "ann", "x": "2"}}, 200, {"user": "ANN", "x": 2}),
    ("request.form()", "/raw", {"data": {"a": ["1", "2"]}, "files": {"f": ("x.txt", b"x")}}, 200,
     {"keys": ["a", "f"], "a": ["1", "2"], "last": "2", "file": "x.txt"}),
    ("request.form(): no form", "/raw", {"json": {}}, 200, {"keys": [], "a": [], "last": None, "file": None}),
    ("broken: no boundary", "/login", {"content": part('; name="a"'), "headers": {"content-type": "multipart/form-data"}}, 400, None),
    ("broken: cut off", "/login", {"content": part('; name="a"', end=b""), "headers": MP}, 400, None),
    ("broken: a part without a name", "/login", {"content": part(""), "headers": MP}, 400, None),
    ("broken: too many fields", "/login", {"content": part('; name="a"', end=b"\r\n") * 1001 + b"--XX--\r\n", "headers": MP}, 400, None),
    ("broken body, request.form()", "/raw", {"content": part('; name="a"', end=b""), "headers": MP}, 400, None),
]


def answer(r):
    if r.status_code == 422:
        return [(e["type"], e["loc"]) for e in r.json()["detail"]]
    return r.json() if r.status_code == 200 else None
