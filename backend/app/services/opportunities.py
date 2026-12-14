"""Возможности, каталог, заявки и сопровождение (OPP-01..06, §23); менторские мероприятия (EVT-01..02)."""
from datetime import datetime

from sqlalchemy import select, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import clock
from ..config import get_settings
from ..errors import not_found, forbidden, invalid, conflict
from ..models import (Opportunity, OpportunityDistribution, Application, ApplicationUpdate, Person, ClassMembership,
                      ClassGroup, MentorEvent, EventInvitation, EventFeedback)
from ..security import Actor, class_of
from .common import audit, emit, notify, parse_dt, check_version, bump, people_with_role

KINDS = {"contest": "Конкурс", "olympiad": "Олимпиада", "festival": "Фестиваль", "internship": "Стажировка",
         "summer_school": "Летняя школа", "announcement": "Объявление"}
STAGES = ["interest", "school_registration", "preparation", "external_submission", "participation", "result"]
STAGE_TITLES = {"interest": "Интерес", "school_registration": "Школьная регистрация", "preparation": "Подготовка",
                "external_submission": "Внешняя подача", "participation": "Участие", "result": "Итог"}
APP_STATUS = {"interest": "Хочу участвовать", "registered": "Зарегистрирован в школе", "declined": "Отказ",
              "withdrawn": "Отозвана"}


def create(db: Session, actor: Actor, data: dict) -> Opportunity:
    if not actor.any("coordinator", "admin", "deputy", "career"):
        raise forbidden()
    if data.get("kind") not in KINDS or not data.get("title") or not data.get("organizer"):
        raise invalid("Укажите вид, название и организатора", {"kind": "enum"})
    o = Opportunity(kind=data["kind"], title=data["title"], direction=data.get("direction") or "Общее",
                    description=data.get("description"), conditions=data.get("conditions"),
                    organizer=data["organizer"], source_url=data.get("sourceUrl"), form_url=data.get("formUrl"),
                    grade_min=int(data["gradeMin"]) if data.get("gradeMin") else None,
                    grade_max=int(data["gradeMax"]) if data.get("gradeMax") else None,
                    school_deadline=parse_dt(data.get("schoolDeadline")),
                    external_deadline=parse_dt(data.get("externalDeadline")),
                    timezone=data.get("timezone") or "Asia/Almaty", is_internal=bool(data.get("isInternal")),
                    has_enrollment=data["kind"] != "announcement" and data.get("hasEnrollment", True) is not False,
                    status=data.get("status") or "published", created_by=actor.id, created_at=clock.now())
    db.add(o)
    db.flush()
    audit(db, actor.id, "opportunity.created", "opportunity", o.id)
    return o


def distribute(db: Session, actor: Actor, opp_id, class_ids: list) -> OpportunityDistribution:
    """Журнал рассылки: кому и когда направлено (OPP-01)."""
    if not actor.any("coordinator", "admin", "deputy"):
        raise forbidden()
    o = db.get(Opportunity, opp_id)
    if not o:
        raise not_found()
    today = clock.today_local()
    sids = list(set(db.scalars(select(ClassMembership.person_id).where(
        ClassMembership.class_id.in_(class_ids), ClassMembership.valid_from <= today,
        or_(ClassMembership.valid_to.is_(None), ClassMembership.valid_to >= today)))))
    codes = ", ".join(sorted(db.scalars(select(ClassGroup.code).where(ClassGroup.id.in_(class_ids)))))
    d = OpportunityDistribution(opportunity_id=o.id, audience=codes, recipients=len(sids), sent_by=actor.id,
                                sent_at=clock.now(), student_ids=[str(s) for s in sids])
    db.add(d)
    notify(db, sids, "opportunity", f"Новая возможность: {o.title[:80]}", f"/opportunities/{o.id}",
           "opportunity", o.id)
    return d


def eligibility(o: Opportunity, student: Person) -> str | None:
    """Пояснение, почему регистрация ограничена (карточка остаётся видимой, OPP-03)."""
    if o.status == "closed":
        return "Приём закрыт"
    if not o.has_enrollment:
        return "Информационное объявление: регистрация не требуется"
    if o.school_deadline and o.school_deadline < clock.now():
        return "Срок школьной регистрации истёк"
    g = student.grade
    if g is not None and ((o.grade_min and g < o.grade_min) or (o.grade_max and g > o.grade_max)):
        return f"Для {o.grade_min or ''}–{o.grade_max or ''} классов"
    return None


