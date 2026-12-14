"""Инциденты поста: личное подтверждение получения, эскалация, журнал попыток связи (PASS-03)."""
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import clock
from ..config import get_settings
from ..errors import not_found, forbidden, invalid, conflict
from ..models import Incident, IncidentAction, Notification
from ..security import Actor
from .common import notify, people_with_role, incident_log, audit
from .permits import homerooms_for

KINDS = {"return_not_confirmed": "Возврат не подтверждён", "exit_without_permit": "Выход без разрешения",
         "late_entry_check": "Поздний вход: проверка", "unclosed_visit": "Незакрытый визит",
         "guest_waiting": "Гость ожидает решения", "revocation_unconfirmed": "Отключение не подтверждено",
         "reconcile": "Сверка", "trip_return_overdue": "Невозврат с выезда",
         "revoked_access_attempt": "Проход по отозванному допуску"}
STAFF = ("duty", "guard", "guard_head", "deputy", "homeroom", "admin", "director", "pavilion")


def visible(db: Session, actor: Actor, inc: Incident) -> bool:
    if actor.any("duty", "guard", "guard_head", "deputy", "admin", "director"):
        return True
    if actor.has("pavilion") and inc.kind in ("guest_waiting", "unclosed_visit"):
        return True
    if inc.student_id and actor.id in homerooms_for(db, inc.student_id):
        return True
    return bool(db.scalar(select(Notification.id).where(Notification.person_id == actor.id,
                                                        Notification.entity_id == str(inc.id))))


def get(db: Session, actor: Actor, inc_id) -> Incident:
    inc = db.get(Incident, inc_id)
    if not inc or not visible(db, actor, inc):
        raise not_found()
    return inc


def acknowledge(db: Session, actor: Actor, inc_id):
    """Личное подтверждение получения (PASS-03)."""
    inc = get(db, actor, inc_id)
    if inc.status == "closed":
        return inc
    if not inc.acked_at:
        inc.acked_at, inc.acked_by = clock.now(), actor.id
        inc.assigned_to = inc.assigned_to or actor.id
        if inc.status == "open":
            inc.status = "acknowledged"
    for n in db.scalars(select(Notification).where(Notification.person_id == actor.id,
                                                   Notification.entity_id == str(inc.id))):
        n.acked_at = n.read_at = clock.now()
    incident_log(db, inc, actor.id, "ack")
    return inc


def add_action(db: Session, actor: Actor, inc_id, action: str, note: str):
    inc = get(db, actor, inc_id)
    if action not in ("contact_attempt", "note"):
        raise invalid("Неизвестное действие", {"action": "enum"})
    if not (note or "").strip():
        raise invalid("Опишите результат", {"note": "required"})
    incident_log(db, inc, actor.id, action, note.strip())
    return inc


def close(db: Session, actor: Actor, inc_id, basis: str):
    """Дежурный закрывает проверку с основанием."""
    inc = get(db, actor, inc_id)
    if not actor.any("duty", "guard_head", "deputy", "pavilion", "admin"):
        raise forbidden()
    if not (basis or "").strip():
        raise invalid("Укажите основание закрытия", {"basis": "required"})
    if inc.status == "closed":
        raise conflict("invalid_state", "Инцидент уже закрыт")
    inc.status, inc.closed_at, inc.closed_by, inc.closure_basis = "closed", clock.now(), actor.id, basis.strip()
    incident_log(db, inc, actor.id, "closed", basis.strip())
    audit(db, actor.id, "incident.closed", "incident", inc.id, kind=inc.kind)
    return inc


def tick(db: Session, now: datetime | None = None) -> int:
    """Никто не принял инцидент за проектные 5 минут → передать завучу."""
    now = now or clock.now()
    limit = timedelta(seconds=get_settings().incident_escalate_seconds)
    n = 0
    for inc in db.scalars(select(Incident).where(Incident.status == "open", Incident.acked_at.is_(None),
                                                 Incident.escalated_at.is_(None),
                                                 Incident.opened_at <= now - limit)).all():
        if inc.kind in ("reconcile",):
            continue
        inc.status, inc.escalated_at = "escalated", now
        deputies = people_with_role(db, "deputy")
        notify(db, deputies, "incident", f"Эскалация: {inc.title}", f"/incidents/{inc.id}", "incident", inc.id,
               ack_required=True, dedupe=f"esc:{inc.id}")
        incident_log(db, inc, None, "escalated", "Передано завучу: нет подтверждения получения")
        n += 1
    return n


def list_open(db: Session, actor: Actor, include_closed=False) -> list[Incident]:
    q = select(Incident).order_by(Incident.opened_at.desc())
    if not include_closed:
        q = q.where(Incident.status != "closed")
    return [i for i in db.scalars(q.limit(300)) if visible(db, actor, i)]


def actions(db: Session, inc_id) -> list[IncidentAction]:
    return db.scalars(select(IncidentAction).where(IncidentAction.incident_id == inc_id)
                      .order_by(IncidentAction.at)).all()
