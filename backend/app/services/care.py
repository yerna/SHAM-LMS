"""Адресные планы помощи (CARE-01..04). Данные — в отдельной БД; файлы зашифрованы отдельным ключом."""
import base64
import hashlib
import os
import secrets
import uuid
from datetime import date, timedelta

from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import clock
from ..config import get_settings
from ..errors import not_found, forbidden, invalid, conflict
from ..models import Lesson, Trip, Person, ClassMembership
from ..models.care import CarePlan, CarePlanVersion, CareAck, CareTask, CareAudit, CareInvite, CareFile
from ..security import Actor, class_of, hash_token
from .common import notify, people_with_role
from .schedule import lesson_students, teacher_can_access_lesson


def _fernet() -> Fernet:
    s = get_settings()
    key = s.care_encryption_key
    if not key:
        if not s.is_test_mode:
            raise RuntimeError("CARE_ENCRYPTION_KEY обязателен в рабочем режиме")
        key = base64.urlsafe_b64encode(hashlib.sha256(("care:" + s.secret_key).encode()).digest()).decode()
    return Fernet(key)


def store_file(cdb: Session, filename: str, content_type: str, data: bytes, uploaded_by: str) -> CareFile:
    d = get_settings().care_storage_dir
    os.makedirs(d, exist_ok=True)
    fid = uuid.uuid4()
    path = os.path.join(d, f"{fid}.bin")
    with open(path, "wb") as f:
        f.write(_fernet().encrypt(data))
    cf = CareFile(id=fid, filename=filename, content_type=content_type, sha256=hashlib.sha256(data).hexdigest(),
                  size=len(data), storage_path=path, uploaded_by=uploaded_by, created_at=clock.now())
    cdb.add(cf)
    cdb.flush()
    return cf


def read_file(cf: CareFile) -> bytes:
    with open(cf.storage_path, "rb") as f:
        return _fernet().decrypt(f.read())


def plan_for(cdb: Session, student_id, create=False) -> CarePlan | None:
    p = cdb.scalar(select(CarePlan).where(CarePlan.student_id == student_id))
    if not p and create:
        p = CarePlan(student_id=student_id, created_at=clock.now())
        cdb.add(p)
        cdb.flush()
    return p


def published(cdb: Session, plan: CarePlan) -> CarePlanVersion | None:
    if not plan or not plan.current_version:
        return None
    return cdb.scalar(select(CarePlanVersion).where(CarePlanVersion.plan_id == plan.id,
                                                    CarePlanVersion.version == plan.current_version))


def students_with_plan(cdb: Session, student_ids) -> set:
    """Для журнала урока — только указатель на наличие действующей выдержки (ARCH-01)."""
    ids = list(student_ids)
    if not ids:
        return set()
    return set(cdb.scalars(select(CarePlan.student_id).where(CarePlan.student_id.in_(ids),
                                                             CarePlan.current_version.is_not(None))))


def _audit(cdb, actor_id, action, plan=None, version=None, basis=None, allowed=True):
    cdb.add(CareAudit(actor_id=actor_id, action=action, plan_id=plan.id if plan else None,
                      version_id=version.id if version else None, basis=basis, allowed=allowed, at=clock.now()))


def _ctx_id(context: str | None):
    """Разбирает контекст вида lesson:<uuid> / trip:<uuid>; некорректный — как отсутствующий."""
    try:
        return uuid.UUID(context.split(":", 1)[1]) if context and ":" in context else None
    except ValueError:
        return None


def access_basis(db: Session, actor: Actor, student_id, context: str | None) -> str | None:
    """Доступ вычисляется для сотрудника и события (ARCH-01). Охрана, родители класса — без доступа."""
    if actor.has("nurse"):
        return "nurse"
    cid_ = _ctx_id(context)
    if cid_ and context.startswith("lesson:"):
        lesson = db.get(Lesson, cid_)
        if lesson and teacher_can_access_lesson(actor, lesson) and \
                student_id in {s.id for s in lesson_students(db, lesson)}:
            return context
    if cid_ and context.startswith("trip:"):
        from . import trips as trips_svc
        trip = db.get(Trip, cid_)
        if trip and trips_svc.is_escort(db, actor, trip) and \
                student_id in {p.student_id for p in trips_svc.eligible(db, trip)}:
            return context
    cid = class_of(db, student_id)
    if cid and actor.has("homeroom", "class", cid):
        return "homeroom"
    return None