def catalog(db: Session, actor: Actor, tab="all", q: str | None = None, direction: str | None = None,
            grade: int | None = None, deadline_before: str | None = None) -> list[dict]:
    query = select(Opportunity).where(Opportunity.status.in_(["published", "closed"]))
    if q:
        query = query.where(or_(Opportunity.title.ilike(f"%{q}%"), Opportunity.organizer.ilike(f"%{q}%"),
                                Opportunity.description.ilike(f"%{q}%")))
    if direction:
        query = query.where(Opportunity.direction == direction)
    if grade:
        query = query.where(or_(Opportunity.grade_min.is_(None), Opportunity.grade_min <= grade),
                            or_(Opportunity.grade_max.is_(None), Opportunity.grade_max >= grade))
    if deadline_before:
        query = query.where(Opportunity.school_deadline <= parse_dt(deadline_before))
    opps = db.scalars(query.order_by(Opportunity.school_deadline.nulls_last())).all()
    me = actor.person
    apps = {a.opportunity_id: a for a in db.scalars(select(Application).where(Application.student_id == me.id))}
    out = []
    for o in opps:
        reason = eligibility(o, me) if me.kind == "student" else None
        if tab == "my_class" and me.grade and ((o.grade_min and me.grade < o.grade_min) or
                                               (o.grade_max and me.grade > o.grade_max)):
            continue
        if tab == "mine" and o.id not in apps:
            continue
        a = apps.get(o.id)
        out.append({"opp": o, "restriction": reason, "application": a,
                    "responsible": db.get(Person, a.responsible_id).full_name if a and a.responsible_id else None})
    return out


def respond(db: Session, actor: Actor, opp_id, action: str) -> Application:
    """«Хочу участвовать» / «Зарегистрироваться в школе» / отказ / отзыв. Повтор не создаёт дубль (OPP-04)."""
    if actor.person.kind != "student":
        raise forbidden()
    o = db.get(Opportunity, opp_id)
    if not o or o.status == "draft":
        raise not_found()
    if action not in ("interest", "register", "decline", "withdraw", "confirm"):
        raise invalid("Неизвестное действие", {"action": "enum"})
    a = db.scalar(select(Application).where(Application.opportunity_id == o.id, Application.student_id == actor.id))
    if action in ("interest", "register"):
        reason = eligibility(o, actor.person)
        if reason:
            raise invalid(reason, {"opportunity": "restricted"})
    if not a:
        if action in ("withdraw", "confirm"):
            raise not_found()
        a = Application(opportunity_id=o.id, student_id=actor.id, status="interest", stage="interest",
                        created_at=clock.now(), updated_at=clock.now())
        try:
            with db.begin_nested():
                db.add(a)
                db.flush()
        except IntegrityError:
            a = db.scalar(select(Application).where(Application.opportunity_id == o.id,
                                                    Application.student_id == actor.id))
    prev = a.status
    if action == "interest":
        if a.status in ("declined", "withdrawn"):
            a.status = "interest"
    elif action == "register":
        a.status = "registered"
        if STAGES.index(a.stage) < 1:
            a.stage = "school_registration"
    elif action == "decline":
        a.status = "declined"
    elif action == "withdraw":
        a.status = "withdrawn"
    elif action == "confirm":
        a.student_confirmed_at = clock.now()
    a.updated_at = clock.now()
    if prev != a.status or action == "confirm":
        bump(a)
        db.add(ApplicationUpdate(application_id=a.id, author_id=actor.id, action=f"student.{action}", stage=a.stage,
                                 at=clock.now()))
    if action in ("interest", "register") and not a.responsible_id:
        # Пока не назначен ответственный — задача в очереди координатора, не считается принятой в сопровождение
        notify(db, people_with_role(db, "coordinator"), "opportunity", "Новый отклик ждёт ответственного",
               f"/staff/applications/{a.id}", "application", a.id, dedupe=f"app-q:{a.id}")
    return a


