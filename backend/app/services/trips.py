"""Съёмки и групповые выезды (TRIP-01..05)."""
from datetime import datetime, timedelta

from sqlalchemy import select, and_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import clock
from ..errors import not_found, forbidden, invalid, conflict
from ..models import (Trip, TripVersion, TripParticipant, TripConsent, TripCheck, TripLog, Person, GuardianLink)
from ..security import Actor, require_reauth, guardian_children
from .common import audit, emit, notify, people_with_role, open_incident, parse_dt, check_version, bump

MATERIAL = ("location", "depart_at", "return_at", "scenes", "script_url", "escort_id", "deputy_escort_id",
            "transport", "adult_content", "topic")
FIELDS = ("topic", "goal", "scenes", "audience", "adult_content", "script_url", "location", "transport", "schedule",
          "meeting_point", "depart_at", "return_at", "handover", "organizer_contacts", "escort_id",
          "deputy_escort_id")
STAGES = {"gathered": "На сборе", "on_site": "На площадке", "returned": "Вернулся", "handed_over": "Передан взрослому"}


def current(db: Session, trip: Trip) -> TripVersion:
    return db.scalar(select(TripVersion).where(TripVersion.trip_id == trip.id,
                                               TripVersion.version == trip.current_version))


def _clean(data: dict) -> dict:
    out = {}
    for f in FIELDS:
        camel = "".join(w.capitalize() if i else w for i, w in enumerate(f.split("_")))
        if f in data or camel in data:
            out[f] = data.get(f, data.get(camel))
    for f in ("depart_at", "return_at"):
        if f in out:
            out[f] = parse_dt(out[f])
    for f in ("escort_id", "deputy_escort_id"):
        if f in out and not out[f]:
            out[f] = None
    if out.get("adult_content") not in (None, "no", "yes", "needs_review"):
        raise invalid("Укажите наличие контента 18+", {"adultContent": "enum"})
    return out


def create(db: Session, actor: Actor, data: dict) -> Trip:
    if actor.person.kind != "student" and not actor.is_staff:
        raise forbidden()
    v = _clean(data)
    for req in ("topic", "goal", "location", "depart_at", "return_at"):
        if not v.get(req):
            raise invalid("Заполните тему, цель, место и время", {req: "required"})
    if v["return_at"] <= v["depart_at"]:
        raise invalid("Возврат должен быть позже выхода", {"returnAt": "after"})
    out_of_lessons = data.get("outsideLessons")
    if out_of_lessons and not v.get("handover"):
        raise invalid("Вне уроков укажите, откуда и кому передаётся ребёнок", {"handover": "required"})
    trip = Trip(initiator_id=actor.id, status="draft", created_at=clock.now())
    db.add(trip)
    db.flush()
    db.add(TripVersion(trip_id=trip.id, version=1, created_by=actor.id, created_at=clock.now(), **v))
    for sid in data.get("participants", []):
        db.add(TripParticipant(trip_id=trip.id, student_id=sid))
    _log(db, trip, actor.id, "created")
    return trip


def _log(db, trip, actor_id, action, note=None):
    db.add(TripLog(trip_id=trip.id, actor_id=actor_id, action=action, note=note, at=clock.now()))


def can_view(db: Session, actor: Actor, trip: Trip) -> bool:
    if actor.any("coordinator", "deputy", "nurse", "admin", "director", "duty"):
        return True
    v = current(db, trip)
    if actor.id in (trip.initiator_id, v.escort_id, v.deputy_escort_id):
        return trip.status != "closed" or actor.id == trip.initiator_id
    parts = set(db.scalars(select(TripParticipant.student_id).where(TripParticipant.trip_id == trip.id)))
    return bool(parts & actor.child_ids) or actor.id in parts


def get(db: Session, actor: Actor, trip_id) -> Trip:
    t = db.get(Trip, trip_id)
    if not t or not can_view(db, actor, t):
        raise not_found()
    return t


