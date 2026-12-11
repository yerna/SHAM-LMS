"""Связь с кадровой системой и отзыв доступа (HR-01, HR-02)."""
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import clock
from ..config import get_settings
from ..errors import not_found, invalid, forbidden, conflict
from ..models import (Employment, EmploymentEvent, RevocationTask, RevocationItem, GateDevice, RoleAssignment,
                      Account, Person, AdminTask, ExternalRef, TelegramBinding)
from ..security import Actor, revoke_sessions
from .common import audit, emit, notify, people_with_role, open_incident, parse_dt


def record_event(db: Session, actor_id, data: dict) -> tuple[EmploymentEvent, bool]:
    """POST /hr/employment-events. Повтор сообщения не создаёт вторую задачу."""
    ext = str(data.get("externalEventId") or "").strip()
    if not ext:
        raise invalid("externalEventId обязателен", {"externalEventId": "required"})
    existing = db.scalar(select(EmploymentEvent).where(EmploymentEvent.external_event_id == ext))
    if existing:
        return existing, False
    emp = db.scalar(select(Employment).where(Employment.hr_id == str(data.get("employmentId"))))
    if not emp:
        try:
            emp = db.get(Employment, data.get("employmentId"))
        except Exception:
            emp = None
    if not emp:
        raise not_found()
    status = data.get("status")
    if status not in ("terminated",):
        raise invalid("Поддерживается статус terminated", {"status": "enum"})
    eff = parse_dt(data.get("effectiveAt"))
    if not eff:
        raise invalid("effectiveAt обязателен", {"effectiveAt": "required"})
    ev = EmploymentEvent(external_event_id=ext, employment_id=emp.id, status=status, effective_at=eff,
                         responsible_id=data.get("responsibleId") or actor_id, received_at=clock.now())
    db.add(ev)
    db.flush()
    if emp.status == "active":
        emp.status = "terminating"
    audit(db, actor_id, "hr.employment_event", "employment", emp.id, effective_at=eff.isoformat())
    if eff <= clock.now():
        apply_event(db, ev)
    return ev, True


def apply_event(db: Session, ev: EmploymentEvent) -> RevocationTask:
    """В момент действия: отзыв ролей, сеансов и допусков; задания охране и ИТ (HR-01)."""
    if ev.processed_at:
        return db.scalar(select(RevocationTask).where(RevocationTask.employment_event_id == ev.id))
    emp = db.get(Employment, ev.employment_id)
    now = clock.now()
    emp.status, emp.end_at = "terminated", ev.effective_at
    for ra in db.scalars(select(RoleAssignment).where(RoleAssignment.person_id == emp.person_id,
                                                      RoleAssignment.revoked_at.is_(None))):
        ra.revoked_at = now
        if not ra.valid_to or ra.valid_to > ev.effective_at:
            ra.valid_to = ev.effective_at
    acc = db.scalar(select(Account).where(Account.person_id == emp.person_id))
    if acc:
        revoke_sessions(db, acc.id, "employment_terminated")
    for b in db.scalars(select(TelegramBinding).where(TelegramBinding.person_id == emp.person_id,
                                                      TelegramBinding.unbound_at.is_(None))):
        b.unbound_at = now  # TG-03: после увольнения рассылка прекращается
    task = RevocationTask(employment_event_id=ev.id, person_id=emp.person_id, status="pending", created_at=now)
    db.add(task)
    db.flush()
    devices = db.scalars(select(GateDevice).where(GateDevice.kind == "turnstile")).all()
    any_offline = False
    for d in devices:
        db.add(RevocationItem(task_id=task.id, device_id=d.id, status="pending"))
        any_offline |= not d.online
    ev.processed_at = now
    person = db.get(Person, emp.person_id)
    emit(db, "RevocationRequested", "revocation_task", task.id, personRef=_skud_ref(db, person.id),
         devices=[d.code for d in devices])
    guards = people_with_role(db, "guard") + people_with_role(db, "duty")
    notify(db, guards, "revocation", "Отключите пропуск уволенного сотрудника", f"/guard/revocations/{task.id}",
           "revocation_task", task.id, ack_required=True)
    if any_offline:
        # HR-02: шлюз недоступен — пост сразу получает предупреждение и применяет ручной контроль
        notify(db, guards, "revocation", "Шлюз СКУД недоступен: ручной контроль отозванного пропуска",
               f"/guard/revocations/{task.id}", "revocation_task", task.id, ack_required=True,
               dedupe=f"rev-offline:{task.id}")
    from .tasks import create_task
    create_task(db, None, {"title": "Отключить корпоративную учётную запись", "department": "ИТ",
                           "assigneeId": (people_with_role(db, "it") or [None])[0],
                           "dueAt": now + timedelta(hours=4), "priority": "high"})
    audit(db, None, "hr.access_revoked", "employment", emp.id)
    return task