def staff_can(db: Session, actor: Actor, a: Application, o: Opportunity | None = None) -> bool:
    """Ментор — закреплённые ученики, профориентатор — порученные направления, завуч/админ — все (OPP-05)."""
    if actor.any("deputy", "admin", "coordinator"):
        return True
    o = o or db.get(Opportunity, a.opportunity_id)
    cid = class_of(db, a.student_id)
    if cid and actor.has("mentor", "class", cid):
        return True
    if o.direction in actor.scopes("career", "direction"):
        return True
    return False


def worklist(db: Session, actor: Actor, opp_id=None, student_id=None) -> list[dict]:
    q = select(Application, Opportunity).join(Opportunity, Opportunity.id == Application.opportunity_id)
    if opp_id:
        q = q.where(Application.opportunity_id == opp_id)
    if student_id:
        q = q.where(Application.student_id == student_id)
    out = []
    now = clock.now()
    for a, o in db.execute(q.order_by(Application.next_due.nulls_last())).all():
        if not staff_can(db, actor, a, o):
            continue
        s = db.get(Person, a.student_id)
        cid = class_of(db, a.student_id)
        cls = db.get(ClassGroup, cid) if cid else None
        out.append({"app": a, "opp": o, "student": s, "class": cls.code if cls else "",
                    "responsible": db.get(Person, a.responsible_id) if a.responsible_id else None,
                    "overdue": bool(a.next_due and a.next_due < now and a.stage != "result")})
    return out


def get_app_for_staff(db: Session, actor: Actor, app_id) -> Application:
    a = db.get(Application, app_id)
    if not a:
        raise not_found()
    if not staff_can(db, actor, a):
        raise forbidden("Изменение за пределами вашего назначения")
    return a


def assign(db: Session, actor: Actor, app_id, responsible_id, version: int | None = None):
    """У каждой активной заявки один ведущий сотрудник (OPP-02, OPP-06)."""
    if not actor.any("coordinator", "deputy", "admin"):
        raise forbidden()
    a = get_app_for_staff(db, actor, app_id)
    check_version(a, version)
    a.responsible_id = responsible_id
    bump(a)
    db.add(ApplicationUpdate(application_id=a.id, author_id=actor.id, action="assigned", stage=a.stage,
                             at=clock.now(), internal_note=f"Ответственный: {responsible_id}"))
    notify(db, [responsible_id], "opportunity", "Вам поручено сопровождение заявки", f"/staff/applications/{a.id}",
           "application", a.id)
    return a


def progress(db: Session, actor: Actor, app_id, data: dict, version: int | None = None) -> Application:
    a = get_app_for_staff(db, actor, app_id)
    check_version(a, version)
    o = db.get(Opportunity, a.opportunity_id)
    stage = data.get("stage") or a.stage
    if stage not in STAGES:
        raise invalid("Неизвестный этап", {"stage": "enum"})
    if stage == "external_submission" and o.is_internal:
        raise invalid("Для внутреннего мероприятия этап внешней подачи пропускается", {"stage": "internal"})
    if stage != "interest" and not a.responsible_id and a.status in ("interest", "registered"):
        raise conflict("no_responsible", "Сначала назначьте ответственного сотрудника")
    if stage == "external_submission" or data.get("submittedAt"):
        sub_at, proof = parse_dt(data.get("submittedAt")), (data.get("proof") or "").strip()
        if not sub_at or not proof:
            raise invalid("Подача организатору требует даты и подтверждения (квитанция, номер или ссылка)",
                          {"submittedAt": "required", "proof": "required"})
        if not a.submitted_at:
            a.submitted_at, a.submission_proof = sub_at, proof
    if stage == "result":
        a.result_place = data.get("place") or a.result_place
        a.result_diploma = data.get("diploma") or a.result_diploma
        a.result_link = data.get("link") or a.result_link
    a.stage = stage
    a.next_action = data.get("nextAction", a.next_action)
    a.next_due = parse_dt(data.get("nextDue")) if data.get("nextDue") else a.next_due
    a.updated_at = clock.now()
    bump(a)
    db.add(ApplicationUpdate(application_id=a.id, author_id=actor.id, action="progress", stage=stage,
                             result=data.get("result"), next_action=data.get("nextAction"),
                             next_due=parse_dt(data.get("nextDue")) if data.get("nextDue") else None,
                             student_note=data.get("studentNote"), internal_note=data.get("internalNote"),
                             at=clock.now()))
    if a.responsible_id and a.responsible_id != actor.id:
        notify(db, [a.responsible_id], "opportunity", "Обновление по заявке", f"/staff/applications/{a.id}",
               "application", a.id)
    return a


