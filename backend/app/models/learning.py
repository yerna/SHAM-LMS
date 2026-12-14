"""Проекты, работы, оценки, портфолио (PROJ-01..03, PORT-01..02); возможности и мероприятия (OPP, EVT)."""
import uuid
from datetime import datetime, date

from sqlalchemy import Boolean, Date, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base
from .base import pk, ts, created, JSONType, Versioned


class Project(Base, Versioned):
    __tablename__ = "project"
    id: Mapped[uuid.UUID] = pk()
    title: Mapped[str] = mapped_column(String(200))
    goal: Mapped[str] = mapped_column(Text)
    origin: Mapped[str] = mapped_column(String(16), default="student")  # student | teacher
    opportunity_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("opportunity.id"))
    subjects: Mapped[list | None] = mapped_column(JSONType)
    starts_on: Mapped[date | None] = mapped_column(Date)
    due_on: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(16), default="proposal")
    # proposal | agreed | in_work | review | rework | completed
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid)
    created_at: Mapped[datetime] = created()
    result_published_at: Mapped[datetime | None] = ts()
    result_summary: Mapped[str | None] = mapped_column(Text)


class ProjectTeacher(Base):
    __tablename__ = "project_teacher"
    __table_args__ = (UniqueConstraint("project_id", "teacher_id"),)
    id: Mapped[uuid.UUID] = pk()
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("project.id"), index=True)
    teacher_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("person.id"))
    is_lead: Mapped[bool] = mapped_column(Boolean, default=False)
    subject: Mapped[str | None] = mapped_column(String(80))


class ProjectMember(Base):
    __tablename__ = "project_member"
    __table_args__ = (UniqueConstraint("project_id", "student_id"),)
    id: Mapped[uuid.UUID] = pk()
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("project.id"), index=True)
    student_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("person.id"), index=True)
    role: Mapped[str] = mapped_column(String(80))
    contribution: Mapped[str | None] = mapped_column(Text)
    joined_on: Mapped[date] = mapped_column(Date)


class Milestone(Base):
    __tablename__ = "milestone"
    id: Mapped[uuid.UUID] = pk()
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("project.id"), index=True)
    stage: Mapped[str] = mapped_column(String(16))  # proposal|agreement|work|review|rework|completion
    title: Mapped[str] = mapped_column(String(200))
    expected_result: Mapped[str] = mapped_column(String(300))
    required: Mapped[bool] = mapped_column(Boolean, default=True)
    due_on: Mapped[date] = mapped_column(Date)
    assignee_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    accepted_at: Mapped[datetime | None] = ts()
    accepted_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    last_student_action_at: Mapped[datetime | None] = ts()
    due_history: Mapped[list | None] = mapped_column(JSONType)  # [{old, new, reason, by, at}]


class Submission(Base):
    __tablename__ = "submission"
    id: Mapped[uuid.UUID] = pk()
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("project.id"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(20))  # script|video|photo|presentation|link
    is_group: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = created()


class SubmissionVersion(Base):
    __tablename__ = "submission_version"
    __table_args__ = (UniqueConstraint("submission_id", "version"),)
    id: Mapped[uuid.UUID] = pk()
    submission_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("submission.id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    author_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    file_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("file_asset.id"))
    url: Mapped[str | None] = mapped_column(String(600))
    access: Mapped[str] = mapped_column(String(20), default="school")  # school | family_ok | restricted
    status: Mapped[str] = mapped_column(String(16), default="submitted")  # submitted|returned|accepted
    feedback: Mapped[str | None] = mapped_column(Text)
    has_other_children: Mapped[bool] = mapped_column(Boolean, default=False)
    media_rights_ok: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = created()


class Rubric(Base):
    __tablename__ = "rubric"
    id: Mapped[uuid.UUID] = pk()
    name: Mapped[str] = mapped_column(String(200))
    subject: Mapped[str] = mapped_column(String(80))


class Criterion(Base):
    """Критерий с версией шкалы: смена шкалы начинает новый ряд прогресса (PORT-02)."""
    __tablename__ = "criterion"
    id: Mapped[uuid.UUID] = pk()
    rubric_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("rubric.id"), index=True)
    code: Mapped[str] = mapped_column(String(40))
    name: Mapped[str] = mapped_column(String(200))
    scale_version: Mapped[int] = mapped_column(Integer, default=1)
    scale_max: Mapped[int] = mapped_column(Integer, default=4)


