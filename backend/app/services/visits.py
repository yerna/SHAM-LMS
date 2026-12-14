"""Аренда павильона, списки гостей и визиты (VIS-01..03, CAL-03)."""
from datetime import datetime, timedelta

from psycopg.types.range import Range
from sqlalchemy import select, and_, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import clock
from ..errors import not_found, forbidden, invalid, conflict
from ..models import (Booking, Venue, GuestListVersion, GuestEntry, Visit, Person, Checkpoint)
from ..security import Actor
from .common import audit, emit, notify, people_with_role, open_incident, parse_dt, check_version, bump
from .tasks import create_task

BOOKING_STATUS = {"draft": "Черновик", "pending": "На согласовании", "approved": "Утверждена",
                  "suspended": "Приостановлена до сверки", "cancelled": "Отменена"}


def _span(b: Booking):
    b.span = Range(b.setup_from, b.teardown_to, "[)")


def overlapping(db: Session, venue_id, start, end, exclude_id=None) -> list[Booking]:
    q = select(Booking).where(Booking.venue_id == venue_id, Booking.status.in_(["approved", "pending"]),
                              Booking.setup_from < end, Booking.teardown_to > start)
    if exclude_id:
        q = q.where(Booking.id != exclude_id)
    return list(db.scalars(q))


def create_booking(db: Session, actor: Actor | None, data: dict, source="portal") -> Booking:
    if actor and not actor.any("pavilion", "admin", "coordinator", "teacher", "mentor", "deputy"):
        raise forbidden()
    venue = db.get(Venue, data.get("venueId"))
    if not venue:
        raise invalid("Укажите площадку", {"venueId": "required"})
    ev_from, ev_to = parse_dt(data.get("eventFrom")), parse_dt(data.get("eventTo"))
    if not ev_from or not ev_to or ev_to <= ev_from:
        raise invalid("Укажите интервал мероприятия", {"eventTo": "after"})
    setup = parse_dt(data.get("setupFrom")) or ev_from
    teardown = parse_dt(data.get("teardownTo")) or ev_to
    if setup > ev_from or teardown < ev_to:
        raise invalid("Монтаж до начала, демонтаж после окончания", {"setupFrom": "order"})
    b = Booking(venue_id=venue.id, title=data.get("title") or "Мероприятие", kind=data.get("kind", "internal"),
                organizer_id=data.get("organizerId") or (actor.id if actor else None),
                organization=data.get("organization"), basis=data.get("basis"), setup_from=setup, event_from=ev_from,
                event_to=ev_to, teardown_to=teardown, entrance=data.get("entrance") or venue.entrance,
                route=data.get("route"), students_present=bool(data.get("studentsPresent")),
                crosses_child_zone=bool(data.get("crossesChildZone", venue.child_zone_route)),
                escort_arranged=bool(data.get("escortArranged")), host_staff_id=data.get("hostStaffId"),
                guest_list_deadline=parse_dt(data.get("guestListDeadline")) or ev_from - timedelta(days=1),
                status="draft", source=source, series_id=data.get("seriesId"), created_at=clock.now())
    _span(b)
    db.add(b)
    db.flush()
    return b


def submit(db: Session, actor: Actor, booking_id):
    b = _get(db, actor, booking_id)
    if b.status not in ("draft",):
        raise conflict("invalid_state")
    clash = overlapping(db, b.venue_id, b.setup_from, b.teardown_to, b.id)
    if clash:
        raise conflict("booking_overlap", "Интервал пересекается с бронью: " +
                       ", ".join(f"{x.neutral_title} {clock.local(x.setup_from):%d.%m %H:%M}" for x in clash))
    b.status = "pending"
    try:
        with db.begin_nested():
            db.flush()
    except IntegrityError:
        raise conflict("booking_overlap", "Интервал пересекается с другой бронью площадки")
    notify(db, people_with_role(db, "pavilion"), "booking", "Бронь павильона ожидает утверждения",
           f"/bookings/{b.id}", "booking", b.id)
    return b


