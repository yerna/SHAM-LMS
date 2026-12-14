"""Рендеринг серверных страниц. Строки интерфейса — на русском, вынесены для казахской локализации (OPS-03)."""
import os

from fastapi import Request
from fastapi.templating import Jinja2Templates

from .. import clock
from ..config import get_settings
from .i18n import t

templates = Jinja2Templates(directory=os.path.join(os.path.dirname(__file__), "templates"))


def _fmt_dt(v, fmt="%d.%m.%Y %H:%M"):
    if not v:
        return "—"
    try:
        return clock.local(v).strftime(fmt)
    except Exception:
        return v.strftime("%d.%m.%Y") if hasattr(v, "strftime") else str(v)


def _fmt_time(v):
    return _fmt_dt(v, "%H:%M")


templates.env.filters["dt"] = _fmt_dt
templates.env.filters["tm"] = _fmt_time
templates.env.globals["t"] = t
templates.env.globals["settings"] = get_settings


def render(request: Request, name: str, status_code: int = 200, **ctx):
    actor = getattr(request.state, "actor", None)
    ctx.setdefault("actor", actor)
    ctx.setdefault("csrf", actor.session.csrf if actor else "")
    ctx.setdefault("flash", request.query_params.get("msg"))
    ctx.setdefault("err", request.query_params.get("err"))
    ctx["now"] = clock.now()
    ctx["test_mode"] = get_settings().is_test_mode
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


def render_error(request: Request, status: int, message: str, rid: str):
    return render(request, "error.html", status_code=status, status=status, message=message, rid=rid)
