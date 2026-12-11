"""Проекты, работы, оценки и портфолио (PROJ-01..03, PORT-01..02)."""
import hashlib
import os
import uuid
from datetime import date

from sqlalchemy import select, or_
from sqlalchemy.orm import Session

from .. import clock
from ..config import get_settings
from ..errors import not_found, forbidden, invalid, conflict
from ..models import (Project, ProjectTeacher, ProjectMember, Milestone, Submission, SubmissionVersion, Rubric,
                      Criterion, Score, PortfolioEntry, FileAsset, Person, ClassMembership)
from ..security import Actor, class_of
from .common import audit, emit, notify, check_version, bump

STAGES = ["proposal", "agreement", "work", "review", "rework", "completion"]
STAGE_TITLES = {"proposal": "Предложение", "agreement": "Согласование", "work": "Работа", "review": "Проверка",
                "rework": "Доработка", "completion": "Завершение"}


def save_file(db: Session, owner_id, filename: str, content_type: str, data: bytes, classification="school",
              version=1) -> FileAsset:
    d = get_settings().file_storage_dir
    os.makedirs(d, exist_ok=True)
    fid = uuid.uuid4()
    path = os.path.join(d, str(fid))
    with open(path, "wb") as f:
        f.write(data)
    fa = FileAsset(id=fid, owner_id=owner_id, filename=filename, content_type=content_type, size=len(data),
                   sha256=hashlib.sha256(data).hexdigest(), storage_path=path, classification=classification,
                   version=version, created_at=clock.now())
    db.add(fa)
    db.flush()
    return fa


def teachers(db, project_id):
    return db.scalars(select(ProjectTeacher).where(ProjectTeacher.project_id == project_id)).all()


def members(db, project_id):
    return db.scalars(select(ProjectMember).where(ProjectMember.project_id == project_id)).all()


def role_in(db: Session, actor: Actor, p: Project) -> str | None:
    t = {x.teacher_id: x for x in teachers(db, p.id)}
    if actor.id in t:
        return "lead" if t[actor.id].is_lead else "teacher"
    if actor.id in {m.student_id for m in members(db, p.id)}:
        return "member"
    if actor.any("deputy", "admin", "coordinator"):
        return "admin"
    return None


def get(db: Session, actor: Actor, pid) -> tuple[Project, str]:
    p = db.get(Project, pid)
    r = role_in(db, actor, p) if p else None
    if not r:
        raise not_found()
    return p, r


def create(db: Session, actor: Actor, data: dict) -> Project:
    """Ученик регистрирует инициативу или учитель создаёт задание (PROJ-01)."""
    if not data.get("title") or not data.get("goal") or not data.get("leadTeacherId"):
        raise invalid("Укажите название, цель и ведущего педагога", {"title": "required"})
    origin = "student" if actor.person.kind == "student" else "teacher"
    p = Project(title=data["title"], goal=data["goal"], origin=origin, opportunity_id=data.get("opportunityId"),
                subjects=data.get("subjects") or [], starts_on=clock.today_local(),
                due_on=date.fromisoformat(data["dueOn"]) if data.get("dueOn") else None, created_by=actor.id,
                created_at=clock.now())
    db.add(p)
    db.flush()
    db.add(ProjectTeacher(project_id=p.id, teacher_id=data["leadTeacherId"], is_lead=True,
                          subject=(data.get("subjects") or [None])[0]))
    for co in data.get("coTeachers", []):
        db.add(ProjectTeacher(project_id=p.id, teacher_id=co["id"], subject=co.get("subject")))
    for m in data.get("members", []):
        db.add(ProjectMember(project_id=p.id, student_id=m["id"], role=m.get("role", "участник"),
                             joined_on=clock.today_local()))
    if origin == "student" and actor.id not in {m["id"] for m in data.get("members", [])}:
        db.add(ProjectMember(project_id=p.id, student_id=actor.id, role="автор идеи", joined_on=clock.today_local()))
    db.flush()
    notify(db, [data["leadTeacherId"]], "project", "Новый проект ожидает согласования", f"/projects/{p.id}",
           "project", p.id)
    return p


def add_member(db: Session, actor: Actor, pid, student_id, role: str, contribution: str | None = None):
    p, r = get(db, actor, pid)
    if r not in ("lead", "teacher", "admin"):
        raise forbidden()
    m = ProjectMember(project_id=p.id, student_id=student_id, role=role, contribution=contribution,
                      joined_on=clock.today_local())
    db.add(m)
    return m


