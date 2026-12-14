"""Единый формат ошибок: безопасный код и ID обращения, без персональных данных (§16)."""
import contextvars
import logging
import uuid

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse

log = logging.getLogger("sham")
request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")

MESSAGES = {
    "unauthenticated": "Требуется вход",
    "forbidden": "Действие недоступно для вашей роли",
    "not_found": "Запись не найдена",
    "version_conflict": "Запись изменилась, обновите страницу",
    "idempotency_conflict": "Ключ идемпотентности использован с другими данными",
    "validation": "Проверьте заполнение полей",
}


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str | None = None, fields: dict | None = None):
        self.status, self.code = status, code
        self.message = message or MESSAGES.get(code, code)
        self.fields = fields
        super().__init__(code)


def unauthorized():
    return ApiError(401, "unauthenticated")


def forbidden(msg: str | None = None):
    return ApiError(403, "forbidden", msg)


def not_found():
    return ApiError(404, "not_found")


def conflict(code: str = "version_conflict", msg: str | None = None):
    return ApiError(409, code, msg)


def invalid(msg: str, fields: dict | None = None):
    return ApiError(422, "validation", msg, fields)


def _wants_html(request: Request) -> bool:
    return not request.url.path.startswith("/api/") and "text/html" in request.headers.get("accept", "")


def install(app):
    from .web.render import render_error

    @app.middleware("http")
    async def request_id_mw(request: Request, call_next):
        rid = request.headers.get("x-request-id") or uuid.uuid4().hex[:16]
        request_id_var.set(rid)
        response = await call_next(request)
        response.headers["X-Request-ID"] = rid
        return response

    @app.exception_handler(ApiError)
    async def api_error(request: Request, exc: ApiError):
        rid = request_id_var.get()
        if _wants_html(request):
            if exc.status == 401:
                return RedirectResponse(f"/login?next={request.url.path}", status_code=303)
            return render_error(request, exc.status, exc.message, rid)
        body = {"error": {"code": exc.code, "message": exc.message, "requestId": rid}}
        if exc.fields:
            body["error"]["fields"] = exc.fields
        return JSONResponse(body, status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        rid = request_id_var.get()
        fields = {".".join(str(p) for p in e["loc"][1:]): e["type"] for e in exc.errors()}
        if _wants_html(request):
            return render_error(request, 422, "Проверьте заполнение полей: " + ", ".join(fields), rid)
        return JSONResponse({"error": {"code": "validation", "message": MESSAGES["validation"],
                                       "requestId": rid, "fields": fields}}, status_code=422)

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        rid = request_id_var.get()
        log.exception("unhandled error rid=%s path=%s", rid, request.url.path)
        if _wants_html(request):
            return render_error(request, 500, "Внутренняя ошибка", rid)
        return JSONResponse({"error": {"code": "internal", "message": "Внутренняя ошибка", "requestId": rid}},
                            status_code=500)
