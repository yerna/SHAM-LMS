"""Расписание (только чтение импортированного EduPage), состав урока, посещаемость (ATT-01, EDU-03)."""
from datetime import datetime, date

from sqlalchemy import select, or_, and_
from sqlalchemy.orm import Session

from .. import clock
from ..errors import not_found, forbidden, invalid
from ..models import (Lesson, ClassMembership, StudyGroupMember, Attendance, AttendanceHistory, Person,
                      ClassGroup, Subject, Permit, PermitVersion, GateEvent, LessonTask)
from ..security import Actor
from .common import audit, check_version, bump


def lesson_students(db: Session, lesson: Lesson) -> list[Person]:
    if lesson.study_group_id:
        ids = db.scalars(select(StudyGroupMember.person_id).where(StudyGroupMember.group_id == lesson.study_group_id))
    else:
        ids = db.scalars(select(ClassMembership.person_id).where(
            ClassMembership.class_id == lesson.class_id, ClassMembership.valid_from <= lesson.date,
            or_(ClassMembership.valid_to.is_(None), ClassMembership.valid_to >= lesson.date)))
    ids = list(ids)
    if not ids:
        return []
    return list(db.scalars(select(Person).where(Person.id.in_(ids), Person.status == "active")
                           .order_by(Person.last_name, Person.first_name)))


def teacher_can_access_lesson(actor: Actor, lesson: Lesson) -> bool:
    """Доступ педагога к уроку. Замещение действует только в день замены (ATT-01, A01)."""
    if lesson.teacher_id != actor.id or lesson.status == "cancelled":
        return False
    if lesson.is_substitution and clock.today_local() != lesson.date:
        return False
    return True


def get_lesson_for_teacher(db: Session, actor: Actor, lesson_id) -> Lesson:
    lesson = db.get(Lesson, lesson_id)
    if not lesson:
        raise not_found()
    if not teacher_can_access_lesson(actor, lesson):
        if actor.any("deputy", "admin"):
            return lesson
        raise not_found()  # чужая запись — 404, не раскрываем существование
    return lesson


def teacher_lessons(db: Session, teacher_id, day: date) -> list[Lesson]:
    return list(db.scalars(select(Lesson).where(Lesson.teacher_id == teacher_id, Lesson.date == day)
                           .order_by(Lesson.starts_at)))


def student_lessons(db: Session, student_id, start: datetime, end: datetime) -> list[Lesson]:
    """Уроки ученика, пересекающиеся с интервалом (затронутые разрешением уроки, PASS-01)."""
    d1, d2 = clock.local(start).date(), clock.local(end).date()
    class_ids = list(db.scalars(select(ClassMembership.class_id).where(
        ClassMembership.person_id == student_id, ClassMembership.valid_from <= d2,
        or_(ClassMembership.valid_to.is_(None), ClassMembership.valid_to >= d1))))
    group_ids = list(db.scalars(select(StudyGroupMember.group_id).where(StudyGroupMember.person_id == student_id)))
    q = select(Lesson).where(Lesson.starts_at < end, Lesson.ends_at > start, Lesson.status == "scheduled",
                             or_(and_(Lesson.class_id.in_(class_ids or [None]), Lesson.study_group_id.is_(None)),
                                 Lesson.study_group_id.in_(group_ids or [None])))
    return list(db.scalars(q.order_by(Lesson.starts_at)))


def lesson_label(db: Session, lesson: Lesson) -> str:
    subj = db.get(Subject, lesson.subject_id)
    cls = db.get(ClassGroup, lesson.class_id) if lesson.class_id else None
    t = clock.local(lesson.starts_at).strftime("%H:%M")
    return f"{lesson.date:%d.%m} {lesson.period} урок {t} · {cls.code if cls else ''} · {subj.name if subj else ''}"


def excused_students(db: Session, lesson: Lesson) -> dict:
    """Ученики с утверждённым освобождением (опубликованным разрешением) на время урока."""
    rows = db.execute(select(Permit.student_id, PermitVersion.type).join(
        PermitVersion, and_(PermitVersion.permit_id == Permit.id, PermitVersion.version == Permit.current_version))
        .where(Permit.status.in_(["published", "exited", "closed"]), PermitVersion.valid_from < lesson.ends_at,
               PermitVersion.valid_until > lesson.starts_at)).all()
    return {r[0]: r[1] for r in rows}


def gate_mismatch(db: Session, lesson: Lesson, students: list[Person], marks: dict) -> dict:
    """Несовпадения отметки с проходами: «присутствует», но последний проход до урока — выход (ATT-01)."""
    out = {}
    day_start = clock.at_local(lesson.date, 0)
    for s in students:
        last = db.scalar(select(GateEvent).where(GateEvent.person_id == s.id, GateEvent.event_type == "passed",
                                                 GateEvent.occurred_at >= day_start,
                                                 GateEvent.occurred_at <= lesson.ends_at)
                         .order_by(GateEvent.occurred_at.desc()).limit(1))
        m = marks.get(s.id)
        if m and m.status in ("present", "late") and last is not None and last.direction == "out":
            out[s.id] = "отмечен на уроке, но последний проход — выход"
        elif m and m.status == "absent" and last is not None and last.direction == "in":
            out[s.id] = "отмечен отсутствующим, но есть вход в школу"
    return out


def mark_attendance(db: Session, actor: Actor, lesson_id, student_id, status: str, version: int | None = None,
                    reason: str | None = None) -> Attendance:
    if status not in ("present", "absent", "late", "excused"):
        raise invalid("Недопустимая отметка", {"status": "enum"})
    lesson = get_lesson_for_teacher(db, actor, lesson_id)
    if lesson.teacher_id != actor.id and not actor.any("deputy", "admin"):
        raise forbidden()
    if student_id not in {s.id for s in lesson_students(db, lesson)}:
        raise not_found()
    if lesson.closed_at and not reason:
        raise invalid("После закрытия урока изменение отметки требует причины", {"reason": "required"})
    att = db.scalar(select(Attendance).where(Attendance.lesson_id == lesson.id, Attendance.student_id == student_id))
    now = clock.now()
    if att:
        check_version(att, version)
        att.status, att.author_id, att.updated_at = status, actor.id, now
        bump(att)
    else:
        att = Attendance(lesson_id=lesson.id, student_id=student_id, status=status, author_id=actor.id,
                         updated_at=now)
        db.add(att)
        db.flush()
    db.add(AttendanceHistory(attendance_id=att.id, status=status, author_id=actor.id, at=now, reason=reason))
    if lesson.closed_at:
        audit(db, actor.id, "attendance.corrected", "attendance", att.id)
    return att


def close_lesson(db: Session, actor: Actor, lesson_id):
    lesson = get_lesson_for_teacher(db, actor, lesson_id)
    lesson.closed_at = clock.now()
    return lesson


def missed_tasks_for_student(db: Session, student_id) -> list[tuple[LessonTask, Lesson]]:
    """PASS-04: задания по занятиям, пропущенным по разрешению."""
    rows = db.execute(select(LessonTask, Lesson).join(Lesson, Lesson.id == LessonTask.lesson_id)
                      .join(Attendance, and_(Attendance.lesson_id == Lesson.id, Attendance.student_id == student_id))
                      .where(Attendance.status.in_(["excused", "absent"]))).all()
    return [(r[0], r[1]) for r in rows]