def add_milestone(db: Session, actor: Actor, pid, data: dict) -> Milestone:
    p, r = get(db, actor, pid)
    if r not in ("lead", "teacher", "admin"):
        raise forbidden()
    if data.get("stage") not in STAGES:
        raise invalid("Неизвестный этап", {"stage": "enum"})
    m = Milestone(project_id=p.id, stage=data["stage"], title=data["title"], expected_result=data["expectedResult"],
                  required=bool(data.get("required", True)), due_on=date.fromisoformat(data["dueOn"]),
                  assignee_id=data.get("assigneeId"), due_history=[])
    db.add(m)
    db.flush()
    return m


def move_due(db: Session, actor: Actor, milestone_id, new_due: str, reason: str):
    """Перенос срока сохраняет причину и прежнюю дату (PROJ-02)."""
    m = db.get(Milestone, milestone_id)
    if not m:
        raise not_found()
    p, r = get(db, actor, m.project_id)
    if r not in ("lead", "teacher", "admin"):
        raise forbidden()
    if not reason:
        raise invalid("Укажите причину переноса", {"reason": "required"})
    m.due_history = (m.due_history or []) + [{"old": str(m.due_on), "new": new_due, "reason": reason,
                                              "by": str(actor.id), "at": clock.now().isoformat()}]
    m.due_on = date.fromisoformat(new_due)
    return m


def accept_milestone(db: Session, actor: Actor, milestone_id):
    m = db.get(Milestone, milestone_id)
    if not m:
        raise not_found()
    p, r = get(db, actor, m.project_id)
    if r not in ("lead", "teacher"):
        raise forbidden()
    m.accepted_at, m.accepted_by = clock.now(), actor.id
    return m


def progress(db: Session, p: Project) -> dict:
    ms = db.scalars(select(Milestone).where(Milestone.project_id == p.id).order_by(Milestone.due_on)).all()
    req = [m for m in ms if m.required]
    done = [m for m in req if m.accepted_at]
    today = clock.today_local()
    overdue = [m for m in ms if not m.accepted_at and m.due_on < today]
    upcoming = next((m for m in ms if not m.accepted_at and m.due_on >= today), None)
    last = max((m.last_student_action_at for m in ms if m.last_student_action_at), default=None)
    return {"percent": round(100 * len(done) / len(req)) if req else 0, "overdue": overdue, "next": upcoming,
            "lastStudentAction": last, "milestones": ms}


def submit(db: Session, actor: Actor, pid, data: dict, file: tuple | None = None) -> SubmissionVersion:
    """POST /projects/{id}/submissions — новая версия работы (PROJ-03)."""
    p, r = get(db, actor, pid)
    if r != "member":
        raise forbidden()
    sub = db.get(Submission, data["submissionId"]) if data.get("submissionId") else None
    if sub and sub.project_id != p.id:
        raise not_found()
    if not sub:
        if data.get("kind") not in ("script", "video", "photo", "presentation", "link"):
            raise invalid("Укажите тип работы", {"kind": "enum"})
        sub = Submission(project_id=p.id, title=data.get("title") or "Работа", kind=data["kind"],
                         is_group=bool(data.get("isGroup", True)), created_at=clock.now())
        db.add(sub)
        db.flush()
    if not file and not data.get("url"):
        raise invalid("Приложите файл или ссылку на разрешённое хранилище", {"file": "required"})
    last = db.scalar(select(SubmissionVersion.version).where(SubmissionVersion.submission_id == sub.id)
                     .order_by(SubmissionVersion.version.desc()).limit(1)) or 0
    fa = save_file(db, actor.id, *file, version=last + 1) if file else None
    v = SubmissionVersion(submission_id=sub.id, version=last + 1, author_id=actor.id, file_id=fa.id if fa else None,
                          url=data.get("url"), access=data.get("access", "school"),
                          has_other_children=bool(data.get("hasOtherChildren")), created_at=clock.now())
    db.add(v)
    for m in db.scalars(select(Milestone).where(Milestone.project_id == p.id)):
        m.last_student_action_at = clock.now()
    db.flush()
    notify(db, [t.teacher_id for t in teachers(db, p.id)], "project", "Новая версия работы", f"/projects/{p.id}",
           "project", p.id)
    return v


def feedback(db: Session, actor: Actor, version_id, text: str, status: str):
    v = db.get(SubmissionVersion, version_id)
    if not v:
        raise not_found()
    sub = db.get(Submission, v.submission_id)
    p, r = get(db, actor, sub.project_id)
    if r not in ("lead", "teacher"):
        raise forbidden()
    if status not in ("returned", "accepted"):
        raise invalid("Неверный статус", {"status": "enum"})
    v.feedback, v.status = text, status
    return v