def history(db: Session, app_id, include_internal=True) -> list[ApplicationUpdate]:
    rows = db.scalars(select(ApplicationUpdate).where(ApplicationUpdate.application_id == app_id)
                      .order_by(ApplicationUpdate.at)).all()
    if not include_internal:
        for r in rows:
            db.expunge(r)
            r.internal_note = None
    return rows


def close(db: Session, actor: Actor, opp_id, note: str | None):
    """После срока: «Отправлено, заинтересованных нет, участников нет» (OPP-01)."""
    if not actor.any("coordinator", "admin", "deputy"):
        raise forbidden()
    o = db.get(Opportunity, opp_id)
    if not o:
        raise not_found()
    o.status, o.closed_at = "closed", clock.now()
    s = summary(db, o)
    if not note:
        note = "Отправлено, заинтересованных нет, участников нет" if s["active"] == 0 else "Приём закрыт"
    o.closure_note = note
    bump(o)
    audit(db, actor.id, "opportunity.closed", "opportunity", o.id)
    return o


def summary(db: Session, o: Opportunity) -> dict:
    """Уникальные ученики по конкурсу и этапу; явные отказы и отсутствие ответа отдельно (OPP-01, OPP-06)."""
    apps = db.scalars(select(Application).where(Application.opportunity_id == o.id)).all()
    distributed = set()
    for d in db.scalars(select(OpportunityDistribution).where(OpportunityDistribution.opportunity_id == o.id)):
        distributed |= set(d.student_ids or [])
    responded = {str(a.student_id) for a in apps}
    by_stage = {s: len({a.student_id for a in apps if a.stage == s and a.status in ("interest", "registered")})
                for s in STAGES}
    return {"distributed": len(distributed), "noResponse": len(distributed - responded),
            "declined": len({a.student_id for a in apps if a.status == "declined"}),
            "withdrawn": len({a.student_id for a in apps if a.status == "withdrawn"}),
            "active": len({a.student_id for a in apps if a.status in ("interest", "registered")}),
            "submitted": len({a.student_id for a in apps if a.submitted_at}),
            "unassigned": len({a.student_id for a in apps if a.status in ("interest", "registered")
                               and not a.responsible_id}),
            "byStage": by_stage}


def reminders(db: Session, now: datetime | None = None) -> int:
    """Напоминание о ближайшем шаге видит ответственный (OPP-06)."""
    now = now or clock.now()
    n = 0
    for a in db.scalars(select(Application).where(Application.next_due.is_not(None), Application.next_due < now,
                                                  Application.responsible_id.is_not(None),
                                                  Application.stage != "result")):
        notify(db, [a.responsible_id], "opportunity", "Просрочен следующий шаг по заявке",
               f"/staff/applications/{a.id}", "application", a.id, dedupe=f"app-due:{a.id}:{a.next_due.isoformat()}")
        n += 1
    return n


# ------------------------------- Менторские мероприятия -------------------------------
def create_event(db: Session, actor: Actor, data: dict) -> MentorEvent:
    if not actor.any("mentor", "coordinator", "admin"):
        raise forbidden()
    cid = data.get("classId")
    if cid and actor.has("mentor") and not actor.any("coordinator", "admin") and not actor.has("mentor", "class", cid):
        raise forbidden("Ментор ведёт мероприятия своих классов")
    for req in ("startsAt", "topic", "goal", "expectedResult"):
        if not data.get(req):
            raise invalid("Заполните дату, тему, цель и ожидаемый результат", {req: "required"})
    e = MentorEvent(mentor_id=actor.id, class_id=cid, starts_at=parse_dt(data["startsAt"]), topic=data["topic"],
                    goal=data["goal"], expected_result=data["expectedResult"], created_at=clock.now(),
                    status=data.get("status", "planned"), source=data.get("source", "portal"))
    db.add(e)
    db.flush()
    invitees = data.get("invitees")
    if invitees is None and cid:
        invitees = list(db.scalars(select(ClassMembership.person_id).where(ClassMembership.class_id == cid,
                                                                           ClassMembership.valid_to.is_(None))))
    for pid in invitees or []:
        db.add(EventInvitation(event_id=e.id, person_id=pid))
    return e


