"""События СКУД и ручной пост (GATE-01..03, PASS-03, DASH-04). Портал не управляет замками."""
import uuid
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import clock
from ..config import get_settings
from ..errors import not_found, invalid, forbidden
from ..models import (GateEvent, GateDevice, Checkpoint, ExternalRef, Person, Employment, Permit, Incident)
from ..security import Actor, hash_token
from .common import audit, emit, open_incident, people_with_role, notify, parse_dt
from . import permits as permits_svc
from .schedule import student_lessons, lesson_label


def device_by_key(db: Session, device_code: str, key: str) -> GateDevice:
    dev = db.scalar(select(GateDevice).where(GateDevice.code == device_code))
    if not dev or not dev.gateway_key_hash or dev.gateway_key_hash != hash_token(key):
        return None
    return dev


def resolve_subject(db: Session, subject_ref: str | None) -> uuid.UUID | None:
    if not subject_ref:
        return None
    ref = db.scalar(select(ExternalRef).where(ExternalRef.source == "skud", ExternalRef.ref_type == "person",
                                              ExternalRef.external_id == subject_ref))
    return ref.entity_id if ref else None


def ingest(db: Session, device: GateDevice, data: dict, *, source="device", actor_id=None) -> dict:
    """POST /gate/events. Повтор возвращает прежний результат; неоднозначность — задача сверки."""
    ext_id = str(data.get("eventId") or "").strip()
    if not ext_id:
        raise invalid("eventId обязателен", {"eventId": "required"})
    direction = data.get("direction")
    etype = data.get("eventType", "passed")
    if direction not in ("in", "out") or etype not in ("attempt", "granted", "passed", "denied"):
        raise invalid("Неверное направление или тип события", {"direction": "enum", "eventType": "enum"})
    occurred = parse_dt(data.get("occurredAt")) or clock.now()
    existing = db.scalar(select(GateEvent).where(GateEvent.device_id == device.id,
                                                 GateEvent.external_event_id == ext_id))
    if existing:
        return {**(existing.result or {}), "duplicate": True}
    person_id = data.get("personId") or resolve_subject(db, data.get("subjectRef"))
    ev = GateEvent(device_id=device.id, external_event_id=ext_id, subject_ref=data.get("subjectRef"),
                   person_id=person_id, direction=direction, event_type=etype, method=data.get("method", "face"),
                   occurred_at=occurred, received_at=clock.now(), source=source, recorded_by=actor_id,
                   note=data.get("note"))
    try:
        with db.begin_nested():
            db.add(ev)
            db.flush()
    except IntegrityError:
        existing = db.scalar(select(GateEvent).where(GateEvent.device_id == device.id,
                                                     GateEvent.external_event_id == ext_id))
        return {**(existing.result or {}), "duplicate": True}
    device.last_seen_at = clock.now()
    device.online = True
    cp = db.get(Checkpoint, device.checkpoint_id)
    cp.last_sync_at = clock.now()
    cp.offline_since = None
    result = _process(db, ev, device, cp)
    ev.result = result
    emit(db, "GateEventRecorded", "gate_event", ev.id, direction=direction, eventType=etype)
    return {**result, "id": str(ev.id), "duplicate": False}


def _process(db: Session, ev: GateEvent, device: GateDevice, cp: Checkpoint) -> dict:
    if ev.person_id is None:
        if ev.event_type == "passed":
            open_incident(db, "reconcile", f"gate-unknown:{ev.id}", "Проход неизвестного субъекта",
                          entity_type="gate_event", entity_id=ev.id, notify_ids=people_with_role(db, "duty"))
        return {"decision": "reconcile", "reason": "unknown_subject"}
    person = db.get(Person, ev.person_id)
    if person.kind == "staff":
        return _process_staff(db, ev, person)
    if person.kind != "student":
        return {"decision": "allow" if ev.direction == "out" else "reconcile"}
    if not cp.is_perimeter:
        return {"decision": "allow", "reason": "internal_zone"}  # переход внутри периметра (DASH-04)
    if ev.event_type == "passed":
        # Тот же физический проход, уже подтверждённый другим источником (ручной пост ↔ догруженный шлюз):
        # не считается вторым проходом (A10).
        twin = db.scalar(select(GateEvent).where(
            GateEvent.person_id == ev.person_id, GateEvent.direction == ev.direction, GateEvent.id != ev.id,
            GateEvent.event_type == "passed", GateEvent.source != ev.source,
            GateEvent.occurred_at.between(ev.occurred_at - timedelta(minutes=3), ev.occurred_at + timedelta(minutes=3))))
        if twin:
            ev.note = f"дубль прохода {twin.id}"
            return {"decision": "duplicate_passage", "twinEventId": str(twin.id)}
    if ev.event_type in ("denied",):
        return {"decision": "deny"}
    if ev.direction == "out":
        return _student_out(db, ev, person)
    return _student_in(db, ev, person)


