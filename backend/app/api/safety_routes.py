"""API: разрешения, пост охраны, СКУД, HR, инциденты, выезды, медкарточки, павильон, присутствие."""
from datetime import datetime

from fastapi import APIRouter, Depends, Request, Body, Header, UploadFile, File, Form
from pydantic import BaseModel, Field
from sqlalchemy import select, or_
from sqlalchemy.orm import Session

from .. import clock
from ..config import get_settings
from ..db import get_db, get_care_db
from ..errors import not_found, forbidden, unauthorized, invalid
from ..models import (Permit, PermitVersion, PermitApproval, GateDevice, Checkpoint, RevocationTask, RevocationItem,
                      Person, ClassGroup, Trip, TripVersion, Booking, Visit, Venue, Incident)
from ..security import Actor, current_actor, require, class_of
from ..services import (permits, gate, hr, incidents, trips, care, visits, presence)
from ..services.common import parse_dt
from .util import ser, command, akey

router = APIRouter(prefix="/api/v1")


# ------------------------------- PASS -------------------------------
class PermitIn(BaseModel):
    studentId: str
    type: str = Field(description="temporary_exit | leave_for_day | late_entry")
    from_: str = Field(alias="from")
    until: str
    reason: str
    pickupMode: str = "self"
    pickupName: str | None = None
    pickupContact: str | None = None
    submit: bool = True


class DecisionIn(BaseModel):
    version: int
    stage: str = Field(description="homeroom | deputy")
    decision: str = Field(description="approve | return | reject")
    comment: str | None = None


def permit_out(db, actor, p: Permit, full=True):
    v = permits.current(db, p)
    out = {**ser(p), "typeTitle": permits.TYPES[v.type], "statusTitle": permits.STATUS[p.status],
           "current": ser(v, exclude=() if full else ("reason",))}
    out["approvals"] = ser(db.scalars(select(PermitApproval).where(PermitApproval.permit_id == p.id)
                                      .order_by(PermitApproval.at)).all())
    out["student"] = db.get(Person, p.student_id).full_name
    return out


