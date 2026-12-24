"""RFC 9457 problem+json errors and correlation-ID propagation for /api/v1.

Legacy /api/* routes keep their existing {"detail": ...} error shape.
"""
from __future__ import annotations

import re
import uuid
from contextvars import ContextVar

from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.metrics import record_problem_response

API_V1_PREFIX = "/api/v1"
PROBLEM_CONTENT_TYPE = "application/problem+json"
CORRELATION_HEADER = "X-Correlation-ID"
_VALID_CID = re.compile(r"^[A-Za-z0-9._:-]{8,100}$")
_correlation_id: ContextVar[str] = ContextVar("correlation_id", default="")

_TITLES = {400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found",
           409: "Conflict", 422: "Unprocessable Content", 428: "Precondition Required", 500: "Internal Server Error", 503: "Service Unavailable"}


def get_correlation_id() -> str:
    return _correlation_id.get()


class ProblemError(HTTPException):
    """HTTPException carrying a stable machine-readable problem code."""

    def __init__(self, status_code: int, code: str, detail: str, extra: dict | None = None):
        super().__init__(status_code=status_code, detail=detail)
        self.code = code
        self.extra = extra          # optional JSON-safe problem extension members (never secrets)


class CorrelationIdMiddleware:
    """Pure ASGI middleware: accept a sane inbound X-Correlation-ID or mint one; echo it back."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        inbound = ""
        for name, value in scope.get("headers", []):
            if name == b"x-correlation-id":
                inbound = value.decode("latin-1")
                break
        cid = inbound if _VALID_CID.match(inbound) else str(uuid.uuid4())
        scope.setdefault("state", {})["correlation_id"] = cid
        token = _correlation_id.set(cid)

        async def send_with_header(message):
            if message["type"] == "http.response.start":
                headers = [h for h in message.get("headers", []) if h[0].lower() != b"x-correlation-id"]
                headers.append((b"x-correlation-id", cid.encode("latin-1")))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_header)
        finally:
            _correlation_id.reset(token)


def problem_response(request: Request, status: int, detail: str, code: str | None = None, errors=None,
                     correlation_id: str | None = None, extra: dict | None = None) -> JSONResponse:
    cid = correlation_id if correlation_id is not None else get_correlation_id()
    record_problem_response(code, status)
    body = {
        "type": f"urn:aurora:problem:{code or ('http-' + str(status))}",
        "title": _TITLES.get(status, "Error"),
        "status": status,
        "detail": detail,
        "instance": request.url.path,
        "correlation_id": cid,
    }
    if code:
        body["code"] = code
    if errors is not None:
        body["errors"] = errors
    if extra:
        body.update({k: v for k, v in extra.items() if k not in body})
    return JSONResponse(body, status_code=status, media_type=PROBLEM_CONTENT_TYPE,
                        headers={CORRELATION_HEADER: cid})


def _is_v1(request: Request) -> bool:
    return request.url.path.startswith(API_V1_PREFIX + "/") or request.url.path == API_V1_PREFIX


def install_problem_handling(app: FastAPI) -> None:
    app.add_middleware(CorrelationIdMiddleware)

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException):
        if not _is_v1(request):
            return await http_exception_handler(request, exc)
        return problem_response(request, exc.status_code, str(exc.detail), getattr(exc, "code", None),
                                extra=getattr(exc, "extra", None))

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError):
        if not _is_v1(request):
            return await request_validation_exception_handler(request, exc)
        errors = [{"loc": [str(p) for p in e.get("loc", ())], "msg": e.get("msg", ""), "type": e.get("type", "")}
                  for e in exc.errors()]
        return problem_response(request, 422, "Request validation failed", "validation_error", errors)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        """Unhandled errors on /api/v1 -> problem+json 500 with correlation id and no internals.

        Runs in ServerErrorMiddleware (outside CorrelationIdMiddleware), so the id comes from the ASGI scope.
        Legacy routes keep Starlette's default 500 response.
        """
        if not _is_v1(request):
            from starlette.responses import PlainTextResponse
            return PlainTextResponse("Internal Server Error", status_code=500)
        cid = (request.scope.get("state") or {}).get("correlation_id", "")
        return problem_response(request, 500, "Internal server error", "internal_error", correlation_id=cid)
