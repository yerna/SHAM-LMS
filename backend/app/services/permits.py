"""Разрешение родителя и возврат ученика (PASS-01..04)."""
from datetime import datetime, timedelta

from sqlalchemy import select, update, and_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import clock
from ..errors import not_found, forbidden, invalid, conflict
from ..models import Permit, PermitVersion, PermitApproval, Person, ClassGroup, Incident
from ..security import Actor, class_of
from .common import (audit, emit, notify, people_with_role, check_version, bump, open_incident, incident_log,
                     parse_dt)
from .schedule import student_lessons, lesson_label

TYPES = {"temporary_exit": "Временный выход с возвратом", "leave_for_day": "Уход до конца дня",
         "late_entry": "Согласованный поздний вход"}
STATUS = {"draft": "Черновик", "submitted": "Отправлено", "homeroom_approved": "Одобрено кл. руководителем",
          "published": "Опубликовано на посту", "returned": "Возвращено на уточнение", "rejected": "Отклонено",
          "cancelled": "Отменено", "exiting": "Доступ на выход предоставлен", "exited": "Вышел",
          "closed": "Закрыто", "expired_unused": "Не использовано"}
MATERIAL = ("type", "valid_from", "valid_until", "pickup_mode", "pickup_name", "student_id")


def current(db: Session, permit: Permit) -> PermitVersion:
    return db.scalar(select(PermitVersion).where(PermitVersion.permit_id == permit.id,
                                                 PermitVersion.version == permit.current_version))


def homerooms_for(db: Session, student_id) -> list:
    cid = class_of(db, student_id)
    return people_with_role(db, "homeroom", "class", cid) if cid else []


def can_view(db: Session, actor: Actor, permit: Permit) -> bool:
    """Причину и карточку видят только участники согласования, родитель и пост (поля поста урезаны)."""
    if permit.student_id in actor.child_ids and permit.guardian_id == actor.id:
        return True
    if permit.student_id in actor.child_ids:
        return True  # второй законный представитель видит решение
    cid = class_of(db, permit.student_id)
    if cid and actor.has("homeroom", "class", cid):
        return True
    return actor.any("deputy", "admin")


def get_visible(db: Session, actor: Actor, permit_id) -> Permit:
    p = db.get(Permit, permit_id)
    if not p or not can_view(db, actor, p):
        raise not_found()
    return p


def _validate(data: dict) -> dict:
    t = data.get("type")
    if t not in TYPES:
        raise invalid("Неизвестный тип заявки", {"type": "enum"})
    start, until = parse_dt(data.get("from") or data.get("valid_from")), parse_dt(data.get("until") or data.get("valid_until"))
    if not start or not until or until <= start:
        raise invalid("Окончание должно быть позже начала", {"until": "after_from"})
    if until - start > timedelta(hours=14):
        raise invalid("Разрешение действует в пределах одного дня", {"until": "too_long"})
    mode = data.get("pickupMode") or data.get("pickup_mode") or "self"
    if mode not in ("self", "person"):
        raise invalid("Укажите, кто забирает", {"pickupMode": "enum"})
    name = (data.get("pickupName") or data.get("pickup_name") or "").strip() or None
    if t != "late_entry" and mode == "person" and not name:
        raise invalid("Укажите, кто забирает ребёнка", {"pickupName": "required"})
    reason = (data.get("reason") or "").strip()
    if not reason:
        raise invalid("Укажите причину", {"reason": "required"})
    return dict(type=t, valid_from=start, valid_until=until, reason=reason, pickup_mode=mode, pickup_name=name,
                pickup_contact=(data.get("pickupContact") or data.get("pickup_contact") or None))


