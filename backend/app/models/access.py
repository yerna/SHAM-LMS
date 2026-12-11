"""Разрешения, проходы, СКУД, HR, выезды (PASS, GATE, HR, TRIP; ARCH-01 «Доступ и выезды»)."""
import uuid
from datetime import datetime, date

from sqlalchemy import Boolean, Date, ForeignKey, Integer, String, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base
from .base import pk, ts, created, JSONType, Versioned


class Permit(Base, Versioned):
    __tablename__ = "permit"
    id: Mapped[uuid.UUID] = pk()
    student_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("person.id"), index=True)
    guardian_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("person.id"), index=True)
    current_version: Mapped[int] = mapped_column(Integer, default=1)
    # draft|submitted|homeroom_approved|published|returned|rejected|cancelled|exited|closed|expired_unused
    status: Mapped[str] = mapped_column(String(24), default="draft", index=True)
    exit_at: Mapped[datetime | None] = ts()
    exit_event_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    return_at: Mapped[datetime | None] = ts()
    return_event_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = created()
    updated_at: Mapped[datetime] = created()


class PermitVersion(Base):
    __tablename__ = "permit_version"
    __table_args__ = (UniqueConstraint("permit_id", "version"),)
    id: Mapped[uuid.UUID] = pk()
    permit_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("permit.id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    type: Mapped[str] = mapped_column(String(20))  # temporary_exit | leave_for_day | late_entry
    valid_from: Mapped[datetime] = ts(False)
    valid_until: Mapped[datetime] = ts(False)
    original_until: Mapped[datetime | None] = ts()  # PASS-04: продление сохраняет исходный срок
    reason: Mapped[str] = mapped_column(Text)  # видят только участники согласования
    pickup_mode: Mapped[str] = mapped_column(String(10))  # self | person
    pickup_name: Mapped[str | None] = mapped_column(String(200))
    pickup_contact: Mapped[str | None] = mapped_column(String(100))
    verification: Mapped[str] = mapped_column(String(60), default="документ, удостоверяющий личность")
    created_at: Mapped[datetime] = created()
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid)


class PermitApproval(Base):
    """Уникально решение по этапу и версии (ARCH-01)."""
    __tablename__ = "permit_approval"
    __table_args__ = (UniqueConstraint("permit_id", "version", "stage"),)
    id: Mapped[uuid.UUID] = pk()
    permit_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("permit.id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    stage: Mapped[str] = mapped_column(String(16))  # homeroom | deputy
    decision: Mapped[str] = mapped_column(String(16))  # approve | return | reject
    actor_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    comment: Mapped[str | None] = mapped_column(Text)
    at: Mapped[datetime] = created()


class Checkpoint(Base):
    """Пост/зона. is_perimeter — внешний периметр (DASH-04)."""
    __tablename__ = "checkpoint"
    id: Mapped[uuid.UUID] = pk()
    code: Mapped[str] = mapped_column(String(40), unique=True)
    name: Mapped[str] = mapped_column(String(120))
    zone: Mapped[str] = mapped_column(String(40), default="main")  # main | pavilion
    is_perimeter: Mapped[bool] = mapped_column(Boolean, default=True)
    last_sync_at: Mapped[datetime | None] = ts()
    offline_since: Mapped[datetime | None] = ts()


class GateDevice(Base):
    """Терминал/контроллер СКУД или рабочее место поста."""
    __tablename__ = "gate_device"
    id: Mapped[uuid.UUID] = pk()
    code: Mapped[str] = mapped_column(String(60), unique=True)
    checkpoint_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("checkpoint.id"))
    kind: Mapped[str] = mapped_column(String(20), default="turnstile")  # turnstile | manual_post
    direction: Mapped[str | None] = mapped_column(String(4))  # in | out | None (оба)
    has_pass_sensor: Mapped[bool] = mapped_column(Boolean, default=True)
    gateway_key_hash: Mapped[str | None] = mapped_column(String(128))
    online: Mapped[bool] = mapped_column(Boolean, default=True)
    last_seen_at: Mapped[datetime | None] = ts()