class Score(Base):
    """Оценка связывает ученика, критерий, работу, версию и проверяющего (ARCH-01)."""
    __tablename__ = "score"
    id: Mapped[uuid.UUID] = pk()
    student_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("person.id"), index=True)
    criterion_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("criterion.id"))
    submission_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("submission_version.id"), index=True)
    reviewer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("person.id"))
    points: Mapped[float] = mapped_column(Numeric(5, 2))
    comment: Mapped[str | None] = mapped_column(Text)
    is_group: Mapped[bool] = mapped_column(Boolean, default=False)
    superseded_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    correction_reason: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = created()


class PortfolioEntry(Base):
    __tablename__ = "portfolio_entry"
    __table_args__ = (UniqueConstraint("student_id", "submission_id"),)
    id: Mapped[uuid.UUID] = pk()
    student_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("person.id"), index=True)
    submission_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("submission.id"))
    shown_version_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("submission_version.id"))
    compare_version_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("submission_version.id"))
    subject: Mapped[str | None] = mapped_column(String(80))
    year: Mapped[str | None] = mapped_column(String(9))
    reflection: Mapped[str | None] = mapped_column(Text)
    family_approved_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    family_approved_at: Mapped[datetime | None] = ts()


# ---------------------- Возможности (OPP-01..06, §23) ----------------------
class Opportunity(Base, Versioned):
    __tablename__ = "opportunity"
    id: Mapped[uuid.UUID] = pk()
    kind: Mapped[str] = mapped_column(String(20))  # contest|olympiad|festival|internship|summer_school|announcement
    title: Mapped[str] = mapped_column(String(300))
    direction: Mapped[str] = mapped_column(String(80))  # направление (STEM, медиа, ...)
    description: Mapped[str | None] = mapped_column(Text)
    conditions: Mapped[str | None] = mapped_column(Text)
    organizer: Mapped[str] = mapped_column(String(200))
    source_url: Mapped[str | None] = mapped_column(String(600))
    form_url: Mapped[str | None] = mapped_column(String(600))
    grade_min: Mapped[int | None] = mapped_column(Integer)
    grade_max: Mapped[int | None] = mapped_column(Integer)
    school_deadline: Mapped[datetime | None] = ts()
    external_deadline: Mapped[datetime | None] = ts()
    timezone: Mapped[str] = mapped_column(String(40), default="Asia/Almaty")
    is_internal: Mapped[bool] = mapped_column(Boolean, default=False)  # внутреннее — без внешней подачи
    has_enrollment: Mapped[bool] = mapped_column(Boolean, default=True)  # False — информационное объявление
    status: Mapped[str] = mapped_column(String(16), default="published")  # draft|published|closed
    closure_note: Mapped[str | None] = mapped_column(String(300))
    closed_at: Mapped[datetime | None] = ts()
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid)
    created_at: Mapped[datetime] = created()
    external_ref: Mapped[str | None] = mapped_column(String(120))  # ID из прежнего трекера


class OpportunityDistribution(Base):
    """Журнал рассылки: кому и когда направлено (OPP-01)."""
    __tablename__ = "opportunity_distribution"
    id: Mapped[uuid.UUID] = pk()
    opportunity_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("opportunity.id"), index=True)
    audience: Mapped[str] = mapped_column(String(200))  # «8А, 8Б» / «все 9-е»
    recipients: Mapped[int] = mapped_column(Integer)
    sent_by: Mapped[uuid.UUID] = mapped_column(Uuid)
    sent_at: Mapped[datetime] = created()
    student_ids: Mapped[list | None] = mapped_column(JSONType)


