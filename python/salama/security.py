"""As `fastapi.security`: OAuth2, Bearer, Basic, Digest, API keys and OpenID Connect.

These read the credentials from the request (or answer 401) and put the "Authorize" button in /docs.
Checking the credentials is your code. See docs/security.md."""
import base64
import dataclasses
from typing import Annotated, Any, Literal

from . import Form, HTTPException, Request, SecurityScopes, _SecurityBase as SecurityBase

__all__ = ["APIKeyCookie", "APIKeyHeader", "APIKeyQuery", "HTTPAuthorizationCredentials", "HTTPBasic",
           "HTTPBasicCredentials", "HTTPBearer", "HTTPDigest", "OAuth2", "OAuth2AuthorizationCodeBearer",
           "OAuth2PasswordBearer", "OAuth2PasswordRequestForm", "OAuth2PasswordRequestFormStrict", "OpenIdConnect",
           "SecurityBase", "SecurityScopes"]


@dataclasses.dataclass
class HTTPBasicCredentials:
    username: str
    password: str = dataclasses.field(repr=False)  # not in logs


@dataclasses.dataclass
class HTTPAuthorizationCredentials:
    scheme: str
    credentials: str = dataclasses.field(repr=False)


def _authorization(request: Any) -> tuple[str, str]:
    """("Bearer", "abc") from `Authorization: Bearer abc`; ("", "") without the header."""
    scheme, _, param = (request.headers.get("authorization") or "").partition(" ")
    return scheme, param.strip()


class _Scheme(SecurityBase):
    _challenge = "Bearer"  # WWW-Authenticate of the 401

    def __init__(self, model: dict, scheme_name: str | None, description: str | None, auto_error: bool):
        self.model = {**model, "description": description} if description else model
        self.scheme_name = scheme_name or type(self).__name__
        self.auto_error = auto_error

    def make_not_authenticated_error(self) -> HTTPException:
        return HTTPException(401, "Not authenticated", headers={"WWW-Authenticate": self._challenge})

    def _missing(self) -> None:
        if self.auto_error:
            raise self.make_not_authenticated_error()


# -- Authorization: <scheme> ... ---------------------------------------------
class HTTPBase(_Scheme):
    def __init__(self, *, scheme: str, scheme_name: str | None = None, description: str | None = None,
                 auto_error: bool = True, _extra: dict | None = None):
        super().__init__({"type": "http", "scheme": scheme, **(_extra or {})}, scheme_name, description, auto_error)
        self._challenge = scheme.title()

    def _check(self, salama_request_: Request) -> Any:
        scheme, param = _authorization(salama_request_)
        if not (scheme and param) or (type(self) is not HTTPBase and scheme.lower() != self.model["scheme"]):
            return self._missing()
        return HTTPAuthorizationCredentials(scheme, param)


class HTTPBearer(HTTPBase):
    """`Authorization: Bearer <token>` -> HTTPAuthorizationCredentials (`.credentials` is the token)."""

    def __init__(self, *, bearerFormat: str | None = None, scheme_name: str | None = None,
                 description: str | None = None, auto_error: bool = True):
        super().__init__(scheme="bearer", scheme_name=scheme_name, description=description, auto_error=auto_error,
                         _extra={"bearerFormat": bearerFormat} if bearerFormat else None)


class HTTPDigest(HTTPBase):
    """Only reads the header, as in FastAPI: it does not do the Digest calculation."""

    def __init__(self, *, scheme_name: str | None = None, description: str | None = None, auto_error: bool = True):
        super().__init__(scheme="digest", scheme_name=scheme_name, description=description, auto_error=auto_error)


class HTTPBasic(HTTPBase):
    """User name and password, asked for by the browser -> HTTPBasicCredentials."""

    def __init__(self, *, scheme_name: str | None = None, realm: str | None = None, description: str | None = None,
                 auto_error: bool = True):
        super().__init__(scheme="basic", scheme_name=scheme_name, description=description, auto_error=auto_error)
        self.realm = realm
        if realm:
            self._challenge = f'Basic realm="{realm}"'

    def _check(self, salama_request_: Request) -> Any:
        scheme, param = _authorization(salama_request_)
        if scheme.lower() != "basic":
            return self._missing()
        try:
            username, colon, password = base64.b64decode(param).decode().partition(":")
        except ValueError:
            colon = ""
        if not colon:  # sent but broken: an error even with auto_error=False
            raise self.make_not_authenticated_error()
        return HTTPBasicCredentials(username, password)


# -- API keys ------------------------------------------------------------------
class _APIKey(_Scheme):
    _challenge = "APIKey"
    _in = ""

    def __init__(self, *, name: str, scheme_name: str | None = None, description: str | None = None,
                 auto_error: bool = True):
        super().__init__({"type": "apiKey", "in": self._in, "name": name}, scheme_name, description, auto_error)
        self.name = name

    def _check(self, salama_request_: Request) -> str | None:
        return self._read(salama_request_) or self._missing()