def new_version(db: Session, actor: Actor, trip_id, version: int | None, data: dict) -> Trip:
    """Существенное изменение создаёт новую версию; решения собираются заново (TRIP-04)."""
    trip = get(db, actor, trip_id)
    if not (actor.id == trip.initiator_id or actor.any("coordinator", "deputy")):
        raise forbidden()
    check_version(trip, version)
    cur = current(db, trip)
    changes = _clean(data)
    material = any(str(getattr(cur, f)) != str(changes[f]) for f in changes if f in MATERIAL)
    base = {f: getattr(cur, f) for f in FIELDS}
    base.update(changes)
    if trip.status == "departed":
        # После отправления: сопровождающий сообщает дежурному, школа связывается с семьями
        _log(db, trip, actor.id, "route_changed_after_departure", str({k: str(v) for k, v in changes.items()}))
        notify(db, people_with_role(db, "duty"), "trip", "Изменение маршрута выезда после отправления",
               f"/trips/{trip.id}", "trip", trip.id, ack_required=True)
        notify(db, _guardians(db, trip), "trip", "Изменение маршрута выезда: школа свяжется с вами",
               f"/trips/{trip.id}", "trip", trip.id)
        for f, val in changes.items():
            setattr(cur, f, val)
        bump(trip)
        return trip
    if not material:
        for f, val in changes.items():
            setattr(cur, f, val)
        bump(trip)
        return trip
    trip.current_version += 1
    db.add(TripVersion(trip_id=trip.id, version=trip.current_version, created_by=actor.id, created_at=clock.now(),
                       **base))
    if trip.status in ("review", "approved"):
        trip.status = "review"
    bump(trip)
    _log(db, trip, actor.id, "new_version", f"v{trip.current_version}")
    emit(db, "TripVersionCreated", "trip", trip.id, trip.current_version)
    notify(db, _guardians(db, trip), "trip", "Условия выезда изменились: нужно новое решение",
           f"/trips/{trip.id}", "trip", trip.id, dedupe=f"tripv:{trip.id}:{trip.current_version}")
    return trip


def _guardians(db: Session, trip: Trip) -> list:
    sids = list(db.scalars(select(TripParticipant.student_id).where(TripParticipant.trip_id == trip.id,
                                                                    TripParticipant.removed_at.is_(None))))
    if not sids:
        return []
    on = clock.today_local()
    return list(db.scalars(select(GuardianLink.guardian_id).where(GuardianLink.student_id.in_(sids),
                                                                  GuardianLink.verification == "verified",
                                                                  GuardianLink.valid_from <= on)))


def submit(db: Session, actor: Actor, trip_id):
    trip = get(db, actor, trip_id)
    if trip.status != "draft":
        raise conflict("invalid_state")
    trip.status = "review"
    notify(db, people_with_role(db, "coordinator"), "trip", "Выезд ожидает проверки площадки и содержания",
           f"/trips/{trip.id}", "trip", trip.id)
    _log(db, trip, actor.id, "submitted")
    return trip


def review(db: Session, actor: Actor, trip_id, version: int, step: str, ok: bool = True, note: str | None = None):
    """Шаги: coordinator (площадка и содержание), content (решение по 18+), deputy (программа и сопровождающий),
    nurse (готовность условий), order (номер и дата распоряжения)."""
    trip = get(db, actor, trip_id)
    if int(version) != trip.current_version:
        raise conflict("version_conflict", "Решение относится к устаревшей версии выезда")
    v = current(db, trip)
    if step == "coordinator":
        if not actor.has("coordinator"):
            raise forbidden()
        v.coordinator_ok_by = actor.id if ok else None
    elif step == "content":
        if not actor.any("deputy", "director"):
            raise forbidden("Решение по спорному контенту принимает уполномоченный сотрудник")
        v.content_cleared_by = actor.id if ok else None
    elif step == "deputy":
        if not actor.has("deputy"):
            raise forbidden()
        if not v.coordinator_ok_by:
            raise conflict("invalid_order", "Сначала проверка координатора")
        if v.adult_content in ("yes", "needs_review") and not v.content_cleared_by:
            raise conflict("content_blocked", "Спорный или взрослый контент блокирует утверждение")
        if not v.escort_id or not v.deputy_escort_id:
            raise invalid("Назначьте сопровождающего и его заместителя", {"escortId": "required"})
        if v.coordinator_ok_by == actor.id:
            raise forbidden("Двойное одобрение одним лицом запрещено")
        v.deputy_approved_by = actor.id if ok else None
    elif step == "nurse":
        if not actor.has("nurse"):
            raise forbidden()
        v.nurse_ready_by = actor.id
    elif step == "order":
        if not actor.any("deputy", "admin"):
            raise forbidden()
        if not v.deputy_approved_by:
            raise conflict("invalid_order", "Распоряжение оформляется после утверждения завучем")
        if not note:
            raise invalid("Укажите номер распоряжения", {"orderNumber": "required"})
        v.order_number, v.order_date = note, clock.today_local()
        trip.status = "approved"
        notify(db, _guardians(db, trip), "trip", "Выезд утверждён: ознакомьтесь с программой и дайте решение",
               f"/trips/{trip.id}", "trip", trip.id, dedupe=f"trip-order:{trip.id}:{trip.current_version}")
        emit(db, "TripApproved", "trip", trip.id, trip.current_version)
    else:
        raise invalid("Неизвестный шаг", {"step": "enum"})
    bump(trip)
    _log(db, trip, actor.id, f"review.{step}", note)
    audit(db, actor.id, f"trip.review.{step}", "trip", trip.id, version=trip.current_version)
    return trip