@router.post("/permits/preview", tags=["permits"])
async def permit_preview(body: dict = Body(...), actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    from uuid import UUID
    sid = UUID(str(body.get("studentId")))
    if sid not in actor.child_ids:
        raise not_found()
    return permits.preview(db, sid, body)


@router.post("/permits", tags=["permits"], status_code=201)
async def create_permit(request: Request, body: PermitIn, actor: Actor = Depends(current_actor),
                        db: Session = Depends(get_db)):
    data = body.model_dump(by_alias=True)
    return command(db, akey(actor), request, data,
                   lambda: permit_out(db, actor, permits.create(db, actor, data)), 201)


@router.get("/permits", tags=["permits"])
async def list_permits(actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    return [permit_out(db, actor, p) for p in permits.list_for_actor(db, actor)]


@router.get("/permits/{pid}", tags=["permits"])
async def get_permit(pid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    return permit_out(db, actor, permits.get_visible(db, actor, pid))


@router.post("/permits/{pid}/versions", tags=["permits"])
async def permit_version(pid: str, request: Request, body: dict = Body(...), actor: Actor = Depends(current_actor),
                         db: Session = Depends(get_db)):
    return command(db, akey(actor), request, body, lambda: permit_out(
        db, actor, permits.modify(db, actor, pid, body.get("rowVersion"), body)))


@router.post("/permits/{pid}/submit", tags=["permits"])
async def permit_submit(pid: str, request: Request, body: dict = Body(default={}),
                        actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    return command(db, akey(actor), request, body, lambda: permit_out(
        db, actor, permits.submit(db, actor, pid, body.get("rowVersion"))))


@router.post("/permits/{pid}/cancel", tags=["permits"])
async def permit_cancel(pid: str, request: Request, body: dict = Body(default={}),
                        actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    return command(db, akey(actor), request, body, lambda: permit_out(
        db, actor, permits.cancel(db, actor, pid, body.get("rowVersion"))))


@router.post("/permits/{pid}/decisions", tags=["permits"])
async def permit_decision(pid: str, request: Request, body: DecisionIn, actor: Actor = Depends(current_actor),
                          db: Session = Depends(get_db)):
    data = body.model_dump()
    return command(db, akey(actor), request, data, lambda: permit_out(db, actor, permits.decide(
        db, actor, pid, body.version, body.stage, body.decision, body.comment)))


@router.post("/permits/{pid}/extend", tags=["permits"])
async def permit_extend(pid: str, request: Request, body: dict = Body(...), actor: Actor = Depends(current_actor),
                        db: Session = Depends(get_db)):
    return command(db, akey(actor), request, body, lambda: permit_out(db, actor, permits.extend(
        db, actor, pid, body.get("rowVersion"), body.get("until"), body.get("reason", ""))))


# ------------------------------- Пост охраны -------------------------------
@router.get("/post/board", tags=["post"])
async def post_board(actor: Actor = Depends(require("guard", "duty", "guard_head")), db: Session = Depends(get_db)):
    cps = db.scalars(select(Checkpoint)).all()
    return {"permits": permits.post_board(db),
            "checkpoints": [{"id": str(c.id), "name": c.name, "lastSync": c.last_sync_at,
                             "offlineSince": c.offline_since, "perimeter": c.is_perimeter} for c in cps],
            "trips": post_trips(db), "now": clock.now()}


def post_trips(db):
    """Для охраны — только список допущенных к выезду и окно; без сцен, сценария и диагнозов (TRIP-05)."""
    out = []
    for t in db.scalars(select(Trip).where(Trip.status.in_(["approved", "departed"]))):
        v = trips.current(db, t)
        el = trips.eligible(db, t)
        out.append({"id": str(t.id), "topic": v.topic, "departAt": v.depart_at, "returnAt": v.return_at,
                    "escort": db.get(Person, v.escort_id).full_name if v.escort_id else None,
                    "students": [db.get(Person, p.student_id).full_name for p in el], "count": len(el)})
    return out


@router.get("/post/students", tags=["post"])
async def post_search(q: str, actor: Actor = Depends(require("guard", "duty", "guard_head")),
                      db: Session = Depends(get_db)):
    like = f"%{q}%"
    rows = db.scalars(select(Person).where(Person.kind == "student", or_(Person.last_name.ilike(like),
                                                                         Person.first_name.ilike(like))).limit(20))
    out = []
    for p in rows:
        cid = class_of(db, p.id)
        cls = db.get(ClassGroup, cid) if cid else None
        out.append({"id": str(p.id), "name": p.full_name, "class": cls.code if cls else "", "status": p.status})
    return out


@router.post("/post/passages", tags=["post"])
async def post_passage(request: Request, body: dict = Body(...), actor: Actor = Depends(current_actor),
                       db: Session = Depends(get_db)):
    """Ручное подтверждение прохода постом (GATE-03). source=paper — запись из резервного журнала."""
    return command(db, akey(actor), request, body, lambda: gate.record_manual(
        db, actor, body.get("checkpointId"), body.get("personId"), body.get("direction"),
        source=body.get("source", "manual"), occurred_at=body.get("occurredAt"), note=body.get("note"),
        client_event_id=body.get("clientEventId")))


# ------------------------------- GATE -------------------------------
class GateEventIn(BaseModel):
    eventId: str
    deviceId: str
    subjectRef: str | None = None
    direction: str
    eventType: str = "passed"
    occurredAt: str
    method: str = "face"


def gateway_device(db: Session, device_code: str | None, key: str | None) -> GateDevice:
    dev = gate.device_by_key(db, device_code or "", key or "")
    if not dev:
        raise unauthorized()
    return dev


@router.post("/gate/events", tags=["gate"])
def gate_event(body: GateEventIn, x_gateway_key: str | None = Header(None), db: Session = Depends(get_db)):
    """Удостоверенный шлюз. Повтор возвращает прежний результат (§16)."""
    dev = gateway_device(db, body.deviceId, x_gateway_key)
    res = gate.ingest(db, dev, body.model_dump())
    db.commit()
    return res


@router.post("/gate/heartbeat", tags=["gate"])
def gate_heartbeat(body: dict = Body(...), x_gateway_key: str | None = Header(None), db: Session = Depends(get_db)):
    dev = gateway_device(db, body.get("deviceId"), x_gateway_key)
    gate.heartbeat(db, dev)
    db.commit()
    return {"ok": True, "serverTime": clock.now()}


@router.post("/gate/revocations/{tid}/confirm", tags=["gate"])
def gate_revocation_confirm(tid: str, body: dict = Body(...), x_gateway_key: str | None = Header(None),
                            db: Session = Depends(get_db)):
    dev = gateway_device(db, body.get("deviceId"), x_gateway_key)
    hr.confirm_item(db, tid, dev.id, method="device")
    db.commit()
    return {"ok": True}


@router.post("/test/gate/event", tags=["test-mode"])
def test_gate_event(body: dict = Body(...), db: Session = Depends(get_db)):
    """ТЕСТОВЫЙ РЕЖИМ: имитатор терминала СКУД — событие с текущим временем стенда."""
    if not get_settings().is_test_mode:
        raise not_found()
    import uuid as _uuid
    dev = db.scalar(select(GateDevice).where(GateDevice.code == body.get("deviceId")))
    if not dev:
        raise not_found()
    gate.heartbeat(db, dev)
    res = gate.ingest(db, dev, {"eventId": f"sim-{_uuid.uuid4().hex[:12]}", "subjectRef": body.get("subjectRef"),
                                "direction": body.get("direction"), "eventType": body.get("eventType", "passed"),
                                "occurredAt": clock.now().isoformat()})
    db.commit()
    return res


@router.post("/test/gate/devices/{code}/online", tags=["test-mode"])
def test_device_online(code: str, body: dict = Body(...), db: Session = Depends(get_db)):
    if not get_settings().is_test_mode:
        raise not_found()
    dev = db.scalar(select(GateDevice).where(GateDevice.code == code))
    if not dev:
        raise not_found()
    gate.set_device_online(db, dev, bool(body.get("online")))
    db.commit()
    return {"ok": True}


# ------------------------------- HR -------------------------------
class EmploymentEventIn(BaseModel):
    externalEventId: str
    employmentId: str
    effectiveAt: str
    status: str = "terminated"


@router.post("/hr/employment-events", tags=["hr"])
async def hr_event(request: Request, body: EmploymentEventIn, actor: Actor = Depends(require("hr")),
                   db: Session = Depends(get_db)):
    ev, created = hr.record_event(db, actor.id, body.model_dump())
    db.commit()
    task = db.scalar(select(RevocationTask).where(RevocationTask.employment_event_id == ev.id))
    return {"eventId": str(ev.id), "duplicate": not created, "revocationTaskId": str(task.id) if task else None,
            "effectiveAt": ev.effective_at}


def revocation_out(db, t: RevocationTask):
    items = db.scalars(select(RevocationItem).where(RevocationItem.task_id == t.id)).all()
    return {**ser(t), "person": db.get(Person, t.person_id).full_name,
            "items": [{**ser(i), "device": db.get(GateDevice, i.device_id).code} for i in items]}


@router.get("/hr/revocations", tags=["hr"])
async def revocations(actor: Actor = Depends(require("hr", "guard", "guard_head", "duty", "it")),
                      db: Session = Depends(get_db)):
    return [revocation_out(db, t) for t in db.scalars(select(RevocationTask).order_by(RevocationTask.created_at.desc()))]


@router.post("/hr/revocations/{tid}/items/{device_id}/confirm", tags=["hr"])
async def revocation_operator_confirm(tid: str, device_id: str, body: dict = Body(...),
                                      actor: Actor = Depends(require("guard", "guard_head")),
                                      db: Session = Depends(get_db)):
    hr.confirm_item(db, tid, device_id, by=body.get("executorId") or actor.id, method="operator",
                    at=body.get("at"))
    db.commit()
    return revocation_out(db, db.get(RevocationTask, tid))


@router.post("/hr/revocations/{tid}/template-removed", tags=["hr"])
async def template_removed(tid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    t = hr.confirm_template_removed(db, actor, tid)
    db.commit()
    return revocation_out(db, t)


@router.get("/hr/reconciliation", tags=["hr"])
async def hr_reconciliation(actor: Actor = Depends(require("hr", "guard_head")), db: Session = Depends(get_db)):
    return hr.daily_reconciliation(db)


# ------------------------------- Инциденты -------------------------------
def incident_out(db, i: Incident):
    return {**ser(i), "kindTitle": incidents.KINDS.get(i.kind, i.kind),
            "actions": ser(incidents.actions(db, i.id))}


@router.get("/incidents", tags=["incidents"])
async def list_incidents(all: bool = False, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    return [incident_out(db, i) for i in incidents.list_open(db, actor, all)]


@router.get("/incidents/{iid}", tags=["incidents"])
async def get_incident(iid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    return incident_out(db, incidents.get(db, actor, iid))


@router.post("/incidents/{iid}/ack", tags=["incidents"])
async def ack_incident(iid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    i = incidents.acknowledge(db, actor, iid)
    db.commit()
    return incident_out(db, i)


@router.post("/incidents/{iid}/actions", tags=["incidents"])
async def incident_action(iid: str, body: dict = Body(...), actor: Actor = Depends(current_actor),
                          db: Session = Depends(get_db)):
    i = incidents.add_action(db, actor, iid, body.get("action", "note"), body.get("note", ""))
    db.commit()
    return incident_out(db, i)


@router.post("/incidents/{iid}/close", tags=["incidents"])
async def close_incident(iid: str, body: dict = Body(...), actor: Actor = Depends(current_actor),
                         db: Session = Depends(get_db)):
    i = incidents.close(db, actor, iid, body.get("basis", ""))
    db.commit()
    return incident_out(db, i)


# ------------------------------- TRIP -------------------------------
def trip_out(db, actor, t: Trip):
    v = trips.current(db, t)
    out = {**ser(t), "current": ser(v), "roster": trips.roster(db, t)}
    if actor.person.kind == "guardian" or actor.child_ids and not actor.is_staff:
        mine = [r for r in out["roster"]["rows"] if r["studentId"] in {str(c) for c in actor.child_ids}]
        out["roster"] = {"rows": mine, "counts": None}
    return out


class ConsentIn(BaseModel):
    participantId: str
    tripVersion: int
    decision: str = Field(description="granted | declined | revoked")
    purpose: str = Field("participation", description="participation | image")


@router.post("/trips", tags=["trips"], status_code=201)
async def create_trip(request: Request, body: dict = Body(...), actor: Actor = Depends(current_actor),
                      db: Session = Depends(get_db)):
    return command(db, akey(actor), request, body, lambda: trip_out(db, actor, trips.create(db, actor, body)), 201)


@router.get("/trips", tags=["trips"])
async def list_trips(actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    return [trip_out(db, actor, t) for t in trips.list_for(db, actor)]


@router.get("/trips/{tid}", tags=["trips"])
async def get_trip(tid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    return trip_out(db, actor, trips.get(db, actor, tid))


@router.post("/trips/{tid}/submit", tags=["trips"])
async def submit_trip(tid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    t = trips.submit(db, actor, tid)
    db.commit()
    return trip_out(db, actor, t)


@router.post("/trips/{tid}/versions", tags=["trips"])
async def trip_version(tid: str, request: Request, body: dict = Body(...), actor: Actor = Depends(current_actor),
                       db: Session = Depends(get_db)):
    return command(db, akey(actor), request, body, lambda: trip_out(
        db, actor, trips.new_version(db, actor, tid, body.get("rowVersion"), body)))


@router.post("/trips/{tid}/review", tags=["trips"])
async def trip_review(tid: str, request: Request, body: dict = Body(...), actor: Actor = Depends(current_actor),
                      db: Session = Depends(get_db)):
    return command(db, akey(actor), request, body, lambda: trip_out(db, actor, trips.review(
        db, actor, tid, body.get("version"), body.get("step"), body.get("ok", True), body.get("note"))))


@router.post("/trips/{tid}/participants/{part_id}/nurse-ready", tags=["trips"])
async def trip_nurse_ready(tid: str, part_id: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    trips.set_participant_ready(db, actor, part_id)
    db.commit()
    return {"ok": True}


@router.post("/trips/{tid}/consents", tags=["trips"])
async def trip_consent(tid: str, request: Request, body: ConsentIn, actor: Actor = Depends(current_actor),
                       db: Session = Depends(get_db)):
    data = body.model_dump()
    return command(db, akey(actor), request, data, lambda: ser(trips.consent(db, actor, tid, data)))


@router.post("/trips/{tid}/depart", tags=["trips"])
async def trip_depart(tid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    t = trips.depart(db, actor, tid)
    db.commit()
    return trip_out(db, actor, t)


@router.post("/trips/{tid}/checks", tags=["trips"])
async def trip_check(tid: str, body: dict = Body(...), actor: Actor = Depends(current_actor),
                     db: Session = Depends(get_db)):
    trips.check(db, actor, tid, body.get("participantId"), body.get("stage"), body.get("note"))
    db.commit()
    return trip_out(db, actor, db.get(Trip, tid))


@router.post("/trips/{tid}/close", tags=["trips"])
async def trip_close(tid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    t = trips.close(db, actor, tid)
    db.commit()
    return trip_out(db, actor, t)


# ------------------------------- CARE -------------------------------
@router.get("/lessons/{lid}/roster", tags=["lessons"])
async def lesson_roster(lid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db),
                        cdb: Session = Depends(get_care_db)):
    """Учителю — список своего урока и признак наличия плана (§16)."""
    from ..services import schedule
    from ..models import Attendance
    lesson = schedule.get_lesson_for_teacher(db, actor, lid)
    studs = schedule.lesson_students(db, lesson)
    with_plan = care.students_with_plan(cdb, [s.id for s in studs])
    marks = {a.student_id: a for a in db.scalars(select(Attendance).where(Attendance.lesson_id == lesson.id))}
    exc = schedule.excused_students(db, lesson)
    mism = schedule.gate_mismatch(db, lesson, studs, marks)
    return {"lesson": ser(lesson), "label": schedule.lesson_label(db, lesson),
            "students": [{"id": str(s.id), "name": s.full_name, "hasPlan": s.id in with_plan,
                          "attendance": marks[s.id].status if s.id in marks else None,
                          "attendanceVersion": marks[s.id].row_version if s.id in marks else None,
                          "excused": s.id in exc, "mismatch": mism.get(s.id)} for s in studs]}


@router.get("/care/briefs/{student_id}", tags=["care"])
async def care_brief(student_id: str, context: str | None = None, actor: Actor = Depends(current_actor),
                     db: Session = Depends(get_db), cdb: Session = Depends(get_care_db)):
    from uuid import UUID
    return care.read_brief(db, cdb, actor, UUID(student_id), context)


@router.post("/care/briefs/{student_id}/ack", tags=["care"])
async def care_ack(student_id: str, body: dict = Body(...), actor: Actor = Depends(current_actor),
                   db: Session = Depends(get_db), cdb: Session = Depends(get_care_db)):
    from uuid import UUID
    care.acknowledge(db, cdb, actor, UUID(student_id), body.get("context"), bool(body.get("read")),
                     body.get("supplies"))
    db.commit()
    return {"ok": True}


@router.get("/care/overview", tags=["care"])
async def care_overview(actor: Actor = Depends(require("nurse")), db: Session = Depends(get_db),
                        cdb: Session = Depends(get_care_db)):
    """Медсестре: планы, версии на проверке, открытые задачи и сроки пересмотра (CARE-01, CARE-04)."""
    rows = care.nurse_overview(db, cdb)
    return [{"studentId": str(r["student"].id), "student": r["student"].full_name, "expired": r["expired"],
             "published": r["published"].version if r["published"] else None,
             "reviewDue": r["published"].review_due if r["published"] else None,
             "versions": [{"id": str(v.id), "version": v.version, "status": v.status, "source": v.source,
                           "author": v.author} for v in r["versions"]],
             "tasks": [{"id": str(t.id), "kind": t.kind, "createdAt": t.created_at} for t in r["tasks"]]} for r in rows]


@router.post("/care/plans/{student_id}/versions", tags=["care"])
async def care_version(student_id: str, request: Request, actor: Actor = Depends(current_actor),
                       db: Session = Depends(get_db), cdb: Session = Depends(get_care_db)):
    ctype = request.headers.get("content-type", "")
    file = None
    if "multipart" in ctype:
        form = await request.form()
        data = {k: v for k, v in form.items() if k != "file" and k != "csrf"}
        if "diagnosisReaderIds" in data:
            data["diagnosisReaderIds"] = [x for x in str(data["diagnosisReaderIds"]).split(",") if x]
        f = form.get("file")
        if f is not None and getattr(f, "filename", None):
            file = (f.filename, f.content_type or "application/octet-stream", await f.read())
    else:
        data = await request.json()
    from uuid import UUID
    v = care.create_version(db, cdb, actor, UUID(student_id), data, file)
    cdb.commit()
    db.commit()
    return {"id": str(v.id), "version": v.version, "status": v.status}


@router.post("/care/versions/{vid}/publish", tags=["care"])
async def care_publish(vid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db),
                       cdb: Session = Depends(get_care_db)):
    v = care.publish(db, cdb, actor, vid)
    cdb.commit()
    from ..services.common import notify
    from ..models import Lesson
    db.commit()
    return {"id": str(v.id), "version": v.version, "status": v.status}


@router.post("/care/plans/{student_id}/invites", tags=["care"])
async def care_invite(student_id: str, body: dict = Body(...), actor: Actor = Depends(current_actor),
                      db: Session = Depends(get_db), cdb: Session = Depends(get_care_db)):
    from uuid import UUID
    inv, token, code = care.create_invite(db, cdb, actor, UUID(student_id), body.get("doctorName", ""),
                                          body.get("doctorLicense", ""))
    cdb.commit()
    out = {"inviteId": str(inv.id), "link": f"{get_settings().base_url}/doctor/{token}"}
    if get_settings().is_test_mode:
        out["testCheckCode"] = code
    return out


# ------------------------------- Павильон и гости -------------------------------
def booking_out(db, b: Booking):
    lst = visits.current_list(db, b.id)
    from ..models import GuestEntry
    return {**ser(b), "statusTitle": visits.BOOKING_STATUS[b.status],
            "guestList": {**ser(lst), "entries": ser(db.scalars(select(GuestEntry).where(
                GuestEntry.list_version_id == lst.id)).all())} if lst else None}


@router.get("/venues", tags=["pavilion"])
async def list_venues(actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    from ..models import Venue
    return ser(db.scalars(select(Venue).order_by(Venue.name)).all())


@router.post("/bookings", tags=["pavilion"], status_code=201)
async def create_booking(request: Request, body: dict = Body(...), actor: Actor = Depends(current_actor),
                         db: Session = Depends(get_db)):
    return command(db, akey(actor), request, body, lambda: booking_out(db, visits.create_booking(db, actor, body)), 201)


@router.get("/bookings", tags=["pavilion"])
async def list_bookings(actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    rows = db.scalars(select(Booking).order_by(Booking.setup_from.desc()).limit(200)).all()
    return [booking_out(db, b) for b in rows if actor.any("pavilion", "admin", "deputy", "guard", "duty")
            or actor.id in (b.organizer_id, b.host_staff_id)]


@router.get("/bookings/{bid}", tags=["pavilion"])
async def get_booking(bid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    return booking_out(db, visits._get(db, actor, bid))


@router.post("/bookings/{bid}/submit", tags=["pavilion"])
async def submit_booking(bid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    b = visits.submit(db, actor, bid)
    db.commit()
    return booking_out(db, b)


@router.post("/bookings/{bid}/approve", tags=["pavilion"])
async def approve_booking(bid: str, request: Request, body: dict = Body(default={}),
                          actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    return command(db, akey(actor), request, body, lambda: booking_out(db, visits.approve(
        db, actor, bid, body.get("rowVersion"))))


@router.patch("/bookings/{bid}", tags=["pavilion"])
async def patch_booking(bid: str, body: dict = Body(...), actor: Actor = Depends(current_actor),
                        db: Session = Depends(get_db)):
    b = visits._get(db, actor, bid)
    for k, attr in (("escortArranged", "escort_arranged"), ("route", "route"), ("hostStaffId", "host_staff_id")):
        if k in body:
            setattr(b, attr, body[k])
    db.commit()
    return booking_out(db, b)


@router.post("/bookings/{bid}/cancel", tags=["pavilion"])
async def cancel_booking(bid: str, body: dict = Body(default={}), actor: Actor = Depends(current_actor),
                         db: Session = Depends(get_db)):
    if not actor.any("pavilion", "admin", "deputy"):
        raise forbidden()
    b = visits.cancel(db, actor, bid, body.get("reason", ""))
    db.commit()
    return booking_out(db, b)


@router.post("/bookings/{bid}/guest-lists", tags=["pavilion"], status_code=201)
async def guest_list(bid: str, request: Request, body: dict = Body(...), actor: Actor = Depends(current_actor),
                     db: Session = Depends(get_db)):
    return command(db, akey(actor), request, body, lambda: ser(visits.submit_guest_list(
        db, actor, bid, body.get("guests", []), body.get("ready", True))), 201)


@router.post("/guest-lists/{lid}/approve", tags=["pavilion"])
async def approve_guest_list(lid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    v = visits.approve_list(db, actor, lid)
    db.commit()
    return ser(v)


@router.post("/guest-entries/{eid}/approve", tags=["pavilion"])
async def approve_guest(eid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    e = visits.approve_entry(db, actor, eid)
    db.commit()
    return ser(e)


@router.get("/post/day-plan", tags=["post"])
async def day_plan(actor: Actor = Depends(require("guard", "duty", "guard_head", "pavilion")),
                   db: Session = Depends(get_db)):
    out = []
    for item in visits.day_plan(db):
        b = item["booking"]
        out.append({"booking": {"id": str(b.id), "title": b.neutral_title, "status": b.status,
                                "from": b.setup_from, "to": b.teardown_to, "entrance": b.entrance, "route": b.route},
                    "venue": item["venue"].name, "listVersion": item["list"].version if item["list"] else None,
                    "guests": [{"id": str(e.id), "name": e.full_name, "approved": e.approved,
                                "from": e.window_from, "to": e.window_to} for e in item["entries"]],
                    "visits": [{"id": str(v.id), "name": v.full_name, "status": v.status} for v in item["visits"]]})
    return out


@router.post("/visits/check-in", tags=["pavilion"])
async def visit_checkin(request: Request, body: dict = Body(...), actor: Actor = Depends(current_actor),
                        db: Session = Depends(get_db)):
    return command(db, akey(actor), request, body, lambda: ser(visits.check_in(
        db, actor, body.get("bookingId"), entry_id=body.get("guestEntryId"), full_name=body.get("fullName"),
        checkpoint_id=body.get("checkpointId"), pass_number=body.get("passNumber"),
        list_version=body.get("listVersion"))))


@router.post("/visits/check-out", tags=["pavilion"])
async def visit_checkout(request: Request, body: dict = Body(...), actor: Actor = Depends(current_actor),
                         db: Session = Depends(get_db)):
    return command(db, akey(actor), request, body, lambda: ser(visits.check_out(
        db, actor, body.get("visitId"), bool(body.get("passReturned", True)))))


@router.post("/visits/{vid}/decision", tags=["pavilion"])
async def visit_decision(vid: str, body: dict = Body(...), actor: Actor = Depends(current_actor),
                         db: Session = Depends(get_db)):
    v = visits.decide_waiting(db, actor, vid, bool(body.get("approve")))
    db.commit()
    return ser(v)


# ------------------------------- Присутствие -------------------------------
def _snap_out(snap):
    return {k: v for k, v in snap.items() if k != "rows"}


@router.get("/presence/summary", tags=["presence"])
async def presence_summary(at: str | None = None, classId: str | None = None, shift: int | None = None,
                           actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    snap, _ = presence.students(db, actor, parse_dt(at), None, classId, shift)
    return _snap_out(snap)


@router.get("/presence/students", tags=["presence"])
async def presence_students(at: str | None = None, group: str | None = None, classId: str | None = None,
                            shift: int | None = None, actor: Actor = Depends(current_actor),
                            db: Session = Depends(get_db)):
    snap, rows = presence.students(db, actor, parse_dt(at), group, classId, shift)
    return {"snapshotId": snap["snapshotId"], "count": len(rows), "rows": rows}


@router.post("/presence/checks", tags=["presence"])
async def presence_check(body: dict = Body(...), actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    c = presence.record_check(db, actor, body.get("studentId"), body.get("state"), body.get("basis"),
                              parse_dt(body.get("at")))
    db.commit()
    return ser(c)