def _student_out(db: Session, ev: GateEvent, s: Person) -> dict:
    from . import trips as trips_svc
    if trips_svc.exit_allowed(db, s.id, ev.occurred_at):
        return {"decision": "allow", "reason": "trip"}
    p = permits_svc.find_usable(db, s.id, "out", ev.occurred_at)
    if ev.event_type == "attempt":
        return {"decision": "allow" if p and p.status == "published" else "deny",
                "permitId": str(p.id) if p else None}
    if p:
        ok = permits_svc.consume_exit(db, p.id, ev.id if ev.event_type == "granted" else (p.exit_event_id or ev.id),
                                      ev.occurred_at, confirm=ev.event_type == "passed")
        if ok:
            db.refresh(p)
            if ev.event_type == "passed":
                permits_svc.on_exit(db, p)
            ev.permit_id = p.id
            return {"decision": "allow", "permitId": str(p.id)}
    if ev.event_type == "granted":
        return {"decision": "deny", "reason": "permit_used_or_missing"}
    # Выход зафиксирован без разрешения — отдельный инцидент дежурному, учителям — затронутые уроки.
    day_end = clock.at_local(clock.local(ev.occurred_at).date(), 23, 59)
    lessons = student_lessons(db, s.id, ev.occurred_at, day_end)
    inc, created = open_incident(
        db, "exit_without_permit", f"noperm:{ev.id}", f"Выход без разрешения: {s.short_name}", student_id=s.id,
        entity_type="gate_event", entity_id=ev.id, details={"lessons": [lesson_label(db, l) for l in lessons]},
        notify_ids=people_with_role(db, "duty") + permits_svc.homerooms_for(db, s.id))
    if created:
        notify(db, [l.teacher_id for l in lessons], "lesson", "Ученик вашего урока вышел из школы без разрешения",
               f"/teacher/lessons/{lessons[0].id}" if lessons else None, "incident", inc.id)
    return {"decision": "incident", "incidentId": str(inc.id)}


def _student_in(db: Session, ev: GateEvent, s: Person) -> dict:
    if ev.event_type != "passed":
        return {"decision": "allow" if s.status == "active" else "reconcile"}
    p = permits_svc.find_usable(db, s.id, "in", ev.occurred_at)
    if p:
        v = permits_svc.current(db, p)
        if v.type == "temporary_exit":
            inc = permits_svc.on_return(db, p, ev.occurred_at, ev.id)
            ev.permit_id = p.id
            return {"decision": "allow", "permitId": str(p.id), "linkedIncident": str(inc.id) if inc else None}
        if v.type == "late_entry":
            if v.valid_from - timedelta(minutes=30) <= ev.occurred_at <= v.valid_until:
                p.status = "closed"
                ev.permit_id = p.id
                return {"decision": "allow", "permitId": str(p.id)}
            inc, _ = open_incident(db, "late_entry_check", f"late:{ev.id}",
                                   f"Поздний вход вне окна: {s.short_name}", student_id=s.id,
                                   entity_type="gate_event", entity_id=ev.id, notify_ids=people_with_role(db, "duty"))
            return {"decision": "safe_zone", "incidentId": str(inc.id)}
    if s.status != "active":
        inc, _ = open_incident(db, "reconcile", f"inactive:{ev.id}", f"Вход ученика с неактивным статусом",
                               student_id=s.id, entity_type="gate_event", entity_id=ev.id,
                               notify_ids=people_with_role(db, "duty"))
        return {"decision": "safe_zone", "incidentId": str(inc.id)}
    # Вернулся без записи о выходе? Если последний проход сегодня — тоже вход, это сверка последовательности
    return {"decision": "allow"}


