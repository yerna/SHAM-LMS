"""API: уроки и посещаемость, проекты, портфолио, возможности, мероприятия, календарь, задачи, Telegram."""
from datetime import date

from fastapi import APIRouter, Depends, Request, Body, Header, UploadFile, File, Form
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import clock
from ..config import get_settings
from ..db import get_db
from ..errors import not_found, forbidden, unauthorized, invalid
from ..models import (Lesson, LessonTask, Project, Submission, SubmissionVersion, FileAsset, Opportunity, Application,
                      MentorEvent, CalendarSource, CalendarLink, AdminTask, AdminTaskHistory, InboxItem, TelegramChat,
                      Person, PortfolioEntry, Criterion, Rubric)
from ..security import Actor, current_actor, require
from ..services import schedule, learning, opportunities as opp, calendar as cal, tasks as tasks_svc, telegram as tg
from ..services.common import parse_dt
from .util import ser, command, akey

router = APIRouter(prefix="/api/v1")


# ------------------------------- Уроки -------------------------------
@router.get("/lessons", tags=["lessons"])
async def my_lessons(day: str | None = None, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    d = date.fromisoformat(day) if day else clock.today_local()
    return [{**ser(l), "label": schedule.lesson_label(db, l)} for l in schedule.teacher_lessons(db, actor.id, d)
            if schedule.teacher_can_access_lesson(actor, l)]


@router.post("/lessons/{lid}/attendance", tags=["lessons"])
async def mark(lid: str, request: Request, body: dict = Body(...), actor: Actor = Depends(current_actor),
               db: Session = Depends(get_db)):
    from uuid import UUID
    return command(db, akey(actor), request, body, lambda: ser(schedule.mark_attendance(
        db, actor, lid, UUID(str(body.get("studentId"))), body.get("status"), body.get("version"), body.get("reason"))))


@router.post("/lessons/{lid}/close", tags=["lessons"])
async def close_lesson(lid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    l = schedule.close_lesson(db, actor, lid)
    db.commit()
    return ser(l)


@router.post("/lessons/{lid}/tasks", tags=["lessons"])
async def lesson_task(lid: str, body: dict = Body(...), actor: Actor = Depends(current_actor),
                      db: Session = Depends(get_db)):
    lesson = schedule.get_lesson_for_teacher(db, actor, lid)
    t = LessonTask(lesson_id=lesson.id, teacher_id=actor.id, title=body.get("title", ""),
                   due_at=parse_dt(body.get("dueAt")), created_at=clock.now())
    db.add(t)
    db.commit()
    return ser(t)


@router.get("/students/{sid}/missed-tasks", tags=["lessons"])
async def missed(sid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    from uuid import UUID
    sid = UUID(sid)
    if sid != actor.id and sid not in actor.child_ids:
        raise not_found()
    return [{"task": ser(t), "lesson": schedule.lesson_label(db, l)} for t, l in schedule.missed_tasks_for_student(db, sid)]


# ------------------------------- Проекты -------------------------------
def project_out(db, actor, p: Project):
    pr = learning.progress(db, p)
    subs = db.scalars(select(Submission).where(Submission.project_id == p.id)).all()
    from ..models import Person
    return {**ser(p), "teachers": [{**ser(t), "name": db.get(Person, t.teacher_id).full_name}
                                   for t in learning.teachers(db, p.id)],
            "members": [{**ser(m), "name": db.get(Person, m.student_id).full_name} for m in learning.members(db, p.id)],
            "progress": {"percent": pr["percent"], "overdue": len(pr["overdue"]),
                         "next": ser(pr["next"]), "lastStudentAction": pr["lastStudentAction"]},
            "milestones": ser(pr["milestones"]),
            "submissions": [{**ser(s), "versions": ser(db.scalars(select(SubmissionVersion).where(
                SubmissionVersion.submission_id == s.id).order_by(SubmissionVersion.version)).all())} for s in subs]}


@router.post("/projects", tags=["projects"], status_code=201)
async def create_project(request: Request, body: dict = Body(...), actor: Actor = Depends(current_actor),
                         db: Session = Depends(get_db)):
    return command(db, akey(actor), request, body, lambda: project_out(db, actor, learning.create(db, actor, body)), 201)


@router.get("/projects", tags=["projects"])
async def list_projects(actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    """Проекты, где пользователь — учитель или участник; ребёнок представителя; все — для завуча и администратора."""
    from ..models import ProjectTeacher, ProjectMember
    q = select(Project).order_by(Project.title)
    if not actor.any("deputy", "admin", "coordinator"):
        ids = set(db.scalars(select(ProjectTeacher.project_id).where(ProjectTeacher.teacher_id == actor.id)))
        ids |= set(db.scalars(select(ProjectMember.project_id).where(ProjectMember.student_id.in_(
            [actor.id, *actor.child_ids]))))
        q = q.where(Project.id.in_(ids))
    return ser(db.scalars(q).all())


@router.get("/projects/{pid}", tags=["projects"])
async def get_project(pid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    p, _ = learning.get(db, actor, pid)
    return project_out(db, actor, p)


@router.post("/projects/{pid}/milestones", tags=["projects"])
async def add_milestone(pid: str, body: dict = Body(...), actor: Actor = Depends(current_actor),
                        db: Session = Depends(get_db)):
    m = learning.add_milestone(db, actor, pid, body)
    db.commit()
    return ser(m)


@router.post("/milestones/{mid}/due", tags=["projects"])
async def move_due(mid: str, body: dict = Body(...), actor: Actor = Depends(current_actor),
                   db: Session = Depends(get_db)):
    m = learning.move_due(db, actor, mid, body.get("dueOn"), body.get("reason", ""))
    db.commit()
    return ser(m)


@router.post("/milestones/{mid}/accept", tags=["projects"])
async def accept_milestone(mid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    m = learning.accept_milestone(db, actor, mid)
    db.commit()
    return ser(m)


@router.post("/projects/{pid}/submissions", tags=["projects"], status_code=201)
async def submit_work(pid: str, request: Request, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    file = None
    if "multipart" in request.headers.get("content-type", ""):
        form = await request.form()
        data = {k: v for k, v in form.items() if k not in ("file", "csrf")}
        f = form.get("file")
        if f is not None and getattr(f, "filename", None):
            file = (f.filename, f.content_type or "application/octet-stream", await f.read())
    else:
        data = await request.json()
    v = learning.submit(db, actor, pid, data, file)
    db.commit()
    return ser(v)


@router.post("/submission-versions/{vid}/feedback", tags=["projects"])
async def feedback(vid: str, body: dict = Body(...), actor: Actor = Depends(current_actor),
                   db: Session = Depends(get_db)):
    v = learning.feedback(db, actor, vid, body.get("text", ""), body.get("status"))
    db.commit()
    return ser(v)


class ScoreIn(BaseModel):
    studentId: str
    criterionId: str
    points: float
    comment: str | None = None
    isGroup: bool = False
    correctionReason: str | None = None


@router.post("/submissions/{vid}/scores", tags=["projects"], status_code=201)
async def score(vid: str, request: Request, body: ScoreIn, actor: Actor = Depends(current_actor),
                db: Session = Depends(get_db)):
    data = body.model_dump()
    return command(db, akey(actor), request, data, lambda: ser(learning.score(db, actor, vid, data)), 201)


@router.get("/submissions/{vid}/scores", tags=["projects"])
async def get_scores(vid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    v = db.get(SubmissionVersion, vid)
    if not v:
        raise not_found()
    sub = db.get(Submission, v.submission_id)
    p, role = learning.get(db, actor, sub.project_id)
    rows = learning.scores_for(db, v.id, actor.id if role == "member" else None, current_only=False)
    return ser(rows)


@router.post("/projects/{pid}/publish", tags=["projects"])
async def publish(pid: str, body: dict = Body(...), actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    p = learning.publish_result(db, actor, pid, body.get("summary", ""))
    db.commit()
    return ser(p)


@router.get("/rubrics", tags=["projects"])
async def rubrics(actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    return [{**ser(r), "criteria": ser(db.scalars(select(Criterion).where(Criterion.rubric_id == r.id)).all())}
            for r in db.scalars(select(Rubric))]


# ------------------------------- Портфолио и файлы -------------------------------
@router.get("/portfolio/{sid}", tags=["portfolio"])
async def portfolio(sid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    from uuid import UUID
    sid = UUID(sid)
    return {"entries": learning.portfolio(db, actor, sid), "progress": learning.progress_series(db, sid)
            if actor.id == sid or not (sid in actor.child_ids) else []}


@router.post("/portfolio", tags=["portfolio"])
async def portfolio_add(body: dict = Body(...), actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    e = learning.add_to_portfolio(db, actor, body.get("submissionId"), body.get("reflection"))
    db.commit()
    return ser(e)


@router.post("/portfolio/{eid}/approve", tags=["portfolio"])
async def portfolio_approve(eid: str, body: dict = Body(default={}), actor: Actor = Depends(current_actor),
                            db: Session = Depends(get_db)):
    e = learning.approve_for_family(db, actor, eid, body.get("versionId"))
    db.commit()
    return ser(e)


@router.post("/files/{fid}/archive", tags=["portfolio"])
async def archive(fid: str, body: dict = Body(default={}), actor: Actor = Depends(current_actor),
                  db: Session = Depends(get_db)):
    f = learning.archive_file(db, actor, fid, bool(body.get("allowCopy", True)))
    db.commit()
    return ser(f)


@router.get("/files/{fid}", tags=["portfolio"])
async def download(fid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    """Выдача файла с проверкой прав при каждой выдаче (INT-02)."""
    fa = db.get(FileAsset, fid)
    if not fa or not fa.storage_path:
        raise not_found()
    v = db.scalar(select(SubmissionVersion).where(SubmissionVersion.file_id == fa.id))
    allowed = False
    if v:
        sub = db.get(Submission, v.submission_id)
        p = db.get(Project, sub.project_id)
        if learning.role_in(db, actor, p):
            allowed = True
        else:
            entries = db.scalars(select(PortfolioEntry).where(PortfolioEntry.submission_id == sub.id,
                                                              PortfolioEntry.shown_version_id == v.id,
                                                              PortfolioEntry.family_approved_at.is_not(None))).all()
            allowed = any(e.student_id in actor.child_ids for e in entries)
    elif actor.any("deputy", "admin", "mentor", "coordinator"):
        allowed = True
    if not allowed:
        raise not_found()
    with open(fa.storage_path, "rb") as f:
        data = f.read()
    return Response(data, media_type=fa.content_type,
                    headers={"Content-Disposition": f'attachment; filename="file-{fa.id}"'})


# ------------------------------- Возможности -------------------------------
def opp_card(item):
    o, a = item["opp"], item["application"]
    return {**ser(o), "kindTitle": opp.KINDS[o.kind], "restriction": item["restriction"],
            "application": ser(a) if a else None, "responsible": item["responsible"]}


@router.get("/opportunities", tags=["opportunities"])
async def catalog(tab: str = "all", q: str | None = None, direction: str | None = None, grade: int | None = None,
                  deadlineBefore: str | None = None, actor: Actor = Depends(current_actor),
                  db: Session = Depends(get_db)):
    return [opp_card(i) for i in opp.catalog(db, actor, tab, q, direction, grade, deadlineBefore)]


@router.post("/opportunities", tags=["opportunities"], status_code=201)
async def create_opp(request: Request, body: dict = Body(...), actor: Actor = Depends(current_actor),
                     db: Session = Depends(get_db)):
    return command(db, akey(actor), request, body, lambda: ser(opp.create(db, actor, body)), 201)


@router.get("/opportunities/{oid}", tags=["opportunities"])
async def get_opp(oid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    o = db.get(Opportunity, oid)
    if not o or o.status == "draft" and not actor.is_staff:
        raise not_found()
    a = db.scalar(select(Application).where(Application.opportunity_id == o.id, Application.student_id == actor.id))
    out = {**ser(o), "kindTitle": opp.KINDS[o.kind],
           "restriction": opp.eligibility(o, actor.person) if actor.person.kind == "student" else None,
           "application": ser(a) if a else None}
    if a:
        out["history"] = [{"at": h.at, "stage": h.stage, "action": h.action, "nextAction": h.next_action,
                           "nextDue": h.next_due, "note": h.student_note} for h in opp.history(db, a.id, False)]
    if actor.any("coordinator", "deputy", "admin", "career", "mentor"):
        out["summary"] = opp.summary(db, o)
    return out


@router.post("/opportunities/{oid}/distribute", tags=["opportunities"])
async def distribute(oid: str, body: dict = Body(...), actor: Actor = Depends(current_actor),
                     db: Session = Depends(get_db)):
    d = opp.distribute(db, actor, oid, body.get("classIds", []))
    db.commit()
    return ser(d, exclude=("student_ids",))


@router.post("/opportunities/{oid}/respond", tags=["opportunities"])
async def respond(oid: str, request: Request, body: dict = Body(...), actor: Actor = Depends(current_actor),
                  db: Session = Depends(get_db)):
    return command(db, akey(actor), request, body, lambda: ser(opp.respond(db, actor, oid, body.get("action"))))


@router.post("/opportunities/{oid}/close", tags=["opportunities"])
async def close_opp(oid: str, body: dict = Body(default={}), actor: Actor = Depends(current_actor),
                    db: Session = Depends(get_db)):
    o = opp.close(db, actor, oid, body.get("note"))
    db.commit()
    return {**ser(o), "summary": opp.summary(db, o)}


@router.get("/opportunities/{oid}/summary", tags=["opportunities"])
async def opp_summary(oid: str, actor: Actor = Depends(require("coordinator", "deputy", "admin", "career", "mentor")),
                      db: Session = Depends(get_db)):
    o = db.get(Opportunity, oid)
    if not o:
        raise not_found()
    return opp.summary(db, o)


@router.get("/applications", tags=["opportunities"])
async def worklist(opportunityId: str | None = None, studentId: str | None = None,
                   actor: Actor = Depends(require("mentor", "career", "deputy", "admin", "coordinator")),
                   db: Session = Depends(get_db)):
    return [{**ser(r["app"]), "opportunity": r["opp"].title, "student": r["student"].full_name, "class": r["class"],
             "responsibleName": r["responsible"].full_name if r["responsible"] else None, "overdue": r["overdue"]}
            for r in opp.worklist(db, actor, opportunityId, studentId)]


@router.get("/applications/{aid}", tags=["opportunities"])
async def get_app(aid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    a = opp.get_app_for_staff(db, actor, aid)
    return {**ser(a), "history": ser(opp.history(db, a.id))}


@router.post("/applications/{aid}/assign", tags=["opportunities"])
async def assign(aid: str, request: Request, body: dict = Body(...), actor: Actor = Depends(current_actor),
                 db: Session = Depends(get_db)):
    return command(db, akey(actor), request, body, lambda: ser(opp.assign(
        db, actor, aid, body.get("responsibleId"), body.get("rowVersion"))))


@router.post("/applications/{aid}/progress", tags=["opportunities"])
async def app_progress(aid: str, request: Request, body: dict = Body(...), actor: Actor = Depends(current_actor),
                       db: Session = Depends(get_db)):
    return command(db, akey(actor), request, body, lambda: ser(opp.progress(
        db, actor, aid, body, body.get("rowVersion"))))


# ------------------------------- Мероприятия -------------------------------
@router.post("/events", tags=["events"], status_code=201)
async def create_event(body: dict = Body(...), actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    e = opp.create_event(db, actor, body)
    db.commit()
    return ser(e)


@router.get("/events", tags=["events"])
async def list_events(actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    """Мероприятия: свои — ментору, класса — классному руководителю, все — координатору и завучу."""
    from ..models import MentorEvent
    q = select(MentorEvent).order_by(MentorEvent.starts_at.desc())
    if not actor.any("coordinator", "admin", "deputy"):
        classes = actor.scopes("homeroom", "class")
        q = q.where((MentorEvent.mentor_id == actor.id) | (MentorEvent.class_id.in_(list(classes) or [None])))
    return ser(db.scalars(q).all())


@router.get("/events/{eid}", tags=["events"])
async def get_event(eid: str, actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    c = opp.event_card(db, actor, eid)
    return {"event": ser(c["event"]), "invited": c["invited"], "attended": c["attended"], "rate": c["rate"],
            "people": [{"id": str(p.id), "name": p.full_name, "attended": a} for p, a in c["people"]],
            "feedback": c["feedback"]}


@router.post("/events/{eid}/attendance", tags=["events"])
async def event_attendance(eid: str, body: dict = Body(...), actor: Actor = Depends(current_actor),
                           db: Session = Depends(get_db)):
    opp.mark_attendance(db, actor, eid, body.get("personId"), bool(body.get("attended")))
    db.commit()
    return {"ok": True}


@router.post("/events/{eid}/report", tags=["events"])
async def event_report(eid: str, body: dict = Body(...), actor: Actor = Depends(current_actor),
                       db: Session = Depends(get_db)):
    e = opp.report_event(db, actor, eid, body.get("actualResult", ""), body.get("followupOn"))
    db.commit()
    return ser(e)


@router.post("/events/{eid}/followup", tags=["events"])
async def event_followup(eid: str, body: dict = Body(...), actor: Actor = Depends(current_actor),
                         db: Session = Depends(get_db)):
    e = opp.followup(db, actor, eid, body.get("note", ""))
    db.commit()
    return ser(e)


@router.post("/events/{eid}/feedback", tags=["events"])
async def event_feedback(eid: str, body: dict = Body(...), actor: Actor = Depends(current_actor),
                         db: Session = Depends(get_db)):
    opp.leave_feedback(db, actor, eid, body.get("score", 0), body.get("text"))
    db.commit()
    return {"ok": True}


# ------------------------------- Календарь -------------------------------
@router.get("/calendars", tags=["calendar"])
async def calendars(actor: Actor = Depends(require("admin", "pavilion", "coordinator")), db: Session = Depends(get_db)):
    from ..adapters.google_calendar import get_adapter
    return {"mode": get_adapter(db).mode,
            "sources": ser(db.scalars(select(CalendarSource)).all()),
            "conflicts": ser(db.scalars(select(CalendarLink).where(CalendarLink.status == "conflict")).all())}


@router.post("/calendars/{cid}/sync", tags=["calendar"])
async def sync(cid: str, actor: Actor = Depends(require("admin", "pavilion", "coordinator")),
               db: Session = Depends(get_db)):
    src = db.get(CalendarSource, cid)
    if not src:
        raise not_found()
    res = cal.sync(db, src)
    db.commit()
    return {"stats": res, "status": src.status, "lastSuccessAt": src.last_success_at}


@router.post("/calendars/ics/preview", tags=["calendar"])
async def ics_preview(file: UploadFile = File(...), actor: Actor = Depends(require("admin", "coordinator", "pavilion"))):
    return cal.preview_ics(await file.read())


@router.post("/calendars/ics/import", tags=["calendar"])
async def ics_import(file: UploadFile = File(...), purpose: str = Form(...), selected: str = Form(""),
                     name: str = Form("ICS"), actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    events = cal.preview_ics(await file.read())
    src = db.scalar(select(CalendarSource).where(CalendarSource.external_calendar_id == f"ics:{name}"))
    if not src:
        src = CalendarSource(kind="ics", purpose=purpose, name=name, external_calendar_id=f"ics:{name}")
        db.add(src)
        db.flush()
    ids = set(selected.split(",")) if selected else {e["id"] for e in events}
    stats = cal.import_selected(db, actor, src, events, ids, purpose)
    db.commit()
    return stats


@router.post("/calendar-links/{lid}/resolve", tags=["calendar"])
async def resolve(lid: str, body: dict = Body(...), actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    l = cal.resolve_conflict(db, actor, lid, body.get("keep"))
    db.commit()
    return ser(l)


@router.post("/test/calendar/down", tags=["test-mode"])
def calendar_down(body: dict = Body(...), db: Session = Depends(get_db)):
    if not get_settings().is_test_mode:
        raise not_found()
    from ..adapters.google_calendar import FakeCalendarAdapter
    FakeCalendarAdapter(db).set_down(bool(body.get("down")))
    db.commit()
    return {"ok": True}


@router.post("/test/calendar/{calendar_id}/events", tags=["test-mode"])
def calendar_external_change(calendar_id: str, body: dict = Body(...), db: Session = Depends(get_db)):
    """Имитация изменения во внешнем Google Calendar: создание, перенос, отмена события или экземпляра."""
    if not get_settings().is_test_mode:
        raise not_found()
    from ..adapters.google_calendar import FakeCalendarAdapter
    fake = FakeCalendarAdapter(db)
    was = fake._down()
    fake.set_down(False)
    res = fake.upsert(calendar_id, body.get("id"), body.get("event", {}))
    fake.set_down(was)
    db.commit()
    return res


# ------------------------------- Задачи администрации -------------------------------
def task_out(db, t: AdminTask):
    return {**ser(t), "statusTitle": tasks_svc.STATUSES[t.status], "overdue": tasks_svc.is_overdue(t),
            "assignee": db.get(Person, t.assignee_id).full_name if t.assignee_id else None,
            "history": ser(db.scalars(select(AdminTaskHistory).where(AdminTaskHistory.task_id == t.id)
                                      .order_by(AdminTaskHistory.at)).all())}


@router.get("/admin/tasks", tags=["tasks"])
async def list_tasks(assignee: str | None = None, status: str | None = None, dueBefore: str | None = None,
                     entityId: str | None = None, overdue: bool = False, actor: Actor = Depends(current_actor),
                     db: Session = Depends(get_db)):
    if not actor.is_staff:
        raise forbidden()
    return [task_out(db, t) for t in tasks_svc.list_tasks(db, actor, assignee=assignee, status=status,
                                                          due_before=dueBefore, entity_id=entityId, overdue=overdue)]


@router.post("/admin/tasks", tags=["tasks"], status_code=201)
async def create_task(request: Request, body: dict = Body(...), actor: Actor = Depends(current_actor),
                      db: Session = Depends(get_db)):
    if not tasks_svc.can_manage(actor):
        raise forbidden()
    return command(db, akey(actor), request, body, lambda: task_out(db, tasks_svc.create_task(db, actor.id, body)), 201)


@router.patch("/admin/tasks/{tid}", tags=["tasks"])
async def update_task(tid: str, request: Request, body: dict = Body(...), actor: Actor = Depends(current_actor),
                      db: Session = Depends(get_db)):
    return command(db, akey(actor), request, body, lambda: task_out(db, tasks_svc.update_task(
        db, actor, tid, body.get("rowVersion"), {k: v for k, v in body.items() if k != "rowVersion"})))


# ------------------------------- Telegram -------------------------------
@router.post("/telegram/webhook", tags=["telegram"])
def webhook(update: dict = Body(...), x_telegram_bot_api_secret_token: str | None = Header(None),
            db: Session = Depends(get_db)):
    """HTTPS webhook с проверкой секрета и дедупликацией update_id (TG-04)."""
    if x_telegram_bot_api_secret_token != get_settings().telegram_webhook_secret:
        raise unauthorized()
    res = tg.handle_update(db, update)
    db.commit()
    return res


@router.post("/me/telegram", tags=["telegram"])
async def bind_telegram(body: dict = Body(...), actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    b = tg.confirm_link_code(db, actor, body.get("code", ""))
    db.commit()
    return {"ok": True, "telegramUserId": b.telegram_user_id}


@router.get("/admin/inbox", tags=["telegram"])
async def inbox(actor: Actor = Depends(require("coordinator", "admin")), db: Session = Depends(get_db)):
    return ser(db.scalars(select(InboxItem).order_by(InboxItem.created_at.desc()).limit(200)).all())


@router.post("/admin/inbox/link", tags=["telegram"])
async def inbox_link(body: dict = Body(...), actor: Actor = Depends(current_actor), db: Session = Depends(get_db)):
    i = tg.add_link_manually(db, actor, body.get("url", ""), body.get("text", ""))
    db.commit()
    return ser(i)


@router.post("/admin/inbox/{iid}/process", tags=["telegram"])
async def inbox_process(iid: str, body: dict = Body(...), actor: Actor = Depends(current_actor),
                        db: Session = Depends(get_db)):
    i = tg.process_inbox(db, actor, iid, body.get("action"), body)
    db.commit()
    return ser(i)


@router.post("/admin/telegram/chats", tags=["telegram"])
async def add_chat(body: dict = Body(...), actor: Actor = Depends(require("admin")), db: Session = Depends(get_db)):
    c = TelegramChat(chat_id=int(body["chatId"]), title=body.get("title", ""), kind=body.get("kind", "group"),
                     coordinator_id=body.get("coordinatorId"), public_username=body.get("username"))
    db.add(c)
    db.commit()
    return ser(c)


@router.post("/test/telegram/send", tags=["test-mode"])
def tg_simulate(body: dict = Body(...), db: Session = Depends(get_db)):
    """ТЕСТОВЫЙ РЕЖИМ: имитация входящего сообщения боту (личный чат, группа или канал)."""
    if not get_settings().is_test_mode:
        raise not_found()
    import secrets as _s
    uid, chat, text = int(body.get("uid") or 777000), body.get("chat", "private"), body.get("text", "")
    msg = {"message_id": _s.randbelow(10**6), "date": int(clock.now().timestamp()), "text": text,
           "from": {"id": uid, "is_bot": False, "first_name": "Тест"}}
    if chat == "private":
        msg["chat"] = {"id": uid, "type": "private"}
        update = {"update_id": _s.randbelow(10**9), "message": msg}
    else:
        cid = int(chat)
        ch = db.scalar(select(TelegramChat).where(TelegramChat.chat_id == cid))
        kind = ch.kind if ch else "group"
        msg["chat"] = {"id": cid, "type": "channel" if kind == "channel" else "supergroup",
                       "username": ch.public_username if ch else None}
        update = {"update_id": _s.randbelow(10**9), ("channel_post" if kind == "channel" else "message"): msg}
    res = tg.handle_update(db, update)
    db.commit()
    return res


@router.get("/test/telegram/outbound", tags=["test-mode"])
def tg_outbound(db: Session = Depends(get_db)):
    if not get_settings().is_test_mode:
        raise not_found()
    from ..models import TelegramOutbound
    return ser(db.scalars(select(TelegramOutbound).order_by(TelegramOutbound.created_at.desc()).limit(100)).all())