def set_participant_ready(db: Session, actor: Actor, participant_id, ready: bool = True):
    if not actor.has("nurse"):
        raise forbidden()
    p = db.get(TripParticipant, participant_id)
    if not p:
        raise not_found()
    p.nurse_ready = ready
    return p


def consent(db: Session, actor: Actor, trip_id, data: dict) -> TripConsent:
    """POST /trips/{id}/consents: действующая опека, повторная аутентификация, текст версии (§16, TRIP-03)."""
    trip = db.get(Trip, trip_id)
    if not trip:
        raise not_found()
    part = db.get(TripParticipant, data.get("participantId"))
    if not part or part.trip_id != trip.id or part.student_id not in actor.child_ids:
        raise not_found()
    require_reauth(actor)
    if int(data.get("tripVersion", -1)) != trip.current_version:
        raise conflict("version_conflict", "Программа выезда изменилась, ознакомьтесь с новой версией")
    decision, purpose = data.get("decision"), data.get("purpose", "participation")
    if decision not in ("granted", "declined", "revoked") or purpose not in ("participation", "image"):
        raise invalid("Неверное решение", {"decision": "enum", "purpose": "enum"})
    if trip.status in ("returned", "closed", "cancelled"):
        raise conflict("invalid_state")
    if trip.status == "departed" and decision == "revoked":
        raise conflict("invalid_state", "После выхода отзыв обрабатывает дежурный")
    v = current(db, trip)
    text = (f"Выезд «{v.topic}», версия {v.version}: {v.location}, {clock.local(v.depart_at):%d.%m.%Y %H:%M}–"
            f"{clock.local(v.return_at):%H:%M}. Распоряжение № {v.order_number or '—'}. Цель: {v.goal}.")
    c = db.scalar(select(TripConsent).where(TripConsent.participant_id == part.id,
                                            TripConsent.trip_version == trip.current_version,
                                            TripConsent.purpose == purpose, TripConsent.guardian_id == actor.id))
    if c:
        c.decision, c.at, c.accepted_text, c.reauth_at = decision, clock.now(), text, actor.session.reauth_at
    else:
        c = TripConsent(participant_id=part.id, trip_version=trip.current_version, purpose=purpose,
                        guardian_id=actor.id, decision=decision, accepted_text=text, at=clock.now(),
                        reauth_at=actor.session.reauth_at)
        db.add(c)
    db.flush()
    audit(db, actor.id, f"trip.consent.{decision}", "trip", trip.id, purpose=purpose, version=trip.current_version)
    emit(db, "TripConsentRecorded", "trip", trip.id, trip.current_version, purpose=purpose, decision=decision)
    return c


def consent_state(db: Session, trip: Trip, part: TripParticipant, purpose="participation") -> str:
    rows = db.scalars(select(TripConsent).where(TripConsent.participant_id == part.id,
                                                TripConsent.trip_version == trip.current_version,
                                                TripConsent.purpose == purpose)
                      .order_by(TripConsent.at.desc())).all()
    if not rows:
        return "none"
    if any(r.decision in ("declined", "revoked") for r in rows):
        return "declined" if any(r.decision == "declined" for r in rows) else "revoked"
    return "granted"


def eligible(db: Session, trip: Trip) -> list[TripParticipant]:
    """На пропуск попадают только ученики с действующим согласием на эту версию, разрешением школы
    и назначенным сопровождающим (TRIP-03)."""
    v = current(db, trip)
    if trip.status not in ("approved", "departed", "returned") or not v.escort_id or not v.order_number:
        return []
    parts = db.scalars(select(TripParticipant).where(TripParticipant.trip_id == trip.id,
                                                     TripParticipant.removed_at.is_(None))).all()
    return [p for p in parts if consent_state(db, trip, p) == "granted"]


def exit_allowed(db: Session, student_id, at: datetime) -> bool:
    rows = db.execute(select(Trip, TripParticipant).join(TripParticipant, TripParticipant.trip_id == Trip.id)
                      .where(TripParticipant.student_id == student_id, Trip.status.in_(["approved", "departed"]))).all()
    for trip, part in rows:
        v = current(db, trip)
        if v.depart_at - timedelta(hours=1) <= at <= v.return_at and part in eligible(db, trip):
            return True
    return False


def is_escort(db: Session, actor: Actor, trip: Trip) -> bool:
    v = current(db, trip)
    return actor.id in (v.escort_id, v.deputy_escort_id) and trip.status in ("approved", "departed", "returned")


