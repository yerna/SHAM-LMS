"""Серверные страницы: вход, приглашения, восстановление, ссылка врача и рабочие места ролей.

Страница — оболочка с навигацией по ролям; данные и команды идут через API /api/v1, где сервер
проверяет права на каждый запрос. Видимость пунктов меню — только удобство, не механизм доступа."""
import secrets

from fastapi import APIRouter, Depends, Request, Form, UploadFile, File
from fastapi.responses import RedirectResponse, HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import clock
from ..adapters import oidc
from ..config import get_settings
from ..db import get_db, get_care_db
from ..errors import ApiError, forbidden
from ..models import Person, ClassGroup
from ..security import (COOKIE, Actor, optional_actor, load_actor, create_session, active_roles, guardian_children,
                        class_of, hash_token)
from ..services import directory, care
from .render import render

router = APIRouter(include_in_schema=False)

ANY = None
STAFF = "staff"
# путь → (шаблон, роли, которым страница показывается; None — любой вошедший, "staff" — сотрудники)
PAGES = {
    "/notifications": ("notifications.html", ANY),
    "/permits": ("permits.html", ("guardian", "homeroom", "deputy", "admin", "duty", "guard_head")),
    "/permits/{pid}": ("permit.html", ("guardian", "homeroom", "deputy", "admin", "duty", "guard_head")),
    "/guard": ("guard.html", ("guard", "duty", "guard_head")),
    "/incidents": ("incidents.html", STAFF),
    "/incidents/{iid}": ("incident.html", STAFF),
    "/teacher": ("teacher.html", ("teacher", "homeroom", "deputy")),
    "/teacher/lessons/{lid}": ("lesson.html", ("teacher", "homeroom", "deputy")),
    "/care/{sid}": ("care_brief.html", STAFF),
    "/nurse": ("nurse.html", ("nurse",)),
    "/hr": ("hr.html", ("hr", "guard_head", "guard", "duty", "it")),
    "/trips": ("trips.html", ANY),
    "/trips/{tid}": ("trip.html", ANY),
    "/projects": ("projects.html", ANY),
    "/projects/{pid}": ("project.html", ANY),
    "/portfolio/{sid}": ("portfolio.html", ANY),
    "/opportunities": ("opportunities.html", ANY),
    "/opportunities/manage": ("opp_manage.html", ("coordinator", "career", "admin", "deputy")),
    "/opportunities/{oid}": ("opportunity.html", ANY),
    "/staff/applications": ("applications.html", STAFF),
    "/staff/applications/{aid}": ("application.html", STAFF),
    "/events": ("events.html", STAFF),
    "/events/{eid}": ("event.html", ANY),
    "/presence": ("presence.html", ("director", "deputy", "guard", "duty", "guard_head", "homeroom", "admin")),
    "/bookings": ("bookings.html", ("pavilion", "admin", "deputy", "guard_head")),
    "/bookings/{bid}": ("booking.html", ("pavilion", "admin", "deputy", "guard_head")),
    "/admin/directory": ("directory.html", ("admin", "deputy", "hr", "it")),
    "/admin/imports": ("imports.html", ("admin", "deputy")),
    "/admin/calendars": ("calendars.html", ("admin", "pavilion", "coordinator")),
    "/admin/tasks": ("tasks.html", STAFF),
    "/admin/inbox": ("inbox.html", ("coordinator", "admin")),
    "/me/telegram": ("telegram.html", STAFF),
    "/admin/test": ("testbench.html", "test"),
}


def _set_cookie(resp, token: str):
    resp.set_cookie(COOKIE, token, httponly=True, samesite="lax", secure=not get_settings().is_test_mode,
                    max_age=get_settings().session_hours * 3600)


def _safe_next(nxt: str | None) -> str:
    return nxt if nxt and nxt.startswith("/") and not nxt.startswith("//") else "/"


def _allowed(actor: Actor, roles) -> bool:
    if roles is ANY:
        return True
    if roles == STAFF:
        return actor.is_staff
    if roles == "test":
        return get_settings().is_test_mode
    return bool(set(actor.role_names) & set(roles))


def _children(db: Session, actor: Actor) -> list[dict]:
    out = []
    for cid in actor.child_ids:
        p = db.get(Person, cid)
        cls = class_of(db, cid)
        out.append({"id": str(cid), "name": p.full_name, "class": db.get(ClassGroup, cls).code if cls else "—"})
    return sorted(out, key=lambda c: c["name"])


