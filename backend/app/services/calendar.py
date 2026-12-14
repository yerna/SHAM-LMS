"""Синхронизация с Google Calendar и ICS (CAL-01..03). Таймеры платформы работают независимо от Google."""
from datetime import datetime, date, timedelta

from icalendar import Calendar
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import clock
from ..config import get_settings
from ..errors import invalid, not_found, forbidden
from ..adapters.google_calendar import get_adapter, CalendarUnavailable
from ..models import (CalendarSource, CalendarLink, CalendarDeadline, Booking, MentorEvent, Venue, Person, Account)
from ..security import Actor
from .common import notify, people_with_role, audit, emit


def _dt(v: dict | None):
    if not v:
        return None, False
    if v.get("dateTime"):
        d = datetime.fromisoformat(v["dateTime"].replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=clock.ALMATY)
        return d, False
    if v.get("date"):
        return date.fromisoformat(v["date"]), True
    return None, False


def mark_local_change(db: Session, entity_type: str, entity_id):
    for l in db.scalars(select(CalendarLink).where(CalendarLink.entity_type == entity_type,
                                                   CalendarLink.entity_id == entity_id)):
        l.local_version += 1


def _instance_key(e: dict) -> str:
    return (e.get("originalStartTime") or {}).get("dateTime") or (e.get("originalStartTime") or {}).get("date") or ""


def _set_error(db: Session, src: CalendarSource, err: str):
    src.status, src.last_error_at, src.last_error = "unavailable", clock.now(), err[:300]
    notify(db, people_with_role(db, "admin") + people_with_role(db, "pavilion"), "calendar",
           f"Google Calendar недоступен. Последняя успешная синхронизация: "
           f"{clock.local(src.last_success_at):%d.%m %H:%M}" if src.last_success_at else "Google Calendar недоступен",
           "/admin/calendars", "calendar_source", src.id, dedupe=f"cal-down:{src.id}:{(src.last_success_at or clock.now()).isoformat()}")


def _set_ok(db: Session, src: CalendarSource):
    was_down = src.status == "unavailable"
    src.status, src.last_success_at, src.last_error = "ok", clock.now(), None
    if was_down:
        # уведомление о сбое снимается после сверки (A07)
        from ..models import Notification
        for n in db.scalars(select(Notification).where(Notification.kind == "calendar",
                                                       Notification.entity_id == str(src.id),
                                                       Notification.acked_at.is_(None))):
            n.acked_at = n.read_at = clock.now()


def sync(db: Session, src: CalendarSource) -> dict:
    """Входящая инкрементальная синхронизация, затем исходящая публикация утверждённых записей."""
    stats = {"created": 0, "updated": 0, "cancelled": 0, "conflicts": 0, "published": 0}
    adapter = get_adapter(db)
    try:
        events, token = adapter.list_changes(src.external_calendar_id, src.sync_token)
        for e in events:
            r = apply_inbound(db, src, e)
            stats[r] = stats.get(r, 0) + 1
        src.sync_token = token
        stats["published"] = publish_outbound(db, src, adapter)
        _set_ok(db, src)
    except CalendarUnavailable as ex:
        _set_error(db, src, str(ex))
        stats["error"] = str(ex)
    return stats


def apply_inbound(db: Session, src: CalendarSource, e: dict, purpose: str | None = None) -> str:
    """Входящее событие → черновик/обновление. Уникальность: календарь + внешний ID + экземпляр."""
    purpose = purpose or src.purpose
    ext_id = e.get("recurringEventId") or e["id"]
    inst = _instance_key(e)
    link = db.scalar(select(CalendarLink).where(CalendarLink.calendar_id == src.id, CalendarLink.external_id == ext_id,
                                                CalendarLink.instance_key == inst))
    if not link and e.get("recurringEventId") is None:
        link = db.scalar(select(CalendarLink).where(CalendarLink.calendar_id == src.id,
                                                    CalendarLink.external_id == e["id"]))
    cancelled = e.get("status") == "cancelled"
    start, all_day = _dt(e.get("start"))
    end, _ = _dt(e.get("end"))
    if link and link.external_updated and e.get("updated") and e["updated"] == link.external_updated:
        return "skipped"  # без изменений или наше собственное эхо
    if not link:
        if cancelled:
            return "skipped"
        entity_type, entity_id = _create_draft(db, src, e, purpose, start, end, all_day)
        db.add(CalendarLink(calendar_id=src.id, external_id=ext_id, instance_key=inst, entity_type=entity_type,
                            entity_id=entity_id, direction="inbound", external_updated=e.get("updated"),
                            local_version=1, synced_local_version=1, last_synced_at=clock.now()))
        db.flush()
        return "created"
    # Изменили одновременно в двух системах → конфликт владельцу без скрытой перезаписи
    if link.local_version > link.synced_local_version and link.external_updated != e.get("updated") and not cancelled:
        link.status = "conflict"
        link.conflict = {"external": {"start": str(start), "end": str(end), "summary": e.get("summary")},
                         "at": clock.now().isoformat()}
        owner = _owner(db, link)
        notify(db, [owner] if owner else people_with_role(db, "admin"), "calendar",
               "Конфликт изменений с Google Calendar", "/admin/calendars", "calendar_link", link.id)
        return "conflicts"
    link.external_updated = e.get("updated")
    link.last_synced_at = clock.now()
    if link.entity_type == "booking":
        _update_booking(db, link, start, end, cancelled)
    elif link.entity_type == "deadline":
        d = db.get(CalendarDeadline, link.entity_id)
        hist = (d.history or []) + [{"at": clock.now().isoformat(), "due": str(d.due_at or d.due_date),
                                     "status": d.status}]
        d.history = hist
        if cancelled:
            d.status = "cancelled"  # отмена снимает будущий срок и оставляет историю
        elif all_day:
            d.all_day, d.due_date, d.due_at = True, start, None
        else:
            d.all_day, d.due_at, d.due_date = False, start, None
    elif link.entity_type == "event":
        ev = db.get(MentorEvent, link.entity_id)
        if cancelled:
            ev.status = "cancelled"
        elif start and not all_day:
            ev.starts_at = start
    if cancelled:
        link.status = "cancelled"
        return "cancelled"
    link.status = "active"
    return "updated"


