"""SHAM School — закрытый школьный портал (lms.sham.edu.kz)."""
import logging

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
import os

from . import errors
from .api import core_routes, safety_routes, learning_routes
from .config import get_settings

logging.basicConfig(level=logging.INFO)

app = FastAPI(title="SHAM School API", version="1.0.0", openapi_url="/api/v1/openapi.json",
              docs_url="/api/v1/docs",
              description="Контракт API v1 (§16 ТЗ). Ошибки: 401/403/404/409/422 с безопасным кодом и requestId. "
                          "Команды принимают заголовок Idempotency-Key.")
errors.install(app)

if not get_settings().is_test_mode:
    # Рабочий режим не стартует с небезопасной конфигурацией (SEC-02)
    from .cli import check_config
    if check_config():
        raise SystemExit("Конфигурация рабочего режима неполная: см. сообщения выше и .env.example")
app.include_router(core_routes.router)
app.include_router(safety_routes.router)
app.include_router(learning_routes.router)

from .web import pages  # noqa: E402
app.include_router(pages.router)
app.mount("/static", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "web", "static")), name="static")


@app.get("/healthz", include_in_schema=False)
def healthz():
    return {"ok": True, "mode": get_settings().app_mode}