def _event_for(db, actor, event_id) -> MentorEvent:
    e = db.get(MentorEvent, event_id)
    if not e:
        raise not_found()
    if e.mentor_id != actor.id and not actor.any("coordinator", "admin", "deputy") and \
            not (e.class_id and actor.has("homeroom", "class", e.class_id)):
        raise not_found()
    return e


def mark_attendance(db: Session, actor: Actor, event_id, person_id, attended: bool):
    e = _event_for(db, actor, event_id)
    inv = db.scalar(select(EventInvitation).where(EventInvitation.event_id == e.id,
                                                  EventInvitation.person_id == person_id))
    if not inv:
        inv = EventInvitation(event_id=e.id, person_id=person_id)  # пришёл без приглашения — учитывается
        db.add(inv)
    inv.attended, inv.marked_by = attended, actor.id
    return inv


def report_event(db: Session, actor: Actor, event_id, actual: str, followup_on: str | None, photo=None):
    e = _event_for(db, actor, event_id)
    e.actual_result, e.status = actual, "held"
    if followup_on:
        from datetime import date
        e.followup_on = date.fromisoformat(followup_on)
    if photo:
        from .learning import save_file
        e.photo_file_id = save_file(db, actor.id, *photo, classification="restricted").id
    return e


def followup(db: Session, actor: Actor, event_id, note: str):
    e = _event_for(db, actor, event_id)
    e.followup_note = note
    return e


def leave_feedback(db: Session, actor: Actor, event_id, score: int, text: str | None):
    e = db.get(MentorEvent, event_id)
    if not e:
        raise not_found()
    if actor.id == e.mentor_id:
        group = "mentor"
    elif actor.person.kind == "student":
        group = "student"
        if not db.scalar(select(EventInvitation).where(EventInvitation.event_id == e.id,
                                                       EventInvitation.person_id == actor.id)):
            raise not_found()
    elif actor.any("teacher", "homeroom"):
        group = "teacher"
    else:
        raise forbidden()
    if not 1 <= int(score) <= 5:
        raise invalid("Оценка 1–5", {"score": "range"})
    fb = db.scalar(select(EventFeedback).where(EventFeedback.event_id == e.id, EventFeedback.author_id == actor.id))
    if fb:
        fb.score, fb.text = int(score), text
    else:
        db.add(EventFeedback(event_id=e.id, author_id=actor.id, group=group, score=int(score), text=text,
                             at=clock.now()))
    return e


def event_card(db: Session, actor: Actor, event_id) -> dict:
    """Доля явившихся от приглашённых; отзывы трёх групп раздельно, малые группы скрыты (EVT-01, EVT-02)."""
    e = _event_for(db, actor, event_id)
    invs = db.scalars(select(EventInvitation).where(EventInvitation.event_id == e.id)).all()
    invited = [i for i in invs]
    attended = [i for i in invs if i.attended]
    threshold = get_settings().feedback_min_group
    groups = {}
    for g in ("student", "teacher", "mentor"):
        fbs = db.scalars(select(EventFeedback).where(EventFeedback.event_id == e.id, EventFeedback.group == g)).all()
        hidden = 0 < len(fbs) < threshold and g != "mentor"
        groups[g] = {"count": len(fbs), "hidden": hidden,
                     "avg": None if hidden or not fbs else round(sum(f.score for f in fbs) / len(fbs), 2),
                     "texts": [] if hidden else [f.text for f in fbs if f.text]}
    return {"event": e, "invited": len(invited), "attended": len(attended),
            "rate": round(100 * len(attended) / len(invited)) if invited else 0,
            "people": [(db.get(Person, i.person_id), i.attended) for i in invs], "feedback": groups}