def _owner(db, link):
    if link.entity_type == "booking":
        b = db.get(Booking, link.entity_id)
        return b.organizer_id if b else None
    return None


def _create_draft(db, src, e, purpose, start, end, all_day):
    title = (e.get("summary") or "Событие календаря")[:200]
    if purpose == "pavilion" and start and not all_day:
        venue = db.scalar(select(Venue).order_by(Venue.code).limit(1))
        organizer = None
        email = (e.get("organizer") or {}).get("email")
        if email:
            organizer = db.scalar(select(Person.id).where(Person.email == email))
        from .visits import create_booking
        b = create_booking(db, None, {"venueId": venue.id, "title": title, "eventFrom": start, "eventTo": end,
                                      "organizerId": organizer, "seriesId": e.get("recurringEventId")},
                           source="calendar")
        notify(db, people_with_role(db, "pavilion"), "booking", "Новая бронь из календаря: черновик",
               f"/bookings/{b.id}", "booking", b.id)
        return "booking", b.id
    if purpose == "events" and start and not all_day:
        ev = MentorEvent(mentor_id=(people_with_role(db, "coordinator") or [None])[0], starts_at=start, topic=title,
                         goal="Уточнить", expected_result="Уточнить", status="draft", source="calendar",
                         created_at=clock.now())
        db.add(ev)
        db.flush()
        return "event", ev.id
    d = CalendarDeadline(title=title, all_day=all_day, due_date=start if all_day else None,
                         due_at=None if all_day else start, source_tz=src.timezone, history=[])
    db.add(d)
    db.flush()
    return "deadline", d.id


def _update_booking(db, link, start, end, cancelled):
    from .visits import cancel, _span
    b = db.get(Booking, link.entity_id)
    if cancelled:
        if b.status != "cancelled":
            cancel(db, None, b.id, "Отменено в Google Calendar")
        return
    if start and end and (start != b.event_from or end != b.event_to):
        shift_start, shift_end = start - b.event_from, end - b.event_to
        b.setup_from, b.event_from = b.setup_from + shift_start, start
        b.event_to, b.teardown_to = end, b.teardown_to + shift_end
        _span(b)
        if b.status == "approved":
            # При изменении времени извне ранее выданные окна доступа приостанавливаются до сверки (CAL-03)
            b.status = "suspended"
            notify(db, people_with_role(db, "pavilion") + people_with_role(db, "guard"), "booking",
                   "Время брони изменено в календаре: допуски приостановлены до сверки", f"/bookings/{b.id}",
                   "booking", b.id)
        b.row_version += 1