class GateEvent(Base):
    """Событие по паре устройство + ID уникально. Время события и получения раздельно (ARCH-02)."""
    __tablename__ = "gate_event"
    __table_args__ = (UniqueConstraint("device_id", "external_event_id"),)
    id: Mapped[uuid.UUID] = pk()
    device_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("gate_device.id"), index=True)
    external_event_id: Mapped[str] = mapped_column(String(120))
    subject_ref: Mapped[str | None] = mapped_column(String(120))
    person_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("person.id"), index=True)
    direction: Mapped[str] = mapped_column(String(4))  # in | out
    event_type: Mapped[str] = mapped_column(String(16))  # attempt | granted | passed | denied
    method: Mapped[str] = mapped_column(String(16), default="face")  # face | card | guard | manual
    occurred_at: Mapped[datetime] = ts(False)
    received_at: Mapped[datetime] = created()
    source: Mapped[str] = mapped_column(String(16), default="device")  # device | manual | paper
    recorded_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    note: Mapped[str | None] = mapped_column(String(300))
    permit_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    visit_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    result: Mapped[dict | None] = mapped_column(JSONType)


class PresenceCheck(Base):
    """Ручная сверка дежурного «внутри/отсутствует» с основанием (DASH-03)."""
    __tablename__ = "presence_check"
    id: Mapped[uuid.UUID] = pk()
    student_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("person.id"), index=True)
    state: Mapped[str] = mapped_column(String(10))  # inside | absent
    occurred_at: Mapped[datetime] = ts(False)
    basis: Mapped[str] = mapped_column(String(300))
    recorded_by: Mapped[uuid.UUID] = mapped_column(Uuid)
    created_at: Mapped[datetime] = created()


class EmploymentEvent(Base):
    __tablename__ = "employment_event"
    id: Mapped[uuid.UUID] = pk()
    external_event_id: Mapped[str] = mapped_column(String(120), unique=True)
    employment_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("employment.id"))
    status: Mapped[str] = mapped_column(String(16))  # terminated | hired
    effective_at: Mapped[datetime] = ts(False)
    responsible_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    received_at: Mapped[datetime] = created()
    processed_at: Mapped[datetime | None] = ts()


class RevocationTask(Base):
    """Задача отключения доступа (HR-01, HR-02)."""
    __tablename__ = "revocation_task"
    id: Mapped[uuid.UUID] = pk()
    employment_event_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("employment_event.id"), unique=True)
    person_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("person.id"))
    status: Mapped[str] = mapped_column(String(24), default="pending")  # pending|sent|confirmed|manual_check
    template_removed_at: Mapped[datetime | None] = ts()
    template_removed_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    it_task_done_at: Mapped[datetime | None] = ts()
    created_at: Mapped[datetime] = created()
    escalated_at: Mapped[datetime | None] = ts()
    closed_at: Mapped[datetime | None] = ts()


class RevocationItem(Base):
    """Подтверждение по каждому терминалу: исполнитель и время обязательны (HR-02)."""
    __tablename__ = "revocation_item"
    __table_args__ = (UniqueConstraint("task_id", "device_id"),)
    id: Mapped[uuid.UUID] = pk()
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("revocation_task.id"), index=True)
    device_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("gate_device.id"))
    status: Mapped[str] = mapped_column(String(24), default="pending")  # pending|sent|confirmed|manual_check
    sent_at: Mapped[datetime | None] = ts()
    confirmed_at: Mapped[datetime | None] = ts()
    confirmed_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    method: Mapped[str | None] = mapped_column(String(20))  # device | operator