class Application(Base, Versioned):
    """Один действующий ответ ученика на возможность (OPP-01, OPP-04)."""
    __tablename__ = "application"
    __table_args__ = (UniqueConstraint("opportunity_id", "student_id"),)
    id: Mapped[uuid.UUID] = pk()
    opportunity_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("opportunity.id"), index=True)
    student_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("person.id"), index=True)
    # interest | registered | declined | withdrawn
    status: Mapped[str] = mapped_column(String(16))
    stage: Mapped[str] = mapped_column(String(20), default="interest")
    # interest | school_registration | preparation | external_submission | participation | result
    responsible_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("person.id"))
    next_action: Mapped[str | None] = mapped_column(String(300))
    next_due: Mapped[datetime | None] = ts()
    submitted_at: Mapped[datetime | None] = ts()
    submission_proof: Mapped[str | None] = mapped_column(String(400))
    result_place: Mapped[str | None] = mapped_column(String(100))
    result_diploma: Mapped[str | None] = mapped_column(String(200))
    result_link: Mapped[str | None] = mapped_column(String(600))
    student_confirmed_at: Mapped[datetime | None] = ts()
    created_at: Mapped[datetime] = created()
    updated_at: Mapped[datetime] = created()


class ApplicationUpdate(Base):
    """Запись прогресса: автор, дата, этап, результат, следующее действие и срок (OPP-06)."""
    __tablename__ = "application_update"
    id: Mapped[uuid.UUID] = pk()
    application_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("application.id"), index=True)
    author_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    at: Mapped[datetime] = created()
    action: Mapped[str] = mapped_column(String(30))
    stage: Mapped[str | None] = mapped_column(String(20))
    result: Mapped[str | None] = mapped_column(String(300))
    next_action: Mapped[str | None] = mapped_column(String(300))
    next_due: Mapped[datetime | None] = ts()
    student_note: Mapped[str | None] = mapped_column(Text)
    internal_note: Mapped[str | None] = mapped_column(Text)


# ---------------------- Менторские мероприятия (EVT-01..02) ----------------------
class MentorEvent(Base):
    __tablename__ = "mentor_event"
    id: Mapped[uuid.UUID] = pk()
    mentor_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("person.id"))
    class_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("class_group.id"))
    starts_at: Mapped[datetime] = ts(False)
    topic: Mapped[str] = mapped_column(String(200))
    goal: Mapped[str] = mapped_column(Text)
    expected_result: Mapped[str] = mapped_column(Text)
    actual_result: Mapped[str | None] = mapped_column(Text)
    photo_file_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("file_asset.id"))
    followup_on: Mapped[date | None] = mapped_column(Date)
    followup_note: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="planned")  # planned | held | draft
    source: Mapped[str] = mapped_column(String(16), default="portal")  # portal | calendar | telegram
    created_at: Mapped[datetime] = created()


class EventInvitation(Base):
    __tablename__ = "event_invitation"
    __table_args__ = (UniqueConstraint("event_id", "person_id"),)
    id: Mapped[uuid.UUID] = pk()
    event_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("mentor_event.id"), index=True)
    person_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("person.id"))
    attended: Mapped[bool | None] = mapped_column(Boolean)
    marked_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class EventFeedback(Base):
    __tablename__ = "event_feedback"
    __table_args__ = (UniqueConstraint("event_id", "author_id"),)
    id: Mapped[uuid.UUID] = pk()
    event_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("mentor_event.id"), index=True)
    author_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    group: Mapped[str] = mapped_column(String(10))  # student | teacher | mentor
    score: Mapped[int] = mapped_column(Integer)  # 1..5
    text: Mapped[str | None] = mapped_column(Text)
    at: Mapped[datetime] = created()