def publish_outbound(db: Session, src: CalendarSource, adapter=None) -> int:
    """Утверждённое в SHAM публикуется обратно: нейтральное название, интервал и закрытая ссылка (CAL-02/03)."""
    adapter = adapter or get_adapter(db)
    base = get_settings().base_url
    n = 0
    if src.purpose != "pavilion":
        return 0
    for b in db.scalars(select(Booking).where(Booking.status.in_(["approved", "cancelled"]))):
        link = db.scalar(select(CalendarLink).where(CalendarLink.entity_type == "booking",
                                                    CalendarLink.entity_id == b.id,
                                                    CalendarLink.calendar_id == src.id))
        if link and link.synced_local_version >= link.local_version:
            continue
        if not link and b.status == "cancelled":
            continue
        if link and link.status == "conflict":
            continue
        body = {"summary": b.neutral_title, "start": {"dateTime": b.event_from.isoformat()},
                "end": {"dateTime": b.event_to.isoformat()},
                "description": f"Подробности — после входа: {base}/bookings/{b.id}",
                "status": "cancelled" if b.status == "cancelled" else "confirmed"}
        if link:
            event_id = link.external_id if not link.instance_key else _instance_event_id(link)
            res = adapter.upsert(src.external_calendar_id, event_id, body)
        else:
            res = adapter.upsert(src.external_calendar_id, None, body)
            link = CalendarLink(calendar_id=src.id, external_id=res["id"], instance_key="", entity_type="booking",
                                entity_id=b.id, direction="outbound")
            db.add(link)
        link.external_updated = res.get("updated")
        link.synced_local_version = link.local_version
        link.last_synced_at = clock.now()
        n += 1
    db.flush()
    return n


def _instance_event_id(link: CalendarLink) -> str:
    dt = datetime.fromisoformat(link.instance_key)
    return f"{link.external_id}_{dt.strftime('%Y%m%dT%H%M%S')}"


def resolve_conflict(db: Session, actor: Actor, link_id, keep: str):
    """Владелец выбирает версию: keep=local (опубликовать нашу) или keep=external (принять внешнюю)."""
    if not actor.any("admin", "pavilion"):
        raise forbidden()
    link = db.get(CalendarLink, link_id)
    if not link or link.status != "conflict":
        raise not_found()
    if keep == "external" and link.entity_type == "booking":
        c = link.conflict["external"]
        _update_booking(db, link, datetime.fromisoformat(c["start"]), datetime.fromisoformat(c["end"]), False)
        link.synced_local_version = link.local_version
    elif keep == "local":
        link.synced_local_version = link.local_version - 1  # опубликовать заново
    link.status, link.conflict = "active", None
    audit(db, actor.id, "calendar.conflict_resolved", "calendar_link", link.id, keep=keep)
    return link


def preview_ics(content: bytes, time_min=None, time_max=None) -> list[dict]:
    """Предпросмотр ICS: источник, зона времени, повторения, исключения, события на весь день (CAL-01)."""
    try:
        cal = Calendar.from_ical(content)
    except Exception:
        raise invalid("Файл ICS не читается", {"file": "ics"})
    out = []
    for comp in cal.walk("VEVENT"):
        uid = str(comp.get("UID"))
        start = comp.decoded("DTSTART")
        end = comp.decoded("DTEND") if comp.get("DTEND") else start
        rid = comp.get("RECURRENCE-ID")
        all_day = isinstance(start, date) and not isinstance(start, datetime)
        tz = str(start.tzinfo) if isinstance(start, datetime) and start.tzinfo else ("дата" if all_day else "плавающее")
        ev = {"id": uid, "summary": str(comp.get("SUMMARY", "")), "status": str(comp.get("STATUS", "CONFIRMED")).lower(),
              "rrule": comp.get("RRULE").to_ical().decode() if comp.get("RRULE") else None,
              "exdates": len(comp.get("EXDATE", []) if isinstance(comp.get("EXDATE"), list) else
                             ([comp.get("EXDATE")] if comp.get("EXDATE") else [])),
              "allDay": all_day, "tz": tz, "updated": str(comp.decoded("LAST-MODIFIED")) if comp.get("LAST-MODIFIED") else None}
        if all_day:
            ev["start"], ev["end"] = {"date": start.isoformat()}, {"date": end.isoformat()}
        else:
            if start.tzinfo is None:
                start, end = start.replace(tzinfo=clock.ALMATY), end.replace(tzinfo=clock.ALMATY)
            ev["start"], ev["end"] = {"dateTime": start.isoformat()}, {"dateTime": end.isoformat()}
        if rid:
            r = comp.decoded("RECURRENCE-ID")
            ev["recurringEventId"] = uid
            ev["id"] = f"{uid}_{r.isoformat()}"
            ev["originalStartTime"] = {"dateTime": r.isoformat()} if isinstance(r, datetime) else {"date": r.isoformat()}
        if ev["status"] == "cancelled":
            ev["status"] = "cancelled"
        out.append(ev)
    return out


def import_selected(db: Session, actor: Actor, src: CalendarSource, events: list[dict], selected_ids: set,
                    purpose: str) -> dict:
    if not actor.any("admin", "coordinator", "pavilion"):
        raise forbidden()
    if purpose not in ("events", "pavilion", "deadlines"):
        raise invalid("Назначение: мероприятие, павильон или контрольный срок", {"purpose": "enum"})
    stats = {}
    for e in events:
        if e["id"] in selected_ids:
            r = apply_inbound(db, src, e, purpose)
            stats[r] = stats.get(r, 0) + 1
    audit(db, actor.id, "calendar.import", "calendar_source", src.id, **stats)
    return stats