def _skud_ref(db: Session, person_id) -> str | None:
    ref = db.scalar(select(ExternalRef).where(ExternalRef.source == "skud", ExternalRef.entity_id == person_id))
    return ref.external_id if ref else None


def mark_sent(db: Session, task: RevocationTask, device_ids=None):
    for it in db.scalars(select(RevocationItem).where(RevocationItem.task_id == task.id)):
        if it.status == "pending" and (device_ids is None or it.device_id in device_ids):
            it.status, it.sent_at = "sent", clock.now()
    _recompute(db, task)


def confirm_item(db: Session, task_id, device_id, *, by=None, method="device", at=None):
    """Подтверждение по терминалу; оператор обязан указать исполнителя и время."""
    if method == "operator" and (not by or not at):
        raise invalid("Укажите исполнителя и время подтверждения", {"by": "required", "at": "required"})
    it = db.scalar(select(RevocationItem).where(RevocationItem.task_id == task_id,
                                                RevocationItem.device_id == device_id))
    if not it:
        raise not_found()
    if it.status != "confirmed":
        it.status, it.confirmed_at, it.confirmed_by, it.method = "confirmed", parse_dt(at) or clock.now(), by, method
    task = db.get(RevocationTask, task_id)
    _recompute(db, task)
    return task


def confirm_template_removed(db: Session, actor: Actor, task_id):
    if not actor.any("guard_head", "guard"):
        raise forbidden()
    task = db.get(RevocationTask, task_id)
    if not task:
        raise not_found()
    task.template_removed_at, task.template_removed_by = clock.now(), actor.id
    audit(db, actor.id, "skud.template_removed", "revocation_task", task.id)
    _recompute(db, task)
    return task


def _recompute(db: Session, task: RevocationTask):
    items = db.scalars(select(RevocationItem).where(RevocationItem.task_id == task.id)).all()
    if items and all(i.status == "confirmed" for i in items) and task.template_removed_at:
        task.status, task.closed_at = "confirmed", task.closed_at or clock.now()
    elif any(i.status == "manual_check" for i in items):
        task.status = "manual_check"
    elif any(i.status in ("sent", "confirmed") for i in items):
        task.status = "sent"
    db.flush()


def tick(db: Session, now: datetime | None = None) -> dict:
    now = now or clock.now()
    stats = {"applied": 0, "escalated": 0}
    for ev in db.scalars(select(EmploymentEvent).where(EmploymentEvent.processed_at.is_(None),
                                                       EmploymentEvent.effective_at <= now)).all():
        apply_event(db, ev)
        stats["applied"] += 1
    limit = timedelta(seconds=get_settings().revocation_escalate_seconds)
    for task in db.scalars(select(RevocationTask).where(RevocationTask.status != "confirmed",
                                                        RevocationTask.escalated_at.is_(None),
                                                        RevocationTask.created_at <= now - limit)).all():
        task.escalated_at = now
        for it in db.scalars(select(RevocationItem).where(RevocationItem.task_id == task.id,
                                                          RevocationItem.status != "confirmed")):
            it.status = "manual_check"
        task.status = "manual_check"
        open_incident(db, "revocation_unconfirmed", f"revoc:{task.id}", "Отключение пропуска не подтверждено",
                      entity_type="revocation_task", entity_id=task.id,
                      notify_ids=people_with_role(db, "guard_head"))
        stats["escalated"] += 1
    return stats


def daily_reconciliation(db: Session) -> list[dict]:
    """Ежедневная сверка активных сотрудников и пропусков (HR-02)."""
    out = []
    refs = db.scalars(select(ExternalRef).where(ExternalRef.source == "skud", ExternalRef.ref_type == "person")).all()
    for r in refs:
        p = db.get(Person, r.entity_id)
        if not p or p.kind != "staff":
            continue
        active = db.scalar(select(Employment).where(Employment.person_id == p.id, Employment.status == "active"))
        if not active:
            task = db.scalar(select(RevocationTask).where(RevocationTask.person_id == p.id))
            if not task or task.status != "confirmed":
                out.append({"personId": str(p.id), "skudRef": r.external_id, "issue": "пропуск без действующего договора"})
    return out


def hire_again(db: Session, actor: Actor, person_id, hr_id: str, position: str):
    """Новый договор создаёт новое назначение без восстановления старых разрешений."""
    emp = Employment(person_id=person_id, hr_id=hr_id, position=position, start_at=clock.now(), status="active")
    db.add(emp)
    audit(db, actor.id, "hr.hired", "employment", hr_id)
    return emp
