"""Loopback HTTP adapter of :class:`docforge.workbench.Workbench`.

The process serves three static files, a JSON API and short-lived view
tickets.  Every API call needs the random token of this run in a request
header, which another web page cannot add.  The Host header must name this
loopback server, so a rebound DNS name is refused, and a browser's Origin
must be this page.  Request paths are looked up in fixed tables; no URL maps
to a file name.
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import sys
import threading
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from typing import Any, Callable, Mapping
from urllib.parse import parse_qsl, quote, urlsplit

from .service import Workbench, WorkbenchError

TOKEN_HEADER = "X-Docforge-Token"
MAX_BODY = 4 * 1024 * 1024
MAX_VIEWS = 32
_PAGE_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; "
             "frame-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
# Rendered documents run in an opaque origin: they cannot call the API or read the page.
_VIEW_CSP = {
    "text/html": "sandbox allow-scripts; connect-src 'none'; form-action 'none'; base-uri 'none'; frame-ancestors 'self'",
    "image/svg+xml": "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'self'",
    "application/pdf": "frame-ancestors 'self'",
}
_STATIC = {"/": ("index.html", "text/html; charset=utf-8"), "/workbench.js": ("workbench.js", "text/javascript"),
           "/workbench.css": ("workbench.css", "text/css")}


class _Refused(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code = status, code


def _view(server: "WorkbenchServer", result: tuple[dict[str, Any], bytes, str]) -> dict[str, Any]:
    record, payload, media = result
    return {**record, "media_type": media, "size": len(payload),
            "view": server.add_view(payload, media, record["filename"])}


# (method, path) -> (required fields, optional fields, operation)
_Operation = Callable[["WorkbenchServer", Workbench, dict[str, Any]], Any]
_ROUTES: dict[tuple[str, str], tuple[frozenset[str], frozenset[str], _Operation]] = {
    (method, "/api/" + path): (frozenset(required.split()), frozenset(optional.split()), operation)
    for method, path, required, optional, operation in (
        ("GET", "overview", "", "", lambda s, w, a: w.overview()),
        ("GET", "documents", "", "", lambda s, w, a: w.documents()),
        ("GET", "source", "path", "", lambda s, w, a: w.read_source(**a)),
        ("POST", "source/save", "path base_digest text", "allow_detach", lambda s, w, a: w.save_source(**a)),
        ("POST", "source/patch", "path anchor block_digest text", "allow_detach", lambda s, w, a: w.patch_block(**a)),
        ("GET", "figures", "", "", lambda s, w, a: w.figures()),
        ("GET", "figure", "id", "", lambda s, w, a: w.read_figure(**a)),
        ("POST", "figure/save", "id base_digest spec", "", lambda s, w, a: w.save_figure(**a)),
        ("POST", "figure/render", "id", "format spec", lambda s, w, a: _view(s, w.render_figure(**a))),
        ("GET", "data", "", "", lambda s, w, a: w.data()),
        ("GET", "data/inspect", "ref", "", lambda s, w, a: w.inspect_data(**a)),
        ("GET", "audit", "", "", lambda s, w, a: w.audit()),
        ("GET", "claims", "", "", lambda s, w, a: w.claims()),
        ("POST", "claims/review", "claim revision reviewer verdict", "note", lambda s, w, a: w.review_claim(**a)),
        ("GET", "configs", "", "", lambda s, w, a: w.configs()),
        ("POST", "configs/check", "request", "", lambda s, w, a: w.check_config(**a)),
        ("GET", "builds", "", "", lambda s, w, a: w.builds()),
        ("POST", "builds/run", "request", "", lambda s, w, a: w.build(**a)),
        ("POST", "artifact", "id", "", lambda s, w, a: _view(s, w.artifact(**a))),
        ("GET", "changes", "", "", lambda s, w, a: w.changes()),
    )
}


class WorkbenchServer(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows this option would let another program bind the same port.
    allow_reuse_address = os.name != "nt"

    def __init__(self, workbench: Workbench, port: int = 0) -> None:
        if not 0 <= port <= 65535:
            raise ValueError("invalid workbench port")
        self.workbench = workbench
        self.token = secrets.token_urlsafe(32)
        self._views: OrderedDict[str, tuple[bytes, str, str]] = OrderedDict()
        self._views_lock = threading.Lock()
        super().__init__(("127.0.0.1", port), _Handler)

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"

    @property
    def url(self) -> str:
        """The address to open.  The token is in the fragment, which browsers do not send."""

        return f"{self.origin}/#token={self.token}"

    def add_view(self, payload: bytes, media: str, filename: str) -> str:
        key = secrets.token_urlsafe(32)
        with self._views_lock:
            self._views[key] = (payload, media, filename)
            while len(self._views) > MAX_VIEWS:
                self._views.popitem(last=False)
        return f"/view/{key}"

    def get_view(self, key: str) -> tuple[bytes, str, str] | None:
        with self._views_lock:
            return self._views.get(key)


class _Handler(BaseHTTPRequestHandler):
    server: WorkbenchServer
    server_version = "docforge"
    sys_version = ""
    timeout = 30

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _send(self, status: int, payload: bytes, media: str, headers: Mapping[str, str] | None = None) -> None:
        self.send_response(status)
        values = {
            "Content-Type": media, "Content-Length": str(len(payload)), "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
            "Cross-Origin-Resource-Policy": "same-origin", "Cross-Origin-Opener-Policy": "same-origin",
            "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'", "Connection": "close",
            **(headers or {}),
        }
        for name, value in values.items():
            self.send_header(name, value)
        self.end_headers()
        self.close_connection = True
        if self.command != "HEAD":
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _json(self, status: int, value: Any) -> None:
        self._send(status, self.server.workbench.clean_json(value).encode("utf-8"), "application/json; charset=utf-8")

    def _one(self, name: str) -> str | None:
        values = self.headers.get_all(name) or []
        if len(values) > 1:
            raise _Refused(400, "request.headers", f"repeated {name} header")
        return values[0] if values else None

    def _check_origin(self, *, required: bool) -> None:
        port = self.server.server_port
        host = self._one("Host")
        if host not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
            raise _Refused(403, "request.host", "the Host header does not name this server")
        origin = self._one("Origin")
        if (origin is None and required) or (origin is not None and origin != f"http://{host}"):
            raise _Refused(403, "request.origin", "the Origin header does not name this page")
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            raise _Refused(403, "request.origin", "cross-site requests are refused")

    def _body(self) -> dict[str, Any]:
        if self._one("Transfer-Encoding") is not None:
            raise _Refused(411, "request.length", "chunked requests are not accepted")
        length = self._one("Content-Length")
        if length is None or not (length.isascii() and length.isdigit()):
            raise _Refused(411, "request.length", "a Content-Length is required")
        if len(length) > 12 or int(length) > MAX_BODY:
            raise _Refused(413, "request.size", f"a request body may hold at most {MAX_BODY} bytes")
        if (self._one("Content-Type") or "").partition(";")[0].strip().lower() != "application/json":
            raise _Refused(415, "request.type", "the request body must be application/json")
        try:
            value = json.loads(self.rfile.read(int(length)).decode("utf-8"))
        except (ValueError, RecursionError):
            raise _Refused(400, "request.json", "the request body is not valid JSON") from None
        if not isinstance(value, dict):
            raise _Refused(400, "request.json", "the request body must be an object")
        return value

    def _handle(self) -> None:
        try:
            self._route()
        except _Refused as error:
            self._json(error.status, {"error": {"code": error.code, "message": str(error)}})
        except TimeoutError:
            self.close_connection = True

    def _route(self) -> None:
        url = urlsplit(self.path)
        if url.scheme or url.netloc or not self.path.startswith("/") or self.path.startswith("//"):
            raise _Refused(400, "request.target", "the request target must be a path")
        method = "GET" if self.command == "HEAD" else self.command
        self._check_origin(required=method == "POST")
        if method == "GET" and url.path in _STATIC:
            name, media = _STATIC[url.path]
            payload = files(__package__).joinpath("static", name).read_bytes()
            return self._send(200, payload, media, {"Content-Security-Policy": _PAGE_CSP})
        if method == "GET" and url.path.startswith("/view/"):
            return self._show_view(url.path.removeprefix("/view/"))
        if not url.path.startswith("/api/"):
            raise _Refused(404, "request.unknown", "no such page")
        token = self._one(TOKEN_HEADER) or ""
        if not hmac.compare_digest(token.encode("utf-8", "replace"), self.server.token.encode("ascii")):
            raise _Refused(401, "request.token", "the workbench token is missing or wrong")
        route = _ROUTES.get((method, url.path))
        if route is None:
            known = any(path == url.path for _, path in _ROUTES)
            raise _Refused(405 if known else 404, "request.unknown", "no such operation")
        if method == "POST":
            values = self._body()
        else:
            pairs = parse_qsl(url.query, keep_blank_values=True)
            values = dict(pairs)
            if len(values) != len(pairs):
                raise _Refused(400, "request.fields", "a field is repeated")
        self._call(route, values)

    def _call(self, route: tuple[frozenset[str], frozenset[str], _Operation], values: dict[str, Any]) -> None:
        required, optional, operation = route
        if missing := required - values.keys():
            raise _Refused(400, "request.fields", f"missing field(s): {', '.join(sorted(missing))}")
        if unknown := values.keys() - required - optional:
            raise _Refused(400, "request.fields", f"{len(unknown)} unknown field(s)")
        workbench = self.server.workbench
        try:
            result = operation(self.server, workbench, values)
        except WorkbenchError as error:
            return self._json(error.status, {"error": {"code": error.code, "message": str(error), **error.details}})
        except FileNotFoundError as error:
            return self._json(404, {"error": {"code": "file.missing", "message": str(error)}})
        except (ValueError, TypeError, OSError, RuntimeError) as error:
            # Includes PlanningError, DataError and refused or escaping paths.
            code = getattr(error, "code", None)
            return self._json(422, {"error": {"code": code if isinstance(code, str) else "request.refused",
                                              "message": str(error)}})
        except Exception as error:  # noqa: BLE001 - the page gets a stable code, the terminal the exception type
            print(f"workbench operation failed: {type(error).__name__}", file=sys.stderr, flush=True)
            return self._json(500, {"error": {"code": "internal", "message": "the operation failed"}})
        self._json(200, result)

    def _show_view(self, key: str) -> None:
        view = self.server.get_view(key)
        if view is None:
            raise _Refused(404, "view.unknown", "this view has expired")
        payload, media, filename = view
        kind = media.partition(";")[0]
        inline = kind in _VIEW_CSP or kind in {"image/png", "text/plain"}
        name = quote(filename, safe="")
        self._send(200, payload, media, {
            "Content-Security-Policy": _VIEW_CSP.get(kind, "sandbox; default-src 'none'; frame-ancestors 'self'"),
            "Content-Disposition": f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{name}",
        })

    do_GET = do_HEAD = do_POST = _handle


def serve(workbench: Workbench, port: int = 0) -> int:
    """Serve until interrupted.  Prints the address, including the token, once."""

    with WorkbenchServer(workbench, port) as server:
        print(f"docforge workbench: {server.url}", flush=True)
        print("Open this private address in a browser on this computer. Press Ctrl+C to stop.", file=sys.stderr, flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


__all__ = ["MAX_BODY", "TOKEN_HEADER", "WorkbenchServer", "serve"]