def read_brief(db: Session, cdb: Session, actor: Actor, student_id, context: str | None) -> dict:
    """GET /care/briefs/{studentId}: проверка назначения и событие аудита (§16)."""
    plan = plan_for(cdb, student_id)
    v = published(cdb, plan)
    basis = access_basis(db, actor, student_id, context)
    if not v or not basis:
        _audit(cdb, actor.id, "brief.denied", plan, v, context, allowed=False)
        cdb.commit()
        raise not_found()
    _audit(cdb, actor.id, "brief.read", plan, v, basis)
    expired = v.review_due < clock.today_local()
    ack = None
    if _ctx_id(context):
        ack = cdb.scalar(select(CareAck).where(CareAck.version_id == v.id, CareAck.staff_id == actor.id,
                                               CareAck.context_id == _ctx_id(context)))
    show_dx = bool(v.diagnosis and actor.id and str(actor.id) in (v.diagnosis_reader_ids or []))
    if show_dx:
        _audit(cdb, actor.id, "diagnosis.read", plan, v, basis)
    cdb.commit()
    s = db.get(Person, student_id)
    nurse = people_with_role(db, "nurse")
    return {"studentId": str(student_id), "student": s.full_name, "version": v.version, "versionId": str(v.id),
            "signs": v.signs, "actions": v.actions, "suppliesLocation": v.supplies_location,
            "authorizedPersons": v.authorized_persons, "emergencyContacts": v.emergency_contacts,
            "reviewDue": v.review_due, "expired": expired, "diagnosis": v.diagnosis if show_dx else None,
            "nurseContact": ", ".join(db.get(Person, n).full_name for n in nurse),
            "acknowledged": bool(ack and ack.instruction_read), "suppliesStatus": ack.supplies_checked if ack else None,
            "basis": basis}


def acknowledge(db: Session, cdb: Session, actor: Actor, student_id, context: str, read: bool, supplies: str):
    """«Инструкцию прочитал», «Местонахождение принадлежностей проверил» или «Не найдено» (CARE-03)."""
    if supplies not in ("ok", "not_found"):
        raise invalid("Отметьте принадлежности", {"supplies": "enum"})
    if not context or ":" not in context:
        raise invalid("Ознакомление привязано к уроку или выезду", {"context": "required"})
    basis = access_basis(db, actor, student_id, context)
    plan = plan_for(cdb, student_id)
    v = published(cdb, plan)
    if not basis or not v:
        raise not_found()
    ctype, cid = context.split(":", 1)
    ack = cdb.scalar(select(CareAck).where(CareAck.version_id == v.id, CareAck.staff_id == actor.id,
                                           CareAck.context_id == uuid.UUID(cid)))
    if not ack:
        ack = CareAck(version_id=v.id, staff_id=actor.id, context_type=ctype, context_id=uuid.UUID(cid),
                      instruction_read=read, supplies_checked=supplies, at=clock.now())
        cdb.add(ack)
    else:
        ack.instruction_read, ack.supplies_checked, ack.at = read, supplies, clock.now()
    _audit(cdb, actor.id, f"brief.ack.{supplies}", plan, v, basis)
    if supplies == "not_found":
        cdb.add(CareTask(plan_id=plan.id, kind="supplies_not_found", raised_by=actor.id,
                         context_id=uuid.UUID(cid), created_at=clock.now()))
        # Нейтральное уведомление в основной БД — без медицинских сведений
        notify(db, people_with_role(db, "nurse") + people_with_role(db, "duty"), "care",
               "Требуется помощь: принадлежности по плану не найдены", "/nurse", "care_plan", plan.id,
               ack_required=True)
    cdb.commit()
    return ack


