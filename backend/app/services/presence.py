"""Дашборд присутствия по данным СКУД (DASH-01..04). Счётчик и список — из одной версии данных."""
from datetime import datetime, timedelta

from sqlalchemy import select, func, or_, and_
from sqlalchemy.orm import Session

from .. import clock
from ..errors import forbidden
from ..models import (Person, GateEvent, GateDevice, Checkpoint, PresenceCheck, Lesson, ClassMembership,
                      StudyGroupMember, ClassGroup, Permit, PermitVersion, Trip, TripParticipant, Visit, Employment)
from ..security import Actor

GROUP_TITLES = {"inside": "В школе", "absent": "Подтверждённо отсутствуют", "reconcile": "Требуют сверки"}


def _expected_window(db: Session, day) -> dict:
    """Интервал присутствия ученика на дату по принятому расписанию с учётом замен и отмен (DASH-02)."""
    lessons = db.scalars(select(Lesson).where(Lesson.date == day, Lesson.status == "scheduled")).all()
    win = {}
    if not lessons:
        return win
    class_members = {}
    for cm in db.scalars(select(ClassMembership).where(ClassMembership.valid_from <= day,
                                                       or_(ClassMembership.valid_to.is_(None),
                                                           ClassMembership.valid_to >= day))):
        class_members.setdefault(cm.class_id, []).append(cm.person_id)
    group_members = {}
    for gm in db.scalars(select(StudyGroupMember)):
        group_members.setdefault(gm.group_id, []).append(gm.person_id)
    for l in lessons:
        ids = group_members.get(l.study_group_id, []) if l.study_group_id else class_members.get(l.class_id, [])
        for sid in ids:
            s, e = win.get(sid, (l.starts_at, l.ends_at))
            win[sid] = (min(s, l.starts_at), max(e, l.ends_at))
    return win


def compute(db: Session, at: datetime | None = None, *, class_id=None, shift=None) -> dict:
    at = at or clock.now()
    day = clock.local(at).date()
    day_start = clock.at_local(day, 0)
    cps = {c.id: c for c in db.scalars(select(Checkpoint))}
    perimeter_devices = {d.id: d for d in db.scalars(select(GateDevice)) if cps[d.checkpoint_id].is_perimeter}
    offline = [c for c in cps.values() if c.is_perimeter and c.offline_since and c.offline_since <= at]
    students = {p.id: p for p in db.scalars(select(Person).where(Person.kind == "student", Person.status == "active"))}
    # Последнее достоверное событие периметра на момент среза (по времени факта, не доставки)
    events = db.scalars(select(GateEvent).where(GateEvent.occurred_at >= day_start, GateEvent.occurred_at <= at,
                                                GateEvent.device_id.in_(list(perimeter_devices) or [None]))
                        .order_by(GateEvent.occurred_at)).all()
    checks = db.scalars(select(PresenceCheck).where(PresenceCheck.occurred_at >= day_start,
                                                    PresenceCheck.occurred_at <= at)
                        .order_by(PresenceCheck.occurred_at)).all()
    last, attempts = {}, {}
    for ev in events:
        if ev.person_id not in students:
            continue
        if ev.event_type == "passed":
            last[ev.person_id] = {"state": "inside" if ev.direction == "in" else "outside", "at": ev.occurred_at,
                                  "source": f"{cps[perimeter_devices[ev.device_id].checkpoint_id].name}"
                                            f" ({'ручная отметка' if ev.source != 'device' else 'СКУД'})",
                                  "device": ev.device_id}
        elif ev.event_type in ("attempt", "granted"):
            attempts[ev.person_id] = ev.occurred_at
    for c in checks:
        cur = last.get(c.student_id)
        if not cur or c.occurred_at >= cur["at"]:
            last[c.student_id] = {"state": "inside" if c.state == "inside" else "verified_absent",
                                  "at": c.occurred_at, "source": f"сверка дежурного: {c.basis}", "device": None}
    windows = _expected_window(db, day)
    schedule_known = bool(windows)
    class_of = {}
    for cm in db.scalars(select(ClassMembership).where(ClassMembership.valid_from <= day,
                                                       or_(ClassMembership.valid_to.is_(None),
                                                           ClassMembership.valid_to >= day))):
        class_of[cm.person_id] = cm.class_id
    classes = {c.id: c for c in db.scalars(select(ClassGroup))}
    trip_students, permit_students = _absence_reasons(db, at)
    rows = []
    for sid, p in students.items():
        cid = class_of.get(sid)
        cls = classes.get(cid)
        if class_id and str(cid) != str(class_id):
            continue
        if shift and (not cls or cls.shift != int(shift)):
            continue
        w = windows.get(sid)
        expected = bool(w and w[0] - timedelta(minutes=30) <= at <= w[1])
        info = last.get(sid)
        reason = None
        if info and info["state"] == "inside":
            status = "inside"
        elif info and info["state"] in ("outside", "verified_absent"):
            status = "absent"
            reason = ("на выезде" if sid in trip_students else "по разрешению" if sid in permit_students else "прочие")
        else:
            status = "reconcile"
            reason = "нет достоверного события сегодня"
        if sid in attempts and (not info or attempts[sid] > info["at"]):
            status, reason = "reconcile", "попытка без факта прохода"
        if offline and status != "reconcile" and info and info.get("device") is not None:
            if any(info["at"] <= c.offline_since for c in offline):
                status, reason = "reconcile", "пост недоступен после последней сверки"
        rows.append({"studentId": str(sid), "name": p.full_name, "class": cls.code if cls else "",
                     "shift": cls.shift if cls else None, "expected": expected, "status": status,
                     "absentGroup": reason if status == "absent" else None,
                     "reason": reason if status == "reconcile" else None,
                     "lastEventAt": info["at"] if info else None, "lastSource": info["source"] if info else None})
    exp = [r for r in rows if r["expected"]]
    summary = {g: sum(1 for r in exp if r["status"] == g) for g in ("inside", "absent", "reconcile")}
    data_version = db.scalar(select(func.max(GateEvent.received_at)))
    return {
        "snapshotAt": at, "snapshotId": f"{at.isoformat()}|{data_version.isoformat() if data_version else '0'}",
        "onTerritory": sum(1 for r in rows if r["status"] == "inside"),
        "expected": len(exp), "summary": summary,
        "absentGroups": {g: sum(1 for r in exp if r["absentGroup"] == g) for g in ("на выезде", "по разрешению", "прочие")},
        "outsideSchedulePresent": sum(1 for r in rows if not r["expected"] and r["status"] == "inside"),
        "incomplete": bool(offline) or not schedule_known,
        "incompleteReasons": ([f"нет связи с постом «{c.name}» с {clock.local(c.offline_since):%H:%M}" for c in offline]
                              + ([] if schedule_known else ["расписание на дату не загружено"])),
        "posts": [{"name": c.name, "zone": c.zone, "perimeter": c.is_perimeter,
                   "lastSync": c.last_sync_at, "offlineSince": c.offline_since} for c in cps.values()],
        "reconcileCount": summary["reconcile"],
        "staffInside": _staff_inside(db, day_start, at, perimeter_devices),
        "guestsInside": db.scalar(select(func.count(Visit.id)).where(Visit.status.in_(["inside", "overdue"]))) or 0,
        "rows": rows,
    }