def score(db: Session, actor: Actor, version_id, data: dict) -> Score:
    """POST /submissions/{id}/scores. Несколько педагогов оценивают свои критерии (PROJ-03)."""
    v = db.get(SubmissionVersion, version_id)
    if not v:
        raise not_found()
    sub = db.get(Submission, v.submission_id)
    p, r = get(db, actor, sub.project_id)
    if r not in ("lead", "teacher"):
        raise forbidden()
    crit = db.get(Criterion, data.get("criterionId"))
    if not crit:
        raise invalid("Критерий не найден", {"criterionId": "not_found"})
    pt = db.scalar(select(ProjectTeacher).where(ProjectTeacher.project_id == p.id,
                                                ProjectTeacher.teacher_id == actor.id))
    rub = db.get(Rubric, crit.rubric_id)
    if pt.subject and rub.subject != pt.subject and not pt.is_lead:
        raise forbidden("Педагог оценивает критерии своего предмета")
    try:
        student_id = uuid.UUID(str(data.get("studentId")))
    except ValueError:
        raise not_found()
    if student_id not in {m.student_id for m in members(db, p.id)}:
        raise not_found()
    pts = float(data.get("points"))
    if pts < 0 or pts > crit.scale_max:
        raise invalid("Балл вне шкалы", {"points": "range"})
    prev = db.scalar(select(Score).where(Score.student_id == student_id, Score.criterion_id == crit.id,
                                         Score.submission_version_id == v.id, Score.superseded_by.is_(None)))
    if prev and p.result_published_at and not data.get("correctionReason"):
        raise invalid("Исправление опубликованной оценки требует основания", {"correctionReason": "required"})
    s = Score(student_id=student_id, criterion_id=crit.id, submission_version_id=v.id, reviewer_id=actor.id,
              points=pts, comment=data.get("comment"), is_group=bool(data.get("isGroup")),
              correction_reason=data.get("correctionReason"), created_at=clock.now())
    db.add(s)
    db.flush()
    if prev:
        prev.superseded_by = s.id  # исправление сохраняет предыдущую оценку и основание
        audit(db, actor.id, "score.corrected", "score", s.id)
    audit(db, actor.id, "score.created", "score", s.id)
    return s


def publish_result(db: Session, actor: Actor, pid, summary: str):
    p, r = get(db, actor, pid)
    if r != "lead":
        raise forbidden("Итог публикует ведущий педагог")
    p.result_published_at, p.result_summary, p.status = clock.now(), summary, "completed"
    bump(p)
    emit(db, "ProjectResultPublished", "project", p.id, p.row_version)
    return p


def set_status(db: Session, actor: Actor, pid, status: str):
    p, r = get(db, actor, pid)
    if r not in ("lead", "teacher"):
        raise forbidden()
    if status not in ("proposal", "agreed", "in_work", "review", "rework", "completed"):
        raise invalid("Неверный статус", {"status": "enum"})
    p.status = status
    bump(p)
    return p


def scores_for(db: Session, version_id, student_id=None, current_only=True):
    q = select(Score).where(Score.submission_version_id == version_id)
    if student_id:
        q = q.where(Score.student_id == student_id)
    if current_only:
        q = q.where(Score.superseded_by.is_(None))
    return db.scalars(q).all()


# ------------------------------- Портфолио -------------------------------
def add_to_portfolio(db: Session, actor: Actor, submission_id, reflection: str | None):
    sub = db.get(Submission, submission_id)
    if not sub:
        raise not_found()
    p, r = get(db, actor, sub.project_id)
    if r != "member":
        raise forbidden()
    versions = db.scalars(select(SubmissionVersion).where(SubmissionVersion.submission_id == sub.id)
                          .order_by(SubmissionVersion.version)).all()
    e = db.scalar(select(PortfolioEntry).where(PortfolioEntry.student_id == actor.id,
                                               PortfolioEntry.submission_id == sub.id))
    if not e:
        e = PortfolioEntry(student_id=actor.id, submission_id=sub.id, subject=(p.subjects or [None])[0],
                           year=_year(p.starts_on))
        db.add(e)
    e.reflection = reflection
    e.shown_version_id = versions[-1].id if versions else None
    e.compare_version_id = versions[0].id if len(versions) > 1 else None
    db.flush()
    return e


def _year(d):
    d = d or clock.today_local()
    y = d.year if d.month >= 8 else d.year - 1
    return f"{y}-{y + 1}"