def create_version(db: Session, cdb: Session, actor: Actor, student_id, data: dict, file: tuple | None,
                   source="guardian_document", uploaded_by: str | None = None) -> CarePlanVersion:
    """Медработник вносит документ врача (альтернативный путь CARE-01) или врач по приглашению."""
    if source == "guardian_document" and not actor.has("nurse"):
        raise forbidden()
    s = db.get(Person, student_id)
    if not s or s.kind != "student":
        raise not_found()
    for req in ("author", "documentDate", "reviewDue", "signs", "actions", "suppliesLocation", "authorizedPersons",
                "emergencyContacts"):
        if not data.get(req):
            raise invalid("Заполните обязательные поля плана", {req: "required"})
    plan = plan_for(cdb, student_id, create=True)
    last = cdb.scalar(select(CarePlanVersion.version).where(CarePlanVersion.plan_id == plan.id)
                      .order_by(CarePlanVersion.version.desc()).limit(1)) or 0
    cf = store_file(cdb, *file, uploaded_by or (actor.person.full_name if actor else "врач")) if file else None
    readers = data.get("diagnosisReaderIds") or []
    v = CarePlanVersion(plan_id=plan.id, version=last + 1, source=source, source_file_id=cf.id if cf else None,
                        author=data["author"], document_date=date.fromisoformat(str(data["documentDate"])),
                        review_due=date.fromisoformat(str(data["reviewDue"])), signs=data["signs"],
                        actions=data["actions"], supplies_location=data["suppliesLocation"],
                        authorized_persons=data["authorizedPersons"], emergency_contacts=data["emergencyContacts"],
                        diagnosis=data.get("diagnosis") or None, diagnosis_reader_ids=[str(r) for r in readers],
                        status="draft", created_at=clock.now())
    cdb.add(v)
    cdb.flush()
    _audit(cdb, actor.id if actor else uuid.UUID(int=0), "version.created", plan, v, source)
    return v


def publish(db: Session, cdb: Session, actor: Actor, version_id) -> CarePlanVersion:
    """Публикация педагогической карточки требует подтверждения медработника (CARE-01)."""
    if not actor.has("nurse"):
        raise forbidden()
    v = cdb.get(CarePlanVersion, version_id)
    if not v:
        raise not_found()
    if v.status != "draft":
        raise conflict("invalid_state")
    plan = cdb.get(CarePlan, v.plan_id)
    prev = published(cdb, plan)
    if prev:
        prev.status = "superseded"
    v.status, v.verified_by, v.published_at = "published", actor.id, clock.now()
    plan.current_version = v.version
    _audit(cdb, actor.id, "version.published", plan, v, "nurse")
    cdb.flush()
    return v


def create_invite(db: Session, cdb: Session, actor: Actor, student_id, doctor_name: str, doctor_license: str):
    if not actor.has("nurse"):
        raise forbidden()
    plan = plan_for(cdb, student_id, create=True)
    token, code = secrets.token_urlsafe(24), f"{secrets.randbelow(10**6):06d}"
    inv = CareInvite(plan_id=plan.id, doctor_name=doctor_name, doctor_license=doctor_license,
                     token_hash=hash_token(token), check_code_hash=hash_token(code),
                     expires_at=clock.now() + timedelta(days=7), created_by=actor.id)
    cdb.add(inv)
    _audit(cdb, actor.id, "invite.created", plan, None, "nurse")
    cdb.flush()
    # Код проверки личности передаётся врачу отдельным подтверждённым каналом (в тестовом режиме — показывается).
    return inv, token, code


def doctor_upload(db: Session, cdb: Session, token: str, code: str, license_no: str, data: dict, file: tuple):
    inv = cdb.scalar(select(CareInvite).where(CareInvite.token_hash == hash_token(token)))
    if not inv or inv.used_at or inv.expires_at < clock.now():
        raise not_found()
    if inv.check_code_hash != hash_token(code) or inv.doctor_license != license_no:
        raise forbidden("Проверка личности и полномочий не пройдена")
    plan = cdb.get(CarePlan, inv.plan_id)
    v = create_version(db, cdb, None, plan.student_id, {**data, "author": inv.doctor_name}, file,
                       source="doctor_invite", uploaded_by=f"врач {inv.doctor_name}")
    inv.used_at = clock.now()
    notify(db, people_with_role(db, "nurse"), "care", "Врач загрузил документ: требуется проверка", "/nurse")
    return v


def nurse_overview(db: Session, cdb: Session) -> list[dict]:
    out = []
    for plan in cdb.scalars(select(CarePlan)).all():
        versions = cdb.scalars(select(CarePlanVersion).where(CarePlanVersion.plan_id == plan.id)
                               .order_by(CarePlanVersion.version.desc())).all()
        tasks = cdb.scalars(select(CareTask).where(CareTask.plan_id == plan.id, CareTask.status == "open")).all()
        s = db.get(Person, plan.student_id)
        pub = published(cdb, plan)
        out.append({"plan": plan, "student": s, "versions": versions, "tasks": tasks, "published": pub,
                    "expired": bool(pub and pub.review_due < clock.today_local())})
    return out