def _get(db, actor, booking_id) -> Booking:
    b = db.get(Booking, booking_id)
    if not b:
        raise not_found()
    if actor and not (actor.any("pavilion", "admin", "deputy", "guard", "duty", "coordinator") or
                      actor.id in (b.organizer_id, b.host_staff_id)):
        raise not_found()
    return b


def approve(db: Session, actor: Actor, booking_id, version: int | None = None):
    """Уполномоченный сотрудник утверждает бронь. Маршрут через детскую зону — сопровождение (VIS-01)."""
    if not actor.any("pavilion", "deputy", "admin"):
        raise forbidden()
    b = _get(db, actor, booking_id)
    check_version(b, version)
    if b.status not in ("pending", "suspended", "draft"):
        raise conflict("invalid_state")
    if b.crosses_child_zone and not b.escort_arranged:
        raise conflict("route_child_zone", "Маршрут пересекает детскую зону: согласуйте сопровождение или другой маршрут")
    if not b.host_staff_id:
        raise invalid("Назначьте встречающего сотрудника", {"hostStaffId": "required"})
    if overlapping(db, b.venue_id, b.setup_from, b.teardown_to, b.id):
        raise conflict("booking_overlap", "Интервал пересекается с другой бронью площадки")
    b.status, b.approved_by = "approved", actor.id
    bump(b)
    try:
        with db.begin_nested():
            db.flush()
    except IntegrityError:
        raise conflict("booking_overlap", "Интервал пересекается с другой бронью площадки")
    from .calendar import mark_local_change
    mark_local_change(db, "booking", b.id)
    emit(db, "BookingApproved", "booking", b.id, b.row_version)
    audit(db, actor.id, "booking.approved", "booking", b.id)
    return b


def cancel(db: Session, actor: Actor | None, booking_id, reason: str = ""):
    """Отмена снимает будущие допуски; по уже вошедшим охрана сверяет фактический выход (VIS-03)."""
    b = db.get(Booking, booking_id) if actor is None else _get(db, actor, booking_id)
    b.status = "cancelled"
    bump(b)
    inside = db.scalars(select(Visit).where(Visit.booking_id == b.id, Visit.status == "inside")).all()
    if inside:
        notify(db, people_with_role(db, "guard"), "booking", "Аренда отменена: сверьте выход вошедших гостей",
               f"/guard/visits?booking={b.id}", "booking", b.id)
    for v in db.scalars(select(Visit).where(Visit.booking_id == b.id, Visit.status == "waiting")):
        v.status = "rejected"
    from .calendar import mark_local_change
    mark_local_change(db, "booking", b.id)
    emit(db, "BookingCancelled", "booking", b.id, b.row_version)
    return b


def current_list(db: Session, booking_id, approved_only=False) -> GuestListVersion | None:
    q = select(GuestListVersion).where(GuestListVersion.booking_id == booking_id)
    if approved_only:
        q = q.where(GuestListVersion.approved_at.is_not(None))
    return db.scalar(q.order_by(GuestListVersion.version.desc()).limit(1))


