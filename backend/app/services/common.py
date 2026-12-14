"""Сквозные механизмы: аудит, outbox, идемпотентность, версии записей, уведомления, инциденты."""
import hashlib
import json
import uuid
from datetime import datetime

from sqlalchemy import select, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import clock
from ..errors import ApiError, conflict, request_id_var
from ..models import (AuditEvent, Outbox, IdempotencyRecord, Notification, Incident, IncidentAction,
                      RoleAssignment, Person)


def audit(db: Session, actor_id, action: str, entity_type: str | None = None, entity_id=None, **details):
    db.add(AuditEvent(actor_id=actor_id, action=action, entity_type=entity_type,
                      entity_id=str(entity_id) if entity_id else None, request_id=request_id_var.get(),
                      details=details or None, at=clock.now()))


def emit(db: Session, topic: str, entity_type: str | None = None, entity_id=None, version: int | None = None,
         **payload):
    """Исходящее событие в той же транзакции, что и решение (ARCH-02)."""
    db.add(Outbox(event_id=uuid.uuid4(), topic=topic, entity_type=entity_type,
                  entity_id=str(entity_id) if entity_id else None, entity_version=version,
                  payload=json.loads(json.dumps(payload, default=str)), occurred_at=clock.now(),
                  available_at=clock.now()))


def check_version(obj, version: int | None):
    if version is not None and int(version) != obj.row_version:
        raise conflict()


def bump(obj):
    obj.row_version = (obj.row_version or 0) + 1


def _hash_body(body) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


def idem_lookup(db: Session, actor_key: str, key: str | None, endpoint: str, body) -> dict | None:
    """Повтор команды с тем же ключом → прежний ответ; с другим содержимым → 409 (§16)."""
    if not key:
        return None
    rec = db.scalar(select(IdempotencyRecord).where(IdempotencyRecord.actor_key == actor_key,
                                                    IdempotencyRecord.key == key))
    if not rec:
        return None
    if rec.endpoint != endpoint or rec.request_hash != _hash_body(body):
        raise conflict("idempotency_conflict")
    return {"status": rec.status_code, "body": rec.body}


def idem_store(db: Session, actor_key: str, key: str | None, endpoint: str, body, status: int, response):
    if not key:
        return
    db.add(IdempotencyRecord(actor_key=actor_key, key=key, endpoint=endpoint, request_hash=_hash_body(body),
                             status_code=status, body=json.loads(json.dumps(response, default=str))))


def notify(db: Session, person_ids, kind: str, title: str, link: str | None = None, entity_type=None,
           entity_id=None, ack_required=False, dedupe: str | None = None):
    for pid in {p for p in person_ids if p}:
        key = f"{dedupe}:{pid}" if dedupe else None
        if key and db.scalar(select(Notification.id).where(Notification.dedupe_key == key)):
            continue
        db.add(Notification(person_id=pid, kind=kind, title=title, link=link, entity_type=entity_type,
                            entity_id=str(entity_id) if entity_id else None, ack_required=ack_required,
                            dedupe_key=key, created_at=clock.now()))
    emit(db, "notification.created", entity_type, entity_id, kind=kind, title=title,
         recipients=[str(p) for p in person_ids if p])


def people_with_role(db: Session, role: str, scope_type=None, scope_id=None, at=None) -> list[uuid.UUID]:
    at = at or clock.now()
    q = select(RoleAssignment.person_id).where(
        RoleAssignment.role == role, RoleAssignment.revoked_at.is_(None), RoleAssignment.valid_from <= at,
        or_(RoleAssignment.valid_to.is_(None), RoleAssignment.valid_to > at))
    if scope_id is not None:
        q = q.where(RoleAssignment.scope_type == scope_type, RoleAssignment.scope_id == str(scope_id))
    return list(set(db.scalars(q)))


def open_incident(db: Session, kind: str, dedupe_key: str, title: str, *, student_id=None, entity_type=None,
                  entity_id=None, details=None, notify_ids=()) -> tuple[Incident, bool]:
    """Создать инцидент один раз (по ключу дедупликации). Возвращает (инцидент, создан_ли)."""
    inc = db.scalar(select(Incident).where(Incident.dedupe_key == dedupe_key))
    if inc:
        return inc, False
    inc = Incident(kind=kind, dedupe_key=dedupe_key, title=title, student_id=student_id,
                   entity_type=entity_type, entity_id=str(entity_id) if entity_id else None,
                   details=details, opened_at=clock.now())
    try:
        with db.begin_nested():
            db.add(inc)
            db.flush()
    except IntegrityError:
        return db.scalar(select(Incident).where(Incident.dedupe_key == dedupe_key)), False
    if notify_ids:
        notify(db, notify_ids, "incident", title, f"/incidents/{inc.id}", "incident", inc.id, ack_required=True,
               dedupe=f"inc:{inc.id}")
        inc.notified_at = clock.now()
        db.add(IncidentAction(incident_id=inc.id, action="notified", at=clock.now(),
                              note=f"Уведомлено получателей: {len(set(notify_ids))}"))
    emit(db, "incident.opened", "incident", inc.id, kind=kind)
    return inc, True


def incident_log(db: Session, inc: Incident, actor_id, action: str, note: str | None = None):
    db.add(IncidentAction(incident_id=inc.id, actor_id=actor_id, action=action, note=note, at=clock.now()))


def person_name(db: Session, pid) -> str:
    p = db.get(Person, pid) if pid else None
    return p.full_name if p else "—"


def parse_dt(value) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value))
        except ValueError:
            from ..errors import invalid
            raise invalid("Неверный формат даты и времени", {"datetime": str(value)[:40]})
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=clock.ALMATY)
    return dt