def depart(db: Session, actor: Actor, trip_id):
    trip = get(db, actor, trip_id)
    if not is_escort(db, actor, trip):
        raise forbidden()
    if trip.status != "approved":
        raise conflict("invalid_state")
    trip.status, trip.departed_at = "departed", clock.now()
    _log(db, trip, actor.id, "departed")
    return trip


def check(db: Session, actor: Actor, trip_id, participant_id, stage: str, note: str | None = None):
    """Отметка по одному участнику не закрывает весь выезд (TRIP-05)."""
    trip = get(db, actor, trip_id)
    if not is_escort(db, actor, trip) and not actor.has("duty"):
        raise forbidden()
    if stage not in STAGES:
        raise invalid("Неизвестный этап", {"stage": "enum"})
    part = db.get(TripParticipant, participant_id)
    if not part or part.trip_id != trip.id or part not in eligible(db, trip):
        raise not_found()
    try:
        with db.begin_nested():
            db.add(TripCheck(participant_id=part.id, stage=stage, by_id=actor.id, note=note, at=clock.now()))
            db.flush()
    except IntegrityError:
        pass
    if stage in ("returned", "handed_over"):
        from ..models import Incident
        inc = db.scalar(select(Incident).where(Incident.dedupe_key == f"trip-return:{trip.id}:{part.id}"))
        if inc and inc.status != "closed":
            from .common import incident_log
            incident_log(db, inc, actor.id, "linked", f"Отметка сопровождающего: {STAGES[stage]}")
    return part


def roster(db: Session, trip: Trip) -> dict:
    """«Запланированы / вышли / вернулись / переданы / требуют проверки» поимённо."""
    v = current(db, trip)
    all_parts = db.scalars(select(TripParticipant).where(TripParticipant.trip_id == trip.id)).all()
    elig = {p.id for p in eligible(db, trip)}
    now = clock.now()
    rows, counts = [], {"planned": 0, "out": 0, "returned": 0, "handed_over": 0, "needs_check": 0, "not_eligible": 0}
    for p in all_parts:
        s = db.get(Person, p.student_id)
        checks = {c.stage: c for c in db.scalars(select(TripCheck).where(TripCheck.participant_id == p.id))}
        cstate = consent_state(db, trip, p)
        if p.id not in elig:
            state = "not_eligible"
        elif "handed_over" in checks:
            state = "handed_over"
        elif "returned" in checks:
            state = "returned"
        elif trip.status == "departed" and now > v.return_at:
            state = "needs_check"
        elif checks:
            state = "out"
        else:
            state = "planned"
        counts[state] += 1
        rows.append({"participantId": str(p.id), "studentId": str(s.id), "name": s.full_name, "state": state,
                     "consent": cstate, "image": consent_state(db, trip, p, "image"),
                     "checks": {k: c.at for k, c in checks.items()}, "nurseReady": p.nurse_ready})
    return {"rows": rows, "counts": counts}


def tick(db: Session, now: datetime | None = None) -> int:
    """Невозврат обрабатывается по PASS-03: один инцидент на человека."""
    now = now or clock.now()
    n = 0
    for trip in db.scalars(select(Trip).where(Trip.status == "departed")).all():
        v = current(db, trip)
        if now <= v.return_at:
            continue
        for row in roster(db, trip)["rows"]:
            if row["state"] == "needs_check":
                s = db.get(Person, row["studentId"])
                _, created = open_incident(db, "trip_return_overdue", f"trip-return:{trip.id}:{row['participantId']}",
                                           f"Возврат с выезда не подтверждён: {s.short_name}", student_id=s.id,
                                           entity_type="trip", entity_id=trip.id,
                                           notify_ids=people_with_role(db, "duty") + [v.escort_id])
                n += int(created)
    return n


def close(db: Session, actor: Actor, trip_id):
    trip = get(db, actor, trip_id)
    if not (is_escort(db, actor, trip) or actor.any("deputy", "duty")):
        raise forbidden()
    if roster(db, trip)["counts"]["needs_check"] or any(
            r["state"] in ("out",) for r in roster(db, trip)["rows"]):
        raise conflict("open_participants", "Не все участники отмечены как вернувшиеся или переданные")
    trip.status, trip.closed_at = "closed", clock.now()  # доступ сопровождающего заканчивается (CARE-04)
    _log(db, trip, actor.id, "closed")
    return trip


def list_for(db: Session, actor: Actor) -> list[Trip]:
    trips = db.scalars(select(Trip).order_by(Trip.created_at.desc()).limit(200)).all()
    return [t for t in trips if can_view(db, actor, t)]