class Trip(Base, Versioned):
    __tablename__ = "trip"
    id: Mapped[uuid.UUID] = pk()
    initiator_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("person.id"))
    current_version: Mapped[int] = mapped_column(Integer, default=1)
    # draft|review|approved|departed|returned|closed|cancelled
    status: Mapped[str] = mapped_column(String(16), default="draft")
    departed_at: Mapped[datetime | None] = ts()
    closed_at: Mapped[datetime | None] = ts()
    created_at: Mapped[datetime] = created()


class TripVersion(Base):
    __tablename__ = "trip_version"
    __table_args__ = (UniqueConstraint("trip_id", "version"),)
    id: Mapped[uuid.UUID] = pk()
    trip_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("trip.id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    topic: Mapped[str] = mapped_column(String(200))
    goal: Mapped[str] = mapped_column(Text)
    scenes: Mapped[str | None] = mapped_column(Text)
    audience: Mapped[str | None] = mapped_column(String(200))
    adult_content: Mapped[str] = mapped_column(String(16), default="no")  # no | yes | needs_review
    script_url: Mapped[str | None] = mapped_column(String(400))
    location: Mapped[str] = mapped_column(String(300))
    transport: Mapped[str | None] = mapped_column(String(200))
    schedule: Mapped[str | None] = mapped_column(Text)
    meeting_point: Mapped[str | None] = mapped_column(String(200))
    depart_at: Mapped[datetime] = ts(False)
    return_at: Mapped[datetime] = ts(False)
    handover: Mapped[str | None] = mapped_column(String(300))  # откуда и кому передаётся ребёнок
    organizer_contacts: Mapped[str | None] = mapped_column(String(300))
    escort_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("person.id"))
    deputy_escort_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("person.id"))
    coordinator_ok_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    content_cleared_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    deputy_approved_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    nurse_ready_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    order_number: Mapped[str | None] = mapped_column(String(60))
    order_date: Mapped[date | None] = mapped_column(Date)
    order_file_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = created()
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid)


class TripParticipant(Base):
    __tablename__ = "trip_participant"
    __table_args__ = (UniqueConstraint("trip_id", "student_id"),)
    id: Mapped[uuid.UUID] = pk()
    trip_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("trip.id"), index=True)
    student_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("person.id"))
    removed_at: Mapped[datetime | None] = ts()
    nurse_ready: Mapped[bool] = mapped_column(Boolean, default=False)


class TripConsent(Base):
    """Согласие по участнику и версии; участие и публикация изображения — раздельно (TRIP-03)."""
    __tablename__ = "trip_consent"
    __table_args__ = (UniqueConstraint("participant_id", "trip_version", "purpose", "guardian_id"),)
    id: Mapped[uuid.UUID] = pk()
    participant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("trip_participant.id"), index=True)
    trip_version: Mapped[int] = mapped_column(Integer)
    purpose: Mapped[str] = mapped_column(String(20))  # participation | image
    guardian_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("person.id"))
    decision: Mapped[str] = mapped_column(String(10))  # granted | declined | revoked
    accepted_text: Mapped[str] = mapped_column(Text)
    at: Mapped[datetime] = created()
    reauth_at: Mapped[datetime | None] = ts()


class TripCheck(Base):
    """Поимённые отметки сопровождающего: сбор, площадка, возвращение, передача (TRIP-05)."""
    __tablename__ = "trip_check"
    __table_args__ = (UniqueConstraint("participant_id", "stage"),)
    id: Mapped[uuid.UUID] = pk()
    participant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("trip_participant.id"), index=True)
    stage: Mapped[str] = mapped_column(String(16))  # gathered | on_site | returned | handed_over
    at: Mapped[datetime] = created()
    by_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    note: Mapped[str | None] = mapped_column(String(300))


class TripLog(Base):
    __tablename__ = "trip_log"
    id: Mapped[uuid.UUID] = pk()
    trip_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("trip.id"), index=True)
    at: Mapped[datetime] = created()
    actor_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    action: Mapped[str] = mapped_column(String(40))
    note: Mapped[str | None] = mapped_column(Text)