class APIKeyQuery(_APIKey):
    _in = "query"

    def _read(self, request: Any) -> str | None:
        return request.query_params.get(self.name)


class APIKeyHeader(_APIKey):
    _in = "header"

    def _read(self, request: Any) -> str | None:
        return request.headers.get(self.name.lower())


class APIKeyCookie(_APIKey):
    _in = "cookie"

    def _read(self, request: Any) -> str | None:
        return request.cookies.get(self.name)


# -- OAuth2 and OpenID Connect ---------------------------------------------------
class OAuth2(_Scheme):
    """The base of the two below. flows: as in OpenAPI, {"password": {"tokenUrl": ..., "scopes": {...}}}.
    Gives the whole Authorization header."""

    def __init__(self, *, flows: Any = None, scheme_name: str | None = None, description: str | None = None,
                 auto_error: bool = True):
        if hasattr(flows, "model_dump"):
            flows = flows.model_dump(by_alias=True, exclude_none=True)
        super().__init__({"type": "oauth2", "flows": flows or {}}, scheme_name, description, auto_error)

    def _check(self, salama_request_: Request) -> str | None:
        return salama_request_.headers.get("authorization") or self._missing()


class _OAuth2Bearer(OAuth2):
    def _check(self, salama_request_: Request) -> str | None:
        scheme, param = _authorization(salama_request_)
        return param if scheme.lower() == "bearer" else self._missing()


def _flow(scopes: dict | None, **urls: str | None) -> dict:
    return {"scopes": scopes or {}, **{k: v for k, v in urls.items() if v is not None}}


class OAuth2PasswordBearer(_OAuth2Bearer):
    """The token of `Authorization: Bearer <token>`, as a str. tokenUrl: the route that gives out
    tokens (see OAuth2PasswordRequestForm); /docs logs in there."""

    def __init__(self, tokenUrl: str, scheme_name: str | None = None, scopes: dict[str, str] | None = None,
                 description: str | None = None, auto_error: bool = True, refreshUrl: str | None = None):
        super().__init__(flows={"password": _flow(scopes, tokenUrl=tokenUrl, refreshUrl=refreshUrl)},
                         scheme_name=scheme_name, description=description, auto_error=auto_error)


class OAuth2AuthorizationCodeBearer(_OAuth2Bearer):
    """The same, with tokens from another login server (authorization code flow)."""

    def __init__(self, authorizationUrl: str, tokenUrl: str, refreshUrl: str | None = None,
                 scheme_name: str | None = None, scopes: dict[str, str] | None = None, description: str | None = None,
                 auto_error: bool = True):
        flow = _flow(scopes, authorizationUrl=authorizationUrl, tokenUrl=tokenUrl, refreshUrl=refreshUrl)
        super().__init__(flows={"authorizationCode": flow}, scheme_name=scheme_name, description=description,
                         auto_error=auto_error)


class OpenIdConnect(OAuth2):
    """Only for /docs, as in FastAPI. Gives the whole Authorization header."""

    def __init__(self, *, openIdConnectUrl: str, scheme_name: str | None = None, description: str | None = None,
                 auto_error: bool = True):
        _Scheme.__init__(self, {"type": "openIdConnect", "openIdConnectUrl": openIdConnectUrl}, scheme_name,
                         description, auto_error)


class OAuth2PasswordRequestForm:
    """The form an OAuth2 login sends: `form: Annotated[OAuth2PasswordRequestForm, Depends()]`."""

    def __init__(self, *, grant_type: Annotated[Literal["password"] | None, Form()] = None,
                 username: Annotated[str, Form()],
                 password: Annotated[str, Form(json_schema_extra={"format": "password"})],
                 scope: Annotated[str, Form()] = "",
                 client_id: Annotated[str | None, Form()] = None,
                 client_secret: Annotated[str | None, Form(json_schema_extra={"format": "password"})] = None):
        self.grant_type = grant_type
        self.username = username
        self.password = password
        self.scopes = scope.split()
        self.client_id = client_id
        self.client_secret = client_secret


class OAuth2PasswordRequestFormStrict(OAuth2PasswordRequestForm):
    """The same, but `grant_type=password` must be sent, as the standard says."""

    def __init__(self, grant_type: Annotated[Literal["password"], Form()],
                 username: Annotated[str, Form()],
                 password: Annotated[str, Form(json_schema_extra={"format": "password"})],
                 scope: Annotated[str, Form()] = "",
                 client_id: Annotated[str | None, Form()] = None,
                 client_secret: Annotated[str | None, Form(json_schema_extra={"format": "password"})] = None):
        super().__init__(grant_type=grant_type, username=username, password=password, scope=scope,
                         client_id=client_id, client_secret=client_secret)