def submit_guest_list(db: Session, actor: Actor, booking_id, guests: list[dict], ready: bool = True):
    """POST /bookings/{id}/guest-lists — новая версия списка (VIS-02, §21)."""
    b = _get(db, actor, booking_id)
    if actor.id not in (b.organizer_id, b.host_staff_id) and not actor.any("pavilion", "admin"):
        raise forbidden()
    if b.status == "cancelled":
        raise conflict("invalid_state")
    prev = current_list(db, b.id, approved_only=True)
    prev_names = set()
    if prev:
        prev_names = {e.full_name.strip().lower() for e in db.scalars(
            select(GuestEntry).where(GuestEntry.list_version_id == prev.id, GuestEntry.approved.is_(True)))}
    last = db.scalar(select(func.max(GuestListVersion.version)).where(GuestListVersion.booking_id == b.id)) or 0
    late = bool(b.guest_list_deadline and clock.now() > b.guest_list_deadline)
    v = GuestListVersion(booking_id=b.id, version=last + 1, ready=ready, submitted_by=actor.id,
                         submitted_at=clock.now(), late=late)
    db.add(v)
    db.flush()
    for g in guests:
        if not g.get("fullName"):
            raise invalid("ФИО каждого гостя обязательно", {"fullName": "required"})
        # Замена или добавление человека после утверждения требует адресного одобрения
        is_new = bool(prev) and g["fullName"].strip().lower() not in prev_names
        db.add(GuestEntry(list_version_id=v.id, full_name=g["fullName"].strip(), organization=g.get("organization"),
                          window_from=parse_dt(g.get("windowFrom")) or b.setup_from,
                          window_to=parse_dt(g.get("windowTo")) or b.teardown_to,
                          host_id=g.get("hostId") or b.host_staff_id, approved=not is_new))
    if prev:
        v.approved_at, v.approved_by = clock.now(), prev.approved_by  # прежние гости остаются утверждёнными
    if late:
        create_task(db, actor.id, {"title": f"Список гостей подан после срока (бронь {str(b.id)[:8]})",
                                   "assigneeId": b.organizer_id, "dueAt": b.event_from, "priority": "high",
                                   "entityType": "booking", "entityId": b.id})
    notify(db, people_with_role(db, "pavilion"), "booking", "Новая версия списка гостей", f"/bookings/{b.id}",
           "booking", b.id)
    return v


def approve_list(db: Session, actor: Actor, list_id):
    if not actor.any("pavilion", "deputy", "admin"):
        raise forbidden()
    v = db.get(GuestListVersion, list_id)
    if not v:
        raise not_found()
    v.approved_at, v.approved_by = clock.now(), actor.id
    for e in db.scalars(select(GuestEntry).where(GuestEntry.list_version_id == v.id)):
        e.approved = True
    audit(db, actor.id, "guest_list.approved", "guest_list", v.id)
    return v


def approve_entry(db: Session, actor: Actor, entry_id):
    if not actor.any("pavilion", "deputy", "admin"):
        raise forbidden()
    e = db.get(GuestEntry, entry_id)
    if not e:
        raise not_found()
    e.approved = True
    return e


def day_plan(db: Session, day=None) -> list[dict]:
    """План дня для охраны: брони, изменения и отмены, ожидаемые гости (VIS-02)."""
    day = day or clock.today_local()
    start, end = clock.at_local(day, 0), clock.at_local(day, 23, 59)
    out = []
    for b in db.scalars(select(Booking).where(Booking.setup_from <= end, Booking.teardown_to >= start,
                                              Booking.status.in_(["approved", "suspended", "cancelled"]))
                        .order_by(Booking.setup_from)):
        lst = current_list(db, b.id, approved_only=True)
        entries = db.scalars(select(GuestEntry).where(GuestEntry.list_version_id == lst.id)).all() if lst else []
        visits = db.scalars(select(Visit).where(Visit.booking_id == b.id)).all()
        out.append({"booking": b, "venue": db.get(Venue, b.venue_id), "list": lst, "entries": entries,
                    "visits": visits, "host": db.get(Person, b.host_staff_id) if b.host_staff_id else None})
    return out


