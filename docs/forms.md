# Forms and file uploads

[ภาษาไทย](forms.th.md)

The same as in FastAPI, with nothing extra to install (no `python-multipart`): the form is parsed in Rust.

## Fields

```python
from typing import Annotated
from salama import Form, Salama

app = Salama()

@app.post("/login")
def login(username: Annotated[str, Form(min_length=2)], password: Annotated[str, Form()], remember: bool = Form(False)):
    return {"hello": username}
```

Works with `<form method="post">` (urlencoded) and `multipart/form-data`. Types, limits, `alias=`,
defaults, enums and `list[...]` (a name sent several times) work as for query parameters, and errors
are the usual `422`. An empty text field counts as not sent.

Many fields? Use a model:

```python
class Signup(BaseModel):
    name: str
    age: int | None = None

@app.post("/signup")
def signup(data: Annotated[Signup, Form()]):
    return data
```

## Files

```python
from salama import File, Form, UploadFile

@app.post("/avatar")
async def avatar(file: UploadFile, caption: Annotated[str, Form()] = ""):
    data = await file.read()
    return {"name": file.filename, "type": file.content_type, "size": file.size}

@app.post("/album")
def album(files: list[UploadFile]):          # in a `def` handler read file.file
    return [len(f.file.read()) for f in files]

@app.post("/raw")
def raw(file: Annotated[bytes, File()]):     # just the content
    return len(file)
```

`file: UploadFile | None = None` makes it optional. `/docs` shows a file picker.

- **Size:** a request body may have 16 MB; more is answered with `413`. Change it with
  `Salama(max_body_bytes=100 * 1024 * 1024)`. The body is held in memory, not in a temporary file, so
  allow only what your server can hold for several uploads at once. A slow upload has 60 seconds
  (`body_timeout=`).
- **File names** come from the client. Never use `file.filename` as a path: make your own name.
- **Content type** also comes from the client. For pictures, `images.transform()` ([images](images.md))
  fails on anything that is not one.
- A file input where nothing was chosen counts as not sent: `422`, or the default if there is one.
- A form that is cut off or broken gets `400`.
- A form and a JSON body cannot be in one request; salama says so at startup.

## Without declaring the fields

```python
@app.post("/any")
def any_form(request: Request):
    form = request.form()             # `await request.form()` works too
    return {"names": list(form), "tags": form.getlist("tag")}
```

## Testing

```python
from salama.testclient import TestClient   # needs httpx

client = TestClient(app)
client.post("/login", data={"username": "ann", "password": "x"})
client.post("/avatar", files={"file": ("me.png", b"...", "image/png")}, data={"caption": "hi"})
```
