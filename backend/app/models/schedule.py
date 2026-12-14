"""Импортированное расписание EduPage (EDU-01..04), посещаемость (ATT-01), импорт (IMP-01..03)."""
import uuid
from datetime import datetime, date, time

from sqlalchemy import Date, ForeignKey, Integer, String, Text, Time, UniqueConstraint, Uuid, Boolean
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base
from .base import pk, ts, created, JSONType, Versioned


class Subject(Base):
    __tablename__ = "subject"
    id: Mapped[uuid.UUID] = pk()
    code: Mapped[str] = mapped_column(String(40), unique=True)
    name: Mapped[str] = mapped_column(String(120))


class Room(Base):
    __tablename__ = "room"
    id: Mapped[uuid.UUID] = pk()
    code: Mapped[str] = mapped_column(String(40), unique=True)
    name: Mapped[str] = mapped_column(String(120))


class BellTime(Base):
    __tablename__ = "bell_time"
    __table_args__ = (UniqueConstraint("shift", "period"),)
    id: Mapped[uuid.UUID] = pk()
    shift: Mapped[int] = mapped_column(Integer, default=1)
    period: Mapped[int] = mapped_column(Integer)
    starts: Mapped[time] = mapped_column(Time)
    ends: Mapped[time] = mapped_column(Time)


class Lesson(Base, Versioned):
    """Экземпляр урока на дату. teacher_id — действующий педагог с учётом замены."""
    __tablename__ = "lesson"
    __table_args__ = (UniqueConstraint("external_key"),)
    id: Mapped[uuid.UUID] = pk()
    external_key: Mapped[str] = mapped_column(String(200))  # edupage:date:period:class:group
    date: Mapped[date] = mapped_column(Date, index=True)
    period: Mapped[int] = mapped_column(Integer)
    starts_at: Mapped[datetime] = ts(False)
    ends_at: Mapped[datetime] = ts(False)
    class_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("class_group.id"), index=True)
    study_group_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("study_group.id"))
    subject_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("subject.id"))
    teacher_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("person.id"), index=True)
    original_teacher_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("person.id"))
    room_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("room.id"))
    status: Mapped[str] = mapped_column(String(16), default="scheduled")  # scheduled | cancelled
    is_substitution: Mapped[bool] = mapped_column(Boolean, default=False)
    source_batch_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    change_batch_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    closed_at: Mapped[datetime | None] = ts()


class LessonChange(Base):
    __tablename__ = "lesson_change"
    id: Mapped[uuid.UUID] = pk()
    lesson_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("lesson.id"), index=True)
    batch_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    change_type: Mapped[str] = mapped_column(String(30))  # substitution | moved | cancelled | room
    before: Mapped[dict | None] = mapped_column(JSONType)
    after: Mapped[dict | None] = mapped_column(JSONType)
    at: Mapped[datetime] = created()


class LessonTask(Base):
    """Задание по пропущенному занятию (PASS-04)."""
    __tablename__ = "lesson_task"
    id: Mapped[uuid.UUID] = pk()
    lesson_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("lesson.id"), index=True)
    teacher_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("person.id"))
    title: Mapped[str] = mapped_column(String(300))
    due_at: Mapped[datetime | None] = ts()
    created_at: Mapped[datetime] = created()


class Attendance(Base, Versioned):
    """У ученика и урока одна актуальная отметка (ARCH-01)."""
    __tablename__ = "attendance"
    __table_args__ = (UniqueConstraint("lesson_id", "student_id"),)
    id: Mapped[uuid.UUID] = pk()
    lesson_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("lesson.id"), index=True)
    student_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("person.id"), index=True)
    status: Mapped[str] = mapped_column(String(16))  # present | absent | late | excused
    author_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    updated_at: Mapped[datetime] = created()


class AttendanceHistory(Base):
    __tablename__ = "attendance_history"
    id: Mapped[uuid.UUID] = pk()
    attendance_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("attendance.id"), index=True)
    status: Mapped[str] = mapped_column(String(16))
    author_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    at: Mapped[datetime] = created()
    reason: Mapped[str | None] = mapped_column(String(300))


class ImportBatch(Base):
    """Пакет импорта: автор, контрольная сумма, версия схемы, итоги (IMP-03, EDU-02)."""
    __tablename__ = "import_batch"
    id: Mapped[uuid.UUID] = pk()
    profile: Mapped[str] = mapped_column(String(40))  # directory | edupage_students | edupage_timetable | edupage_substitutions | opportunities
    source: Mapped[str] = mapped_column(String(40))
    filename: Mapped[str] = mapped_column(String(300))
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    schema_version: Mapped[str] = mapped_column(String(20), default="1")
    status: Mapped[str] = mapped_column(String(20), default="previewed")  # previewed|committed|rejected|rolled_back
    author_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    created_at: Mapped[datetime] = created()
    committed_at: Mapped[datetime | None] = ts()
    academic_year: Mapped[str | None] = mapped_column(String(9))
    period_from: Mapped[date | None] = mapped_column(Date)
    period_to: Mapped[date | None] = mapped_column(Date)
    exported_at: Mapped[datetime | None] = ts()
    preview_hash: Mapped[str | None] = mapped_column(String(64))
    preview: Mapped[dict | None] = mapped_column(JSONType)
    summary: Mapped[dict | None] = mapped_column(JSONType)
    errors: Mapped[list | None] = mapped_column(JSONType)
    rows: Mapped[list | None] = mapped_column(JSONType)
    mapping: Mapped[dict | None] = mapped_column(JSONType)
    reject_reason: Mapped[str | None] = mapped_column(Text)


class ImportChange(Base):
    """Изменение, сделанное пакетом — для отмены пакета (IMP-03)."""
    __tablename__ = "import_change"
    id: Mapped[uuid.UUID] = pk()
    batch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("import_batch.id"), index=True)
    entity_type: Mapped[str] = mapped_column(String(40))
    entity_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    action: Mapped[str] = mapped_column(String(10))  # add | update
    before: Mapped[dict | None] = mapped_column(JSONType)
    after: Mapped[dict | None] = mapped_column(JSONType)
