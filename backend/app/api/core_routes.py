"""API: вход, справочник, импорт, уведомления, тестовый режим."""
import json
from datetime import datetime

from fastapi import APIRouter, Depends, Request, UploadFile, File, Form, Body
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import clock
from ..config import get_settings
from ..db import get_db
from ..errors import not_found, forbidden
from ..models import ClassGroup, Notification, ImportBatch, Person, ExternalRef
from ..security import Actor, current_actor, COOKIE
from ..services import directory, importer
from ..services.common import parse_dt
from .util import ser, command, akey

router = APIRouter(prefix="/api/v1")


class LoginIn(BaseModel):
    login: str
    password: str


@router.post("/auth/login", tags=["auth"])
def login(body: LoginIn, db: Session = Depends(get_db)):
    token = directory.password_login(db, body.login, body.password)
    db.commit()
    resp = JSONResponse({"token": token})
    resp.set_cookie(COOKIE, token, httponly=True, samesite="lax", secure=not get_settings().is_test_mode)
    return resp


@router.post("/auth/dev-login", tags=["auth", "test-mode"])
def dev_login(body: dict = Body(...), db: Session = Depends(get_db)):
    token = directory.dev_login(db, body.get("personId"))
    db.commit()
    return {"token": token, "testMode": True}


@router.post("/auth/logout", tags=["auth"])
async def logout(actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    actor.session.revoked_at, actor.session.revoked_reason = clock.now(), "logout"
    db.commit()
    return {"ok": True}


@router.post("/auth/reauth", tags=["auth"])
async def reauth(body: dict = Body(...), actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    directory.reauth(db, actor, body.get("password"))
    db.commit()
    return {"ok": True}


@router.post("/auth/invitations/accept", tags=["auth"])
def accept(body: dict = Body(...), db: Session = Depends(get_db)):
    acc = directory.accept_invitation(db, body.get("token", ""), body.get("login", ""), body.get("password", ""),
                                      body.get("channel", "email"), body.get("contact", ""))
    db.commit()
    return {"ok": True, "login": acc.login}


@router.post("/auth/recovery", tags=["auth"])
def recovery(body: dict = Body(...), db: Session = Depends(get_db)):
    token = directory.start_recovery(db, body.get("login", ""))
    db.commit()
    out = {"ok": True, "message": "Если логин существует, ссылка отправлена по подтверждённому каналу"}
    if token and get_settings().is_test_mode:
        out["testToken"] = token
    return out


@router.post("/auth/recovery/complete", tags=["auth"])
def recovery_complete(body: dict = Body(...), db: Session = Depends(get_db)):
    directory.finish_recovery(db, body.get("token", ""), body.get("password", ""))
    db.commit()
    return {"ok": True}


@router.get("/me", tags=["auth"])
async def me(actor: Actor = Depends(current_actor)):
    return {"person": ser(actor.person), "roles": actor.role_names, "children": [str(c) for c in actor.child_ids],
            "mfa": actor.session.mfa}


# ------------------------------- Справочник -------------------------------
@router.get("/people", tags=["directory"])
async def people(q: str | None = None, kind: str | None = None, classId: str | None = None,
                 actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    rows = directory.search_people(db, actor, q, kind, classId)
    if not actor.any("admin", "deputy", "hr", "it"):
        return [{"id": str(p.id), "name": p.full_name, "kind": p.kind} for p in rows]
    return ser(rows)


@router.post("/people", tags=["directory"], status_code=201)
async def create_person(request: Request, body: dict = Body(...), actor: Actor = Depends(current_actor),
                        db: Session = Depends(get_db)):
    return command(db, akey(actor), request, body, lambda: ser(directory.create_person(db, actor, body)), 201)


@router.get("/people/{pid}", tags=["directory"])
async def person(pid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    c = directory.person_card(db, actor, pid)
    return {"person": ser(c["person"]), "roles": ser(c["roles"]), "refs": ser(c["refs"]),
            "employment": ser(c["employment"]),
            "links": [{"link": ser(l), "guardian": g.full_name, "student": s.full_name} for l, g, s in c["links"]]}


@router.post("/people/{pid}/roles", tags=["directory"], status_code=201)
async def grant(pid: str, request: Request, body: dict = Body(...), actor: Actor = Depends(current_actor),
                db: Session = Depends(get_db)):
    return command(db, akey(actor), request, body, lambda: ser(directory.grant_role(
        db, actor, pid, body.get("role"), body.get("scopeType"), body.get("scopeId"), body.get("validFrom"),
        body.get("validTo"), body.get("reason"))), 201)


@router.post("/roles/{rid}/revoke", tags=["directory"])
async def revoke(rid: str, request: Request, body: dict = Body(default={}), actor: Actor = Depends(current_actor),
                 db: Session = Depends(get_db)):
    return command(db, akey(actor), request, body, lambda: ser(directory.revoke_role(db, actor, rid, body.get("reason", ""))))


@router.post("/guardian-links", tags=["directory"], status_code=201)
async def add_link(request: Request, body: dict = Body(...), actor: Actor = Depends(current_actor),
                   db: Session = Depends(get_db)):
    return command(db, akey(actor), request, body, lambda: ser(directory.add_guardian_link(
        db, actor, body.get("guardianId"), body.get("studentId"), body.get("relation"), body.get("validFrom"),
        body.get("validTo"))), 201)


@router.post("/guardian-links/{lid}/verify", tags=["directory"])
async def verify_link(lid: str, request: Request, body: dict = Body(...), actor: Actor = Depends(current_actor),
                      db: Session = Depends(get_db)):
    return command(db, akey(actor), request, body, lambda: ser(directory.verify_link(db, actor, lid, body.get("status"))))


@router.post("/people/{pid}/invite", tags=["directory"])
async def invite(pid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    token = directory.invite_guardian(db, actor, pid)
    db.commit()
    link = f"{get_settings().base_url}/invite/{token}"
    return {"ok": True, **({"testLink": link} if get_settings().is_test_mode else {})}


@router.post("/people/{pid}/block", tags=["directory"])
async def block(pid: str, body: dict = Body(default={}), actor: Actor = Depends(current_actor),
                db: Session = Depends(get_db)):
    directory.block_account(db, actor, pid, body.get("reason", ""))
    db.commit()
    return {"ok": True}


@router.get("/classes", tags=["directory"])
async def classes(actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    return ser(db.scalars(select(ClassGroup).order_by(ClassGroup.grade, ClassGroup.code)).all())


# ------------------------------- Импорт -------------------------------
def _batch_out(b: ImportBatch):
    return {"id": str(b.id), "profile": b.profile, "status": b.status, "summary": b.summary, "errors": b.errors,
            "rejectReason": b.reject_reason, "previewHash": b.preview_hash,
            "changes": (b.preview or {}).get("changes", []), "mapping": b.mapping, "sha256": b.sha256,
            "headers": (b.preview or {}).get("headers")}


@router.post("/imports/preview", tags=["imports"])
async def import_preview(profile: str = Form(...), file: UploadFile = File(...), delimiter: str | None = Form(None),
                         encoding: str | None = Form(None), sheet: str | None = Form(None),
                         headerRow: int = Form(1), mapping: str | None = Form(None), meta: str | None = Form(None),
                         actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    content = await file.read()
    b = importer.upload(db, actor, profile, file.filename, content, delimiter=delimiter, encoding=encoding,
                        sheet=sheet, header_row=headerRow, mapping=json.loads(mapping) if mapping else None,
                        meta=json.loads(meta) if meta else None)
    db.commit()
    return _batch_out(b)


@router.post("/imports/{bid}/resolve", tags=["imports"])
async def import_resolve(bid: str, body: dict = Body(...), actor: Actor = Depends(current_actor),
                         db: Session = Depends(get_db)):
    b = importer.resolve(db, actor, bid, body.get("resolutions", {}))
    db.commit()
    return _batch_out(b)


@router.post("/imports/{bid}/commit", tags=["imports"])
async def import_commit(bid: str, request: Request, body: dict = Body(...), actor: Actor = Depends(current_actor),
                        db: Session = Depends(get_db)):
    return command(db, akey(actor), request, body,
                   lambda: _batch_out(importer.commit(db, actor, bid, body.get("previewHash", ""))))


@router.post("/imports/{bid}/rollback", tags=["imports"])
async def import_rollback(bid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    b = importer.rollback(db, actor, bid)
    db.commit()
    return _batch_out(b)


@router.get("/imports/{bid}", tags=["imports"])
async def import_get(bid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    if not actor.any("admin", "deputy", "coordinator"):
        raise forbidden()
    b = db.get(ImportBatch, bid)
    if not b:
        raise not_found()
    return _batch_out(b)


# ------------------------------- Уведомления -------------------------------
@router.get("/notifications", tags=["notifications"])
async def notifications(actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    return ser(db.scalars(select(Notification).where(Notification.person_id == actor.id)
                          .order_by(Notification.created_at.desc()).limit(100)).all())


@router.post("/notifications/{nid}/read", tags=["notifications"])
async def read_notification(nid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    n = db.get(Notification, nid)
    if not n or n.person_id != actor.id:
        raise not_found()
    n.read_at = clock.now()
    db.commit()
    return {"ok": True}


# ------------------------------- Тестовый режим -------------------------------
def _test_only():
    if not get_settings().is_test_mode:
        raise not_found()


@router.post("/test/clock", tags=["test-mode"])
def set_clock(body: dict = Body(...)):
    _test_only()
    clock.set_now(parse_dt(body.get("now")) if body.get("now") else None)
    return {"now": clock.now()}


@router.post("/test/worker/run", tags=["test-mode"])
def run_worker():
    _test_only()
    from ..worker import run_once
    return jsonable(run_once())


def jsonable(x):
    from fastapi.encoders import jsonable_encoder
    return jsonable_encoder(x)


@router.get("/test/users", tags=["test-mode"])
def test_users(db: Session = Depends(get_db)):
    _test_only()
    from ..security import active_roles, guardian_children
    out = []
    for p in db.scalars(select(Person).where(Person.status == "active").order_by(Person.kind, Person.last_name)):
        roles = sorted({r.role for r in active_roles(db, p.id)})
        if p.kind == "guardian" and guardian_children(db, p.id):
            roles = ["guardian"]
        if p.kind == "student":
            roles = ["student"]
        if roles:
            out.append({"id": str(p.id), "name": p.full_name, "roles": roles})
    return out