def _process_staff(db: Session, ev: GateEvent, person: Person) -> dict:
    active = db.scalar(select(Employment).where(Employment.person_id == person.id, Employment.status != "terminated"))
    if not active and ev.direction == "in":
        open_incident(db, "revoked_access_attempt", f"revoked:{ev.id}", "Проход по отозванному допуску",
                      entity_type="gate_event", entity_id=ev.id,
                      notify_ids=people_with_role(db, "guard_head") + people_with_role(db, "duty"))
        return {"decision": "deny", "reason": "revoked"}
    return {"decision": "allow"}


# --------------------------- Ручной пост (GATE-03) ---------------------------
def manual_device(db: Session, checkpoint_id) -> GateDevice:
    cp = db.get(Checkpoint, checkpoint_id)
    if not cp:
        raise not_found()
    dev = db.scalar(select(GateDevice).where(GateDevice.checkpoint_id == cp.id, GateDevice.kind == "manual_post"))
    if not dev:
        dev = GateDevice(code=f"post-{cp.code}", checkpoint_id=cp.id, kind="manual_post", has_pass_sensor=False)
        db.add(dev)
        db.flush()
    return dev


def record_manual(db: Session, actor: Actor, checkpoint_id, person_id, direction: str, *, source="manual",
                  occurred_at=None, note: str | None = None, client_event_id: str | None = None) -> dict:
    """Ручное подтверждение поста. Бумажные записи — с источником, временем и причиной (GATE-03)."""
    if not actor.any("guard", "duty", "guard_head"):
        raise forbidden()
    if source == "paper" and not (note or "").strip():
        raise invalid("Для записи из резервного журнала укажите причину", {"note": "required"})
    dev = manual_device(db, checkpoint_id)
    data = {"eventId": client_event_id or f"manual-{uuid.uuid4()}", "personId": person_id, "direction": direction,
            "eventType": "passed", "method": "guard", "occurredAt": occurred_at, "note": note}
    res = ingest(db, dev, data, source=source, actor_id=actor.id)
    audit(db, actor.id, "gate.manual_decision", "gate_event", res.get("id"), direction=direction, source=source)
    return res


def heartbeat(db: Session, device: GateDevice):
    device.last_seen_at = clock.now()
    device.online = True
    cp = db.get(Checkpoint, device.checkpoint_id)
    cp.last_sync_at = clock.now()
    cp.offline_since = None


def tick(db: Session, now: datetime | None = None):
    """Посты без связи дольше порога помечаются; пост предупреждается (GATE-03, DASH-04)."""
    now = now or clock.now()
    limit = timedelta(seconds=get_settings().gate_offline_seconds)
    for dev in db.scalars(select(GateDevice).where(GateDevice.kind == "turnstile")):
        if dev.online and dev.last_seen_at and now - dev.last_seen_at > limit:
            dev.online = False
            cp = db.get(Checkpoint, dev.checkpoint_id)
            if cp.offline_since is None:
                cp.offline_since = dev.last_seen_at
            notify(db, people_with_role(db, "guard") + people_with_role(db, "duty"), "gate",
                   f"Нет связи с постом {cp.name}: работайте по резервному журналу", "/guard", "checkpoint", cp.id,
                   dedupe=f"offline:{cp.id}:{cp.offline_since.isoformat()}")


def set_device_online(db: Session, device: GateDevice, online: bool):
    """Тестовый режим: имитация обрыва/восстановления связи поста."""
    cp = db.get(Checkpoint, device.checkpoint_id)
    device.online = online
    if not online:
        cp.offline_since = cp.offline_since or clock.now()
    else:
        cp.offline_since = None
        cp.last_sync_at = clock.now()
        device.last_seen_at = clock.now()