def _page(template: str, roles):
    async def handler(request: Request, db: Session = Depends(get_db)):
        actor = optional_actor(request, db)
        if not actor:
            return RedirectResponse(f"/login?next={request.url.path}", status_code=303)
        if actor.is_staff and not actor.session.mfa and get_settings().oidc_require_mfa:
            return RedirectResponse("/mfa", status_code=303)
        if not _allowed(actor, roles):
            raise forbidden()
        return render(request, template, params=dict(request.path_params), roles=actor.role_names,
                      child_ids=[str(c) for c in actor.child_ids], children=_children(db, actor), me=str(actor.id))
    return handler


for _path, (_tpl, _roles) in PAGES.items():
    router.add_api_route(_path, _page(_tpl, _roles), methods=["GET"], response_class=HTMLResponse)


# ------------------------------- Главная -------------------------------
@router.get("/", response_class=HTMLResponse)
async def home(request: Request, db: Session = Depends(get_db)):
    actor = optional_actor(request, db)
    if not actor:
        return RedirectResponse("/login", status_code=303)
    if actor.is_staff and not actor.session.mfa and get_settings().oidc_require_mfa:
        return RedirectResponse("/mfa", status_code=303)
    return render(request, "home.html", roles=actor.role_names, children=_children(db, actor), me=str(actor.id))


@router.get("/family", response_class=HTMLResponse)
async def family(request: Request):
    return RedirectResponse("/", status_code=303)


# ------------------------------- Вход -------------------------------
def _test_users(db: Session) -> list[dict]:
    from ..security import ROLE_TITLES
    out = []
    for p in db.scalars(select(Person).where(Person.status == "active").order_by(Person.kind, Person.last_name)):
        if p.kind == "student":
            if len([u for u in out if u["group"] == "Ученики"]) >= 6:
                continue
            cid = class_of(db, p.id)
            out.append({"id": str(p.id), "name": p.full_name, "group": "Ученики",
                        "roles": db.get(ClassGroup, cid).code if cid else ""})
            continue
        if p.kind == "guardian":
            if not guardian_children(db, p.id) or len([u for u in out if u["group"] == "Представители"]) >= 6:
                continue
            out.append({"id": str(p.id), "name": p.full_name, "group": "Представители", "roles": "представитель"})
            continue
        roles = sorted({r.role for r in active_roles(db, p.id)})
        if roles:
            out.append({"id": str(p.id), "name": p.full_name, "group": "Сотрудники",
                        "roles": ", ".join(ROLE_TITLES.get(r, r) for r in roles)})
    return out


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, db: Session = Depends(get_db)):
    s = get_settings()
    return render(request, "login.html", actor=None, csrf="", next=_safe_next(request.query_params.get("next")),
                  oidc=bool(s.oidc_issuer), users=_test_users(db) if s.is_test_mode else [])


@router.post("/login")
async def login_post(request: Request, login: str = Form(""), password: str = Form(""), next: str = Form("/"),
                     db: Session = Depends(get_db)):
    try:
        token = directory.password_login(db, login, password)
    except ApiError as e:
        db.rollback()
        return RedirectResponse(f"/login?err={e.message}", status_code=303)
    db.commit()
    resp = RedirectResponse(_safe_next(next), status_code=303)
    _set_cookie(resp, token)
    return resp


@router.post("/login/test")
async def login_test(personId: str = Form(...), next: str = Form("/"), db: Session = Depends(get_db)):
    """ТЕСТОВЫЙ РЕЖИМ: вход выбором синтетического пользователя. В рабочем режиме — 404."""
    token = directory.dev_login(db, personId)
    db.commit()
    resp = RedirectResponse(_safe_next(next), status_code=303)
    _set_cookie(resp, token)
    return resp


@router.get("/auth/oidc/start")
async def oidc_start(request: Request, next: str = "/"):
    if not get_settings().oidc_issuer:
        return RedirectResponse("/login?err=Вход через школьный аккаунт не настроен", status_code=303)
    url, st = oidc.authorize_url(str(request.url_for("oidc_callback")))
    resp = RedirectResponse(url, status_code=303)
    resp.set_cookie("sham_oidc", f"{st['state']}|{st['nonce']}|{st['verifier']}|{_safe_next(next)}", httponly=True,
                    samesite="lax", secure=not get_settings().is_test_mode, max_age=600)
    return resp


@router.get("/auth/oidc/callback", name="oidc_callback")
async def oidc_callback(request: Request, code: str = "", state: str = "", db: Session = Depends(get_db)):
    raw = request.cookies.get("sham_oidc", "")
    parts = raw.split("|")
    if len(parts) != 4 or not secrets.compare_digest(parts[0], state):
        return RedirectResponse("/login?err=Сеанс входа устарел, повторите", status_code=303)
    try:
        claims = oidc.exchange(code, str(request.url_for("oidc_callback")), parts[2], parts[1])
        acc, mfa = oidc.account_for(db, claims)
    except ApiError as e:
        db.rollback()
        return RedirectResponse(f"/login?err={e.message}", status_code=303)
    from ..services.common import audit
    audit(db, acc.person_id, "auth.login", "account", acc.id, method="oidc", mfa=mfa)
    token = create_session(db, acc, mfa=mfa)
    db.commit()
    resp = RedirectResponse(parts[3], status_code=303)
    _set_cookie(resp, token)
    resp.delete_cookie("sham_oidc")
    return resp