def preview(db: Session, student_id, data: dict) -> dict:
    v = _validate(data)
    lessons = student_lessons(db, student_id, v["valid_from"], v["valid_until"])
    return {"durationMinutes": int((v["valid_until"] - v["valid_from"]).total_seconds() // 60),
            "missedLessons": [lesson_label(db, l) for l in lessons]}


def create(db: Session, actor: Actor, data: dict) -> Permit:
    from uuid import UUID
    try:
        student_id = UUID(str(data.get("studentId") or data.get("student_id")))
    except ValueError:
        raise not_found()
    if student_id not in actor.child_ids:
        raise not_found()  # нет действующей проверенной связи — как будто записи нет
    v = _validate(data)
    submit = data.get("submit", True)
    p = Permit(student_id=student_id, guardian_id=actor.id, status="submitted" if submit else "draft",
               created_at=clock.now(), updated_at=clock.now())
    db.add(p)
    db.flush()
    db.add(PermitVersion(permit_id=p.id, version=1, created_by=actor.id, created_at=clock.now(), **v))
    audit(db, actor.id, "permit.created", "permit", p.id)
    if submit:
        _on_submitted(db, p)
    return p


def _on_submitted(db: Session, p: Permit):
    notify(db, homerooms_for(db, p.student_id), "permit", "Новая заявка на выход ученика", f"/permits/{p.id}",
           "permit", p.id, dedupe=f"permit-sub:{p.id}:{p.current_version}")
    emit(db, "PermitSubmitted", "permit", p.id, p.current_version)


def submit(db: Session, actor: Actor, permit_id, version: int | None):
    p = get_visible(db, actor, permit_id)
    if p.guardian_id != actor.id:
        raise forbidden()
    check_version(p, version)
    if p.status not in ("draft", "returned"):
        raise conflict("invalid_state", "Заявку нельзя отправить в текущем статусе")
    p.status = "submitted"
    bump(p)
    _on_submitted(db, p)
    return p


def modify(db: Session, actor: Actor, permit_id, version: int | None, data: dict) -> Permit:
    """Изменение ребёнка, окна, получателя или типа требует новой версии и повторных одобрений (PASS-02)."""
    p = get_visible(db, actor, permit_id)
    if p.guardian_id != actor.id:
        raise forbidden()
    check_version(p, version)
    if p.status in ("exiting", "exited", "closed", "cancelled", "rejected", "expired_unused"):
        raise conflict("invalid_state", "После выхода изменить заявку может только сотрудник школы")
    v = _validate({**data, "studentId": str(p.student_id)})
    p.current_version += 1
    db.add(PermitVersion(permit_id=p.id, version=p.current_version, created_by=actor.id, created_at=clock.now(), **v))
    p.status = "submitted"
    p.updated_at = clock.now()
    bump(p)
    audit(db, actor.id, "permit.new_version", "permit", p.id, version=p.current_version)
    _on_submitted(db, p)
    return p


def cancel(db: Session, actor: Actor, permit_id, version: int | None):
    p = get_visible(db, actor, permit_id)
    if p.guardian_id != actor.id and not actor.any("deputy", "admin"):
        raise forbidden()
    check_version(p, version)
    if p.status in ("exiting", "exited", "closed", "expired_unused", "cancelled", "rejected"):
        raise conflict("invalid_state", "Отмена возможна только до выхода")
    p.status = "cancelled"
    bump(p)
    audit(db, actor.id, "permit.cancelled", "permit", p.id)
    emit(db, "PermitCancelled", "permit", p.id, p.current_version)
    return p


def decide(db: Session, actor: Actor, permit_id, version: int, stage: str, decision: str, comment: str | None):
    """POST /permits/{id}/decisions: автор из сеанса, проверка полномочий и порядка (§16)."""
    p = db.get(Permit, permit_id)
    if not p or not can_view(db, actor, p) or p.student_id in actor.child_ids and not actor.is_staff:
        raise not_found()
    if stage not in ("homeroom", "deputy") or decision not in ("approve", "return", "reject"):
        raise invalid("Неизвестный этап или решение", {"stage": "enum", "decision": "enum"})
    cid = class_of(db, p.student_id)
    if stage == "homeroom" and not actor.has("homeroom", "class", cid):
        raise forbidden("Решение на этом этапе принимает классный руководитель ученика")
    if stage == "deputy" and not actor.has("deputy"):
        raise forbidden("Решение на этом этапе принимает завуч")
    if int(version) != p.current_version:
        raise conflict("version_conflict", "Решение относится к устаревшей версии заявки")
    expected = {"homeroom": "submitted", "deputy": "homeroom_approved"}[stage]
    if p.status != expected:
        raise conflict("invalid_order", "Нарушен порядок согласования")
    if decision != "approve" and not (comment or "").strip():
        raise invalid("Укажите пояснение", {"comment": "required"})
    if stage == "deputy":
        first = db.scalar(select(PermitApproval).where(PermitApproval.permit_id == p.id,
                                                       PermitApproval.version == p.current_version,
                                                       PermitApproval.stage == "homeroom"))
        if first and first.actor_id == actor.id:
            raise forbidden("Двойное одобрение одним лицом запрещено")
    try:
        with db.begin_nested():
            db.add(PermitApproval(permit_id=p.id, version=p.current_version, stage=stage, decision=decision,
                                  actor_id=actor.id, comment=comment, at=clock.now()))
            db.flush()
    except IntegrityError:
        raise conflict("already_decided", "Решение по этому этапу уже принято")
    if decision == "approve":
        p.status = "homeroom_approved" if stage == "homeroom" else "published"
    else:
        p.status = "returned" if decision == "return" else "rejected"
    p.updated_at = clock.now()
    bump(p)
    audit(db, actor.id, f"permit.{decision}", "permit", p.id, stage=stage, version=p.current_version)
    if p.status == "homeroom_approved":
        notify(db, people_with_role(db, "deputy"), "permit", "Заявка ожидает решения завуча",
               f"/permits/{p.id}", "permit", p.id, dedupe=f"permit-dep:{p.id}:{p.current_version}")
    if p.status == "published":
        emit(db, "PermitApproved", "permit", p.id, p.current_version)
        notify(db, [p.guardian_id], "permit", "Заявка одобрена и передана на пост", f"/permits/{p.id}",
               "permit", p.id)
    elif p.status in ("returned", "rejected"):
        emit(db, "PermitRejected", "permit", p.id, p.current_version, decision=decision)
        notify(db, [p.guardian_id], "permit", "По заявке принято решение", f"/permits/{p.id}", "permit", p.id)
    return p


def extend(db: Session, actor: Actor, permit_id, version: int | None, until, reason: str):
    """Продление после выхода — решение сотрудника; исходный срок и уведомления сохраняются (PASS-04)."""
    if not actor.any("deputy", "duty"):
        raise forbidden()
    p = db.get(Permit, permit_id)
    if not p:
        raise not_found()
    check_version(p, version)
    if p.status != "exited":
        raise conflict("invalid_state", "Продлевается только разрешение после выхода")
    cur = current(db, p)
    new_until = parse_dt(until)
    if not new_until or new_until <= cur.valid_until:
        raise invalid("Новый срок должен быть позже текущего", {"until": "after"})
    p.current_version += 1
    db.add(PermitVersion(permit_id=p.id, version=p.current_version, type=cur.type, valid_from=cur.valid_from,
                         valid_until=new_until, original_until=cur.original_until or cur.valid_until,
                         reason=cur.reason, pickup_mode=cur.pickup_mode, pickup_name=cur.pickup_name,
                         pickup_contact=cur.pickup_contact, created_by=actor.id, created_at=clock.now()))
    db.add(PermitApproval(permit_id=p.id, version=p.current_version, stage="deputy", decision="approve",
                          actor_id=actor.id, comment=f"Продление: {reason}", at=clock.now()))
    bump(p)
    audit(db, actor.id, "permit.extended", "permit", p.id)
    return p


# ------------------------------- Пост охраны -------------------------------
def post_card(db: Session, p: Permit) -> dict:
    """Карточка для охраны: без причины (её видят только участники согласования)."""
    v = current(db, p)
    s = db.get(Person, p.student_id)
    cid = class_of(db, p.student_id)
    cls = db.get(ClassGroup, cid) if cid else None
    return {"id": str(p.id), "studentId": str(s.id), "student": s.full_name, "class": cls.code if cls else "",
            "type": v.type, "typeTitle": TYPES[v.type], "from": v.valid_from, "until": v.valid_until,
            "pickup": "самостоятельно" if v.pickup_mode == "self" else v.pickup_name,
            "verification": v.verification if v.pickup_mode == "person" else "сверка ученика по справочнику",
            "status": p.status, "statusTitle": STATUS[p.status], "exitAt": p.exit_at, "returnAt": p.return_at,
            "version": p.current_version}


def post_board(db: Session) -> list[dict]:
    now = clock.now()
    day_start = clock.at_local(clock.today_local(), 0)
    rows = db.scalars(select(Permit).join(PermitVersion, and_(PermitVersion.permit_id == Permit.id,
                                                             PermitVersion.version == Permit.current_version))
                      .where(Permit.status.in_(["published", "exiting", "exited"]),
                             PermitVersion.valid_until >= day_start - timedelta(hours=12),
                             PermitVersion.valid_from <= now + timedelta(hours=14))
                      .order_by(PermitVersion.valid_from)).all()
    return [post_card(db, p) for p in rows]


def find_usable(db: Session, student_id, direction: str, at: datetime) -> Permit | None:
    q = (select(Permit).join(PermitVersion, and_(PermitVersion.permit_id == Permit.id,
                                                 PermitVersion.version == Permit.current_version))
         .where(Permit.student_id == student_id))
    if direction == "out":
        q = q.where(Permit.status.in_(["published", "exiting"]), PermitVersion.type.in_(["temporary_exit", "leave_for_day"]),
                    PermitVersion.valid_from <= at, PermitVersion.valid_until >= at)
    else:
        q = q.where(((Permit.status == "exited") & (PermitVersion.type == "temporary_exit")) |
                    ((Permit.status == "published") & (PermitVersion.type == "late_entry")))
    return db.scalar(q.order_by(PermitVersion.valid_from).limit(1))


def consume_exit(db: Session, permit_id, event_id, at: datetime, confirm: bool) -> bool:
    """Атомарное погашение: один физический выход — один пропуск, даже при двух турникетах (PASS-03)."""
    if confirm:
        res = db.execute(update(Permit).where(
            Permit.id == permit_id,
            ((Permit.status == "published") | ((Permit.status == "exiting") & (Permit.exit_event_id == event_id))))
            .values(status="exited", exit_at=at, exit_event_id=event_id, row_version=Permit.row_version + 1))
    else:
        res = db.execute(update(Permit).where(Permit.id == permit_id, Permit.status == "published")
                         .values(status="exiting", exit_event_id=event_id, row_version=Permit.row_version + 1))
    return res.rowcount == 1


def on_exit(db: Session, p: Permit):
    v = current(db, p)
    if v.type == "leave_for_day":
        p.status = "closed"  # уход до конца дня — закрыть без ожидания возврата
    emit(db, "PermitUsed", "permit", p.id, p.current_version, direction="out")


def on_return(db: Session, p: Permit, at: datetime, event_id) -> Incident | None:
    res = db.execute(update(Permit).where(Permit.id == p.id, Permit.status == "exited")
                     .values(status="closed", return_at=at, return_event_id=event_id,
                             row_version=Permit.row_version + 1))
    if res.rowcount != 1:
        return None
    inc = db.scalar(select(Incident).where(Incident.dedupe_key == f"return:{p.id}"))
    if inc:
        # поздний факт связать с инцидентом; дежурный закрывает проверку с основанием
        incident_log(db, inc, None, "linked", f"Зафиксирован вход {clock.local(at):%H:%M}")
        inc.details = {**(inc.details or {}), "returnedAt": at.isoformat()}
    emit(db, "PermitUsed", "permit", p.id, p.current_version, direction="in")
    return inc


def tick(db: Session, now: datetime | None = None) -> dict:
    """Фоновая проверка сроков: «Не использовано», «Возврат не подтверждён» (PASS-03 таблица)."""
    now = now or clock.now()
    stats = {"expired_unused": 0, "return_incidents": 0}
    rows = db.execute(select(Permit, PermitVersion).join(PermitVersion, and_(
        PermitVersion.permit_id == Permit.id, PermitVersion.version == Permit.current_version))
        .where(Permit.status.in_(["published", "exiting", "exited"]), PermitVersion.valid_until < now)).all()
    for p, v in rows:
        if p.status in ("published", "exiting") and p.exit_at is None:
            p.status = "expired_unused"
            stats["expired_unused"] += 1
            emit(db, "PermitExpiredUnused", "permit", p.id, p.current_version)
        elif p.status == "exited" and v.type == "temporary_exit":
            s = db.get(Person, p.student_id)
            recipients = people_with_role(db, "duty") + homerooms_for(db, p.student_id)
            _, created = open_incident(db, "return_not_confirmed", f"return:{p.id}",
                                       f"Возврат не подтверждён: {s.short_name}", student_id=p.student_id,
                                       entity_type="permit", entity_id=p.id,
                                       details={"until": v.valid_until.isoformat()}, notify_ids=recipients)
            stats["return_incidents"] += int(created)
    return stats


def list_for_actor(db: Session, actor: Actor) -> list[Permit]:
    q = select(Permit).order_by(Permit.created_at.desc())
    if actor.any("deputy", "admin"):
        return list(db.scalars(q.limit(200)))
    ids = set(actor.child_ids)
    for cid in actor.scopes("homeroom", "class"):
        from ..models import ClassMembership
        ids |= set(db.scalars(select(ClassMembership.person_id).where(ClassMembership.class_id == cid)))
    if not ids:
        return []
    return list(db.scalars(q.where(Permit.student_id.in_(ids)).limit(200)))