def approve_for_family(db: Session, actor: Actor, entry_id, version_id=None):
    """Учитель утверждает работу для показа семье; медиа с другими детьми — проверка прав (PORT-01)."""
    e = db.get(PortfolioEntry, entry_id)
    if not e:
        raise not_found()
    sub = db.get(Submission, e.submission_id)
    p, r = get(db, actor, sub.project_id)
    if r not in ("lead", "teacher"):
        raise forbidden()
    v = db.get(SubmissionVersion, version_id or e.shown_version_id)
    if v.has_other_children and not v.media_rights_ok:
        raise conflict("media_rights", "В работе есть другие дети: подтвердите права показа для аудитории семьи")
    e.shown_version_id = v.id
    e.family_approved_by, e.family_approved_at = actor.id, clock.now()
    v.access = "family_ok"
    return e


def can_view_portfolio(db: Session, actor: Actor, student_id) -> bool:
    if actor.id == student_id or student_id in actor.child_ids:
        return True
    cid = class_of(db, student_id)
    if cid and actor.has("homeroom", "class", cid):
        return True
    return actor.any("deputy", "admin")


def portfolio(db: Session, actor: Actor, student_id) -> list[dict]:
    """Родитель видит только разрешённые работы своего ребёнка, без чужих индивидуальных оценок."""
    if not can_view_portfolio(db, actor, student_id):
        raise not_found()
    family = student_id in actor.child_ids and actor.id != student_id
    entries = db.scalars(select(PortfolioEntry).where(PortfolioEntry.student_id == student_id)).all()
    out = []
    for e in entries:
        if family and not e.family_approved_at:
            continue
        sub = db.get(Submission, e.submission_id)
        proj = db.get(Project, sub.project_id)
        shown = db.get(SubmissionVersion, e.shown_version_id) if e.shown_version_id else None
        cmp_v = db.get(SubmissionVersion, e.compare_version_id) if e.compare_version_id and not family else None
        own_scores = []
        if shown:
            for s in scores_for(db, shown.id, student_id):
                c = db.get(Criterion, s.criterion_id)
                own_scores.append({"criterion": c.name, "points": float(s.points), "scale": c.scale_max,
                                   "comment": s.comment, "isGroup": s.is_group})
        member = db.scalar(select(ProjectMember).where(ProjectMember.project_id == proj.id,
                                                       ProjectMember.student_id == student_id))
        file = db.get(FileAsset, shown.file_id) if shown and shown.file_id else None
        out.append({"entryId": str(e.id), "project": proj.title, "subject": e.subject, "year": e.year,
                    "submission": sub.title, "role": member.role if member else None,
                    "shownVersion": shown.version if shown else None,
                    "compareVersion": cmp_v.version if cmp_v else None, "scores": own_scores,
                    "reflection": e.reflection, "familyApproved": bool(e.family_approved_at),
                    "fileId": str(file.id) if file else None, "archive": file.archive_status if file else None,
                    "url": shown.url if shown else None})
    return out


def progress_series(db: Session, student_id) -> list[dict]:
    """Прогресс по повторным наблюдениям одной версии критерия и шкалы (PORT-02)."""
    rows = db.execute(select(Score, Criterion, SubmissionVersion, Submission)
                      .join(Criterion, Criterion.id == Score.criterion_id)
                      .join(SubmissionVersion, SubmissionVersion.id == Score.submission_version_id)
                      .join(Submission, Submission.id == SubmissionVersion.submission_id)
                      .where(Score.student_id == student_id, Score.superseded_by.is_(None))
                      .order_by(Score.created_at)).all()
    series = {}
    for s, c, v, sub in rows:
        key = (c.code, c.scale_version)
        series.setdefault(key, {"criterion": c.name, "scaleVersion": c.scale_version, "scale": c.scale_max,
                                "points": []})["points"].append(
            {"at": s.created_at, "points": float(s.points), "work": sub.title, "version": v.version})
    out = []
    for item in series.values():
        item["note"] = "Одна оценённая работа" if len(item["points"]) == 1 else None
        out.append(item)
    return out


def archive_file(db: Session, actor: Actor, file_id, allow_copy: bool):
    """Утверждённый результат сохраняется в школьном архиве РК; при запрете копирования — «только ссылка»."""
    fa = db.get(FileAsset, file_id)
    if not fa:
        raise not_found()
    if not actor.any("deputy", "admin", "teacher"):
        raise forbidden()
    fa.archive_status = "archived" if allow_copy and fa.storage_path else "link_only"
    fa.owner_id = None  # материалы принадлежат школе — открываются после увольнения автора
    audit(db, actor.id, "file.archived", "file", fa.id, status=fa.archive_status)
    return fa