@router.get("/mfa", response_class=HTMLResponse)
async def mfa_page(request: Request, db: Session = Depends(get_db)):
    optional_actor(request, db)
    return render(request, "mfa.html")


@router.post("/logout")
async def logout(request: Request, csrf: str = Form(""), db: Session = Depends(get_db)):
    actor = load_actor(db, request.cookies.get(COOKIE))
    if actor and secrets.compare_digest(csrf, actor.session.csrf):
        actor.session.revoked_at, actor.session.revoked_reason = clock.now(), "logout"
        db.commit()
    resp = RedirectResponse("/login?msg=Вы вышли из портала", status_code=303)
    resp.delete_cookie(COOKIE)
    return resp


# ------------------------------- Приглашение и восстановление -------------------------------
@router.get("/invite/{token}", response_class=HTMLResponse)
async def invite_page(request: Request, token: str):
    return render(request, "invite.html", actor=None, csrf="", token=token)


@router.post("/invite/{token}")
async def invite_post(token: str, login: str = Form(""), password: str = Form(""), channel: str = Form("email"),
                      contact: str = Form(""), db: Session = Depends(get_db)):
    try:
        directory.accept_invitation(db, token, login, password, channel, contact)
    except ApiError as e:
        db.rollback()
        return RedirectResponse(f"/invite/{token}?err={e.message}", status_code=303)
    db.commit()
    return RedirectResponse("/login?msg=Учётная запись активирована, войдите с новым паролем", status_code=303)


@router.get("/recovery", response_class=HTMLResponse)
async def recovery_page(request: Request):
    return render(request, "recovery.html", actor=None, csrf="", token=None, test_token=None)


@router.post("/recovery", response_class=HTMLResponse)
async def recovery_post(request: Request, login: str = Form(""), db: Session = Depends(get_db)):
    token = directory.start_recovery(db, login)
    db.commit()
    return render(request, "recovery.html", actor=None, csrf="", token=None, sent=True,
                  test_token=token if get_settings().is_test_mode else None)


@router.get("/recovery/{token}", response_class=HTMLResponse)
async def recovery_token_page(request: Request, token: str):
    return render(request, "recovery.html", actor=None, csrf="", token=token, test_token=None)


@router.post("/recovery/{token}")
async def recovery_finish(token: str, password: str = Form(""), db: Session = Depends(get_db)):
    try:
        directory.finish_recovery(db, token, password)
    except ApiError as e:
        db.rollback()
        return RedirectResponse(f"/recovery/{token}?err={e.message}", status_code=303)
    db.commit()
    return RedirectResponse("/login?msg=Пароль изменён, все прежние сеансы завершены", status_code=303)


# ------------------------------- Ссылка врача (CARE-01) -------------------------------
@router.get("/doctor/{token}", response_class=HTMLResponse)
async def doctor_page(request: Request, token: str):
    return render(request, "doctor.html", actor=None, csrf="", token=token, done=False)


@router.post("/doctor/{token}", response_class=HTMLResponse)
async def doctor_post(request: Request, token: str, code: str = Form(""), license: str = Form(""),
                      documentDate: str = Form(""), reviewDue: str = Form(""), signs: str = Form(""),
                      actions: str = Form(""), suppliesLocation: str = Form(""), authorizedPersons: str = Form(""),
                      emergencyContacts: str = Form(""), file: UploadFile | None = File(None),
                      db: Session = Depends(get_db), cdb: Session = Depends(get_care_db)):
    """Врач загружает документ по одноразовой ссылке после проверки кода и номера лицензии.
    Документ попадает к медсестре на проверку; публикует только медсестра."""
    data = {"documentDate": documentDate, "reviewDue": reviewDue, "signs": signs, "actions": actions,
            "suppliesLocation": suppliesLocation, "authorizedPersons": authorizedPersons,
            "emergencyContacts": emergencyContacts}
    f = None
    if file is not None and file.filename:
        f = (file.filename, file.content_type or "application/octet-stream", await file.read())
    try:
        care.doctor_upload(db, cdb, token, code, license, data, f)
    except ApiError as e:
        db.rollback()
        cdb.rollback()
        return render(request, "doctor.html", status_code=e.status, actor=None, csrf="", token=token, done=False,
                      err=e.message)
    cdb.commit()
    db.commit()
    return render(request, "doctor.html", actor=None, csrf="", token=token, done=True)