def _staff_inside(db, day_start, at, devices) -> int:
    evs = db.execute(select(GateEvent.person_id, GateEvent.direction).join(Person, Person.id == GateEvent.person_id)
                     .where(Person.kind == "staff", GateEvent.event_type == "passed",
                            GateEvent.occurred_at >= day_start, GateEvent.occurred_at <= at,
                            GateEvent.device_id.in_(list(devices) or [None])).order_by(GateEvent.occurred_at)).all()
    st = {}
    for pid, d in evs:
        st[pid] = d
    return sum(1 for d in st.values() if d == "in")


def _absence_reasons(db: Session, at):
    trips = set()
    for t in db.scalars(select(Trip).where(Trip.status == "departed")):
        trips |= set(db.scalars(select(TripParticipant.student_id).where(TripParticipant.trip_id == t.id,
                                                                         TripParticipant.removed_at.is_(None))))
    permits = set(db.scalars(select(Permit.student_id).where(Permit.status.in_(["exited", "closed"]),
                                                             Permit.exit_at.is_not(None),
                                                             Permit.exit_at >= clock.at_local(clock.local(at).date(), 0))))
    return trips, permits


def students(db: Session, actor: Actor, at=None, group: str | None = None, class_id=None, shift=None,
             expected_only=True) -> tuple[dict, list]:
    """Поимённый список среза. Классный руководитель — только свой класс (DASH-03)."""
    if not actor.any("director", "guard", "guard_head", "duty", "homeroom", "deputy", "admin"):
        raise forbidden()
    if not actor.any("director", "guard", "guard_head", "duty", "deputy", "admin"):
        own = actor.scopes("homeroom", "class")
        if class_id and str(class_id) not in own:
            raise forbidden()
        class_id = class_id or (next(iter(own)) if own else None)
    snap = compute(db, at, class_id=class_id, shift=shift)
    rows = snap["rows"]
    if group == "territory":
        rows = [r for r in rows if r["status"] == "inside"]
    else:
        if expected_only:
            rows = [r for r in rows if r["expected"]]
        if group:
            rows = [r for r in rows if r["status"] == group]
    return snap, rows


def record_check(db: Session, actor: Actor, student_id, state: str, basis: str, at=None) -> PresenceCheck:
    if not actor.any("duty", "guard_head"):
        raise forbidden("Сверку записывает дежурный")
    if state not in ("inside", "absent") or not (basis or "").strip():
        from ..errors import invalid
        raise invalid("Укажите результат и основание", {"basis": "required"})
    c = PresenceCheck(student_id=student_id, state=state, basis=basis.strip(), recorded_by=actor.id,
                      occurred_at=at or clock.now(), created_at=clock.now())
    db.add(c)
    return c
