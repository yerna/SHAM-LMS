"""Медицинское хранилище — ОТДЕЛЬНАЯ БД (CARE-01..04, ARCH-01). Ссылки на людей — по устойчивым ID без FK."""
import uuid
from datetime import datetime, date

from sqlalchemy import Boolean, Date, ForeignKey, Integer, String, Text, UniqueConstraint, Uuid, BigInteger, LargeBinary
from sqlalchemy.orm import Mapped, mapped_column

from ..db import CareBase
from .base import pk, ts, created, JSONType


class CarePlan(CareBase):
    __tablename__ = "care_plan"
    id: Mapped[uuid.UUID] = pk()
    student_id: Mapped[uuid.UUID] = mapped_column(Uuid, unique=True)
    current_version: Mapped[int | None] = mapped_column(Integer)  # опубликованная версия
    created_at: Mapped[datetime] = created()


class CareFile(CareBase):
    """Оригинал документа врача; содержимое зашифровано отдельным ключом."""
    __tablename__ = "care_file"
    id: Mapped[uuid.UUID] = pk()
    filename: Mapped[str] = mapped_column(String(300))
    content_type: Mapped[str] = mapped_column(String(120))
    sha256: Mapped[str] = mapped_column(String(64))
    size: Mapped[int] = mapped_column(BigInteger)
    storage_path: Mapped[str] = mapped_column(String(400))
    uploaded_by: Mapped[str] = mapped_column(String(200))  # врач по приглашению / представитель / медработник
    created_at: Mapped[datetime] = created()


class CarePlanVersion(CareBase):
    __tablename__ = "care_plan_version"
    __table_args__ = (UniqueConstraint("plan_id", "version"),)
    id: Mapped[uuid.UUID] = pk()
    plan_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("care_plan.id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(20))  # doctor_invite | guardian_document
    source_file_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("care_file.id"))
    author: Mapped[str] = mapped_column(String(200))  # врач, автор документа
    document_date: Mapped[date] = mapped_column(Date)
    review_due: Mapped[date] = mapped_column(Date)
    # Педагогическая выдержка (StaffBrief)
    signs: Mapped[str] = mapped_column(Text)  # какие признаки требуют действий
    actions: Mapped[str] = mapped_column(Text)  # что делать, кого вызвать
    supplies_location: Mapped[str] = mapped_column(String(300))
    authorized_persons: Mapped[str] = mapped_column(String(300))
    emergency_contacts: Mapped[str] = mapped_column(String(300))
    diagnosis: Mapped[str | None] = mapped_column(Text)
    diagnosis_reader_ids: Mapped[list | None] = mapped_column(JSONType)  # конкретные сотрудники с правом
    status: Mapped[str] = mapped_column(String(16), default="draft")  # draft | published | superseded
    verified_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    published_at: Mapped[datetime | None] = ts()
    created_at: Mapped[datetime] = created()


class CareAck(CareBase):
    """Ознакомление перед уроком/выездом (CARE-03)."""
    __tablename__ = "care_ack"
    __table_args__ = (UniqueConstraint("version_id", "staff_id", "context_id"),)
    id: Mapped[uuid.UUID] = pk()
    version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("care_plan_version.id"), index=True)
    staff_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    context_type: Mapped[str] = mapped_column(String(10))  # lesson | trip
    context_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    instruction_read: Mapped[bool] = mapped_column(Boolean, default=False)
    supplies_checked: Mapped[str] = mapped_column(String(16))  # ok | not_found
    at: Mapped[datetime] = created()


class CareTask(CareBase):
    __tablename__ = "care_task"
    id: Mapped[uuid.UUID] = pk()
    plan_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("care_plan.id"))
    kind: Mapped[str] = mapped_column(String(30))  # supplies_not_found | review_due
    raised_by: Mapped[uuid.UUID] = mapped_column(Uuid)
    context_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(String(16), default="open")
    created_at: Mapped[datetime] = created()
    closed_at: Mapped[datetime | None] = ts()


class CareInvite(CareBase):
    """Адресное приглашение врачу для загрузки документа (CARE-01)."""
    __tablename__ = "care_invite"
    id: Mapped[uuid.UUID] = pk()
    plan_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("care_plan.id"))
    doctor_name: Mapped[str] = mapped_column(String(200))
    doctor_license: Mapped[str] = mapped_column(String(80))
    token_hash: Mapped[str] = mapped_column(String(128), unique=True)
    check_code_hash: Mapped[str] = mapped_column(String(128))
    expires_at: Mapped[datetime] = ts(False)
    used_at: Mapped[datetime | None] = ts()
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid)


class CareAudit(CareBase):
    """Журнал просмотра медицинской карточки (SEC-02)."""
    __tablename__ = "care_audit"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = created()
    actor_id: Mapped[uuid.UUID] = mapped_column(Uuid, index=True)
    action: Mapped[str] = mapped_column(String(40))
    plan_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    version_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    basis: Mapped[str | None] = mapped_column(String(120))  # lesson:<id> | trip:<id> | nurse | homeroom
    allowed: Mapped[bool] = mapped_column(Boolean, default=True)