def check_in(db: Session, actor: Actor, booking_id, *, entry_id=None, full_name=None, checkpoint_id=None,
             pass_number=None, list_version: int | None = None) -> Visit:
    """POST /visits/check-in: пост, версия, зона, время и полномочия (§21)."""
    if not actor.any("guard", "duty"):
        raise forbidden()
    b = db.get(Booking, booking_id)
    if not b:
        raise not_found()
    now = clock.now()
    entry = db.get(GuestEntry, entry_id) if entry_id else None
    lst = current_list(db, b.id, approved_only=True)
    if entry and (not lst or entry.list_version_id != lst.id):
        raise conflict("list_version", "Запись относится к устаревшей версии списка")
    if list_version is not None and lst and lst.version != int(list_version):
        raise conflict("list_version", "Список гостей обновился: обновите экран")
    if checkpoint_id:
        cp = db.get(Checkpoint, checkpoint_id)
        venue = db.get(Venue, b.venue_id)
        if cp and cp.zone != venue.zone and cp.zone != "main":
            raise forbidden("Пост не обслуживает зону площадки")
    name = entry.full_name if entry else (full_name or "").strip()
    if not name:
        raise invalid("Укажите гостя", {"fullName": "required"})
    if entry:
        if db.scalar(select(Visit).where(Visit.guest_entry_id == entry.id, Visit.status == "inside")):
            raise conflict("already_inside", "Гость уже на территории")
        ok = (b.status == "approved" and entry.approved and entry.window_from - timedelta(minutes=30) <= now
              <= entry.window_to)
    else:
        ok = False
    v = Visit(booking_id=b.id, guest_entry_id=entry.id if entry else None, full_name=name,
              checkpoint_id=checkpoint_id, created_at=now, list_version=lst.version if lst else None)
    if ok:
        v.status, v.checkin_at, v.checkin_by, v.pass_number = "inside", now, actor.id, pass_number
    else:
        # Гость вне списка / вне окна / бронь приостановлена — ожидает решения у поста
        v.status = "waiting"
    db.add(v)
    db.flush()
    if v.status == "waiting":
        reason = ("бронь приостановлена до сверки" if b.status == "suspended" else
                  "нет в утверждённом списке" if not entry or not entry.approved else "вне окна визита")
        open_incident(db, "guest_waiting", f"guest:{v.id}", "Гость ожидает решения у поста",
                      entity_type="visit", entity_id=v.id, details={"reason": reason},
                      notify_ids=people_with_role(db, "pavilion") + [b.host_staff_id])
    audit(db, actor.id, f"visit.{v.status}", "visit", v.id)
    return v


def decide_waiting(db: Session, actor: Actor, visit_id, approve_: bool):
    v = db.get(Visit, visit_id)
    if not v or v.status != "waiting":
        raise not_found()
    b = db.get(Booking, v.booking_id)
    if not (actor.any("pavilion", "deputy", "admin") or actor.id == b.host_staff_id):
        raise forbidden()
    v.decided_by = actor.id
    if approve_:
        v.status, v.checkin_at = "inside", clock.now()
    else:
        v.status = "rejected"
    return v


def check_out(db: Session, actor: Actor, visit_id, pass_returned: bool = True):
    if not actor.any("guard", "duty"):
        raise forbidden()
    v = db.get(Visit, visit_id)
    if not v or v.status not in ("inside", "overdue"):
        raise not_found()
    v.status, v.checkout_at, v.checkout_by, v.pass_returned = "left", clock.now(), actor.id, pass_returned
    from ..models import Incident
    inc = db.scalar(select(Incident).where(Incident.dedupe_key == f"visit-overdue:{v.id}"))
    if inc and inc.status != "closed":
        from .common import incident_log
        incident_log(db, inc, actor.id, "linked", "Гость вышел")
    return v


def tick(db: Session, now: datetime | None = None) -> int:
    """В конце окна незакрытый визит передаётся дежурному (VIS-03)."""
    now = now or clock.now()
    n = 0
    for v in db.scalars(select(Visit).where(Visit.status == "inside")).all():
        entry = db.get(GuestEntry, v.guest_entry_id) if v.guest_entry_id else None
        b = db.get(Booking, v.booking_id)
        end = entry.window_to if entry else b.teardown_to
        if now > end:
            v.status = "overdue"
            open_incident(db, "unclosed_visit", f"visit-overdue:{v.id}", "Незакрытый визит гостя после окна",
                          entity_type="visit", entity_id=v.id, notify_ids=people_with_role(db, "duty"))
            n += 1
    return n
