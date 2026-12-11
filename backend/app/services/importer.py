"""Мастер импорта: загрузка → сопоставление колонок → проверка и предпросмотр → подтверждение → отчёт.
IMP-01..03, EDU-01..04. Уникальность — источник + тип записи + внешний ID. Совпадение только имени не объединяет людей."""
import csv
import hashlib
import io
import json
import xml.etree.ElementTree as ET
from datetime import date, datetime, time, timedelta

from openpyxl import load_workbook
from sqlalchemy import select, func, or_
from sqlalchemy.orm import Session

from .. import clock
from ..errors import invalid, conflict, not_found, forbidden
from ..models import (ImportBatch, ImportChange, ExternalRef, Person, ClassGroup, ClassMembership, GuardianLink,
                      Employment, Subject, Room, Lesson, LessonChange, BellTime, StudyGroup, Opportunity)
from ..security import Actor
from .common import audit, emit, parse_dt

PROFILES = {
    "directory": "Справочник (НОБД/Excel/EduPage Agenda)",
    "edupage_timetable": "EduPage: опубликованное расписание",
    "edupage_substitutions": "EduPage: замены на дату",
    "opportunities": "Возможности (перенос трекера)",
}
SYNONYMS = {
    "directory": {
        "source": ["источник", "source"], "external_id": ["внешний id", "id", "external_id", "код", "иин_код"],
        "record_type": ["тип", "тип записи", "record_type", "type"],
        "last_name": ["фамилия", "last_name", "surname"], "first_name": ["имя", "first_name", "name"],
        "middle_name": ["отчество", "middle_name"], "class": ["класс", "class"],
        "valid_from": ["с", "период с", "valid_from", "дата начала"], "valid_to": ["по", "период по", "valid_to"],
        "position": ["должность", "назначение", "position"], "hr_id": ["кадровый id", "hr_id", "табельный номер"],
        "student_external_id": ["id ученика", "student_external_id"],
        "guardian_external_id": ["id представителя", "guardian_external_id"],
        "verification": ["статус проверки", "verification"], "email": ["почта", "email", "e-mail"],
        "phone": ["телефон", "phone"], "birth_date": ["дата рождения", "birth_date"],
        "skud_ref": ["id скуд", "skud_ref"],
    },
    "edupage_timetable": {
        "date": ["дата", "date"], "weekday": ["день", "день недели", "weekday", "day"],
        "period": ["урок", "час", "period"], "start": ["начало", "start"], "end": ["конец", "end"],
        "class": ["класс", "class"], "group": ["группа", "подгруппа", "group"],
        "subject": ["предмет", "subject"], "teacher": ["учитель", "педагог", "teacher"], "room": ["кабинет", "room"],
        "shift": ["смена", "shift"], "hours": ["часов в неделю", "нагрузка", "hours"],
    },
    "edupage_substitutions": {
        "date": ["дата", "date"], "period": ["урок", "час", "period"], "class": ["класс", "class"],
        "group": ["группа", "group"], "change_type": ["вид изменения", "тип", "change_type"],
        "new_teacher": ["заменяющий", "новый учитель", "new_teacher"], "new_period": ["новый урок", "new_period"],
        "new_room": ["новый кабинет", "new_room"], "source": ["источник", "source"],
    },
    "opportunities": {
        "external_id": ["id", "external_id"], "kind": ["вид", "kind"], "title": ["название", "title"],
        "direction": ["направление", "direction"], "organizer": ["организатор", "organizer"],
        "source_url": ["ссылка", "source_url"], "school_deadline": ["срок школы", "school_deadline"],
        "external_deadline": ["внешний срок", "external_deadline"], "grade_min": ["класс от", "grade_min"],
        "grade_max": ["класс до", "grade_max"], "status": ["статус", "status"],
    },
}
REQUIRED = {
    "directory": ["source", "external_id", "record_type"],
    "edupage_timetable": ["period", "class", "subject", "teacher"],
    "edupage_substitutions": ["date", "period", "class", "change_type"],
    "opportunities": ["external_id", "kind", "title", "organizer"],
}
WEEKDAYS = {"пн": 0, "понедельник": 0, "вт": 1, "вторник": 1, "ср": 2, "среда": 2, "чт": 3, "четверг": 3,
            "пт": 4, "пятница": 4, "сб": 5, "суббота": 5, "1": 0, "2": 1, "3": 2, "4": 3, "5": 4, "6": 5}


# ------------------------------- Разбор файлов -------------------------------
def parse_file(filename: str, content: bytes, delimiter: str | None = None, encoding: str | None = None,
               sheet: str | None = None, header_row: int = 1) -> tuple[list[str], list[dict]]:
    name = filename.lower()
    if name.endswith(".xls"):
        raise invalid("Файл .xls устарел: пересохраните его в формате .xlsx и загрузите снова", {"file": "xls"})
    if name.endswith(".xlsx"):
        wb = load_workbook(io.BytesIO(content), read_only=False, data_only=True)
        ws = wb[sheet] if sheet else wb.worksheets[0]
        rows = list(ws.iter_rows(min_row=header_row))
        if not rows:
            raise invalid("Лист пуст", {"file": "empty"})
        headers = [str(c.value).strip() if c.value is not None else "" for c in rows[0]]
        out = []
        for r in rows[1:]:
            vals = [_cell(c) for c in r]
            if not any(vals):
                continue
            out.append(dict(zip(headers, vals)))
        return headers, out
    if name.endswith(".xml"):
        return parse_asc_xml(content)
    # CSV / TXT
    enc = encoding or "utf-8"
    try:
        text = content.decode("utf-8-sig" if enc.lower().startswith("utf") else enc)
    except UnicodeDecodeError:
        raise invalid("Не удалось прочитать кодировку. Выберите Windows-1251 и проверьте предпросмотр",
                      {"encoding": "decode"})
    lines = [l for l in text.splitlines() if l.strip()]
    if not lines:
        raise invalid("Файл пуст", {"file": "empty"})
    if delimiter in (None, "", "auto"):
        delimiter = max([",", ";", "\t"], key=lambda d: lines[0].count(d))
    if delimiter == "tab":
        delimiter = "\t"
    if lines[0].count(delimiter) == 0:
        raise invalid("Это не таблица с заголовком: выберите разделитель (запятая, точка с запятой, табуляция)",
                      {"file": "free_text"})
    reader = csv.reader(io.StringIO("\n".join(lines)), delimiter=delimiter)
    rows = list(reader)
    headers = [h.strip() for h in rows[0]]
    out = []
    for r in rows[1:]:
        if len(r) != len(headers):
            out.append({"__error__": f"число колонок {len(r)} не совпадает с заголовком"})
            continue
        out.append({h: v.strip() for h, v in zip(headers, r)})
    return headers, out


def _cell(c) -> str:
    v = c.value
    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.date().isoformat() if v.time() == time(0) else v.isoformat()
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    if isinstance(v, int):
        fmt = c.number_format or ""
        if fmt and set(fmt) == {"0"} and len(fmt) > 1:
            return str(v).zfill(len(fmt))  # сохранить ведущие нули в кодах
        return str(v)
    return str(v).strip()


def parse_asc_xml(content: bytes) -> tuple[list[str], list[dict]]:
    """aSc Timetables XML → строки недельного расписания. Ключи — постоянные короткие коды, не внутренние ID."""
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        raise invalid("XML не читается", {"file": "xml"})
    def idx(tag, child):
        return {e.get("id"): e for e in root.iter(child)}
    periods = {e.get("period") or e.get("name"): e for e in root.iter("period")}
    subjects, teachers = idx("subjects", "subject"), idx("teachers", "teacher")
    classes, rooms, groups = idx("classes", "class"), idx("classrooms", "classroom"), idx("groups", "group")
    lessons = idx("lessons", "lesson")
    out = []
    for card in root.iter("card"):
        les = lessons.get(card.get("lessonid"))
        if les is None:
            continue
        days = card.get("days", "")
        wd = days.find("1") if "1" in days else None
        per = periods.get(card.get("period"))
        for cid in (les.get("classids") or "").split(","):
            cl = classes.get(cid)
            if cl is None:
                continue
            gid = (les.get("groupids") or "").split(",")[0]
            g = groups.get(gid)
            t = teachers.get((les.get("teacherids") or "").split(",")[0])
            s = subjects.get(les.get("subjectid"))
            r = rooms.get((card.get("classroomids") or "").split(",")[0])
            out.append({"weekday": str(wd + 1) if wd is not None else "", "period": card.get("period", ""),
                        "start": per.get("starttime", "") if per is not None else "",
                        "end": per.get("endtime", "") if per is not None else "",
                        "class": cl.get("name", ""),
                        "group": (g.get("name") if g is not None and g.get("entireclass") != "1" else ""),
                        "subject": (s.get("short") or s.get("name")) if s is not None else "",
                        "teacher": (t.get("short") or t.get("lastname")) if t is not None else "",
                        "room": (r.get("short") or r.get("name")) if r is not None else ""})
    headers = ["weekday", "period", "start", "end", "class", "group", "subject", "teacher", "room"]
    return headers, out


def auto_mapping(profile: str, headers: list[str]) -> dict:
    syn = SYNONYMS[profile]
    m = {}
    for h in headers:
        hl = h.lower().strip()
        for field, names in syn.items():
            if hl == field or hl in names:
                m.setdefault(field, h)
    return m


def apply_mapping(rows: list[dict], mapping: dict) -> list[dict]:
    out = []
    for r in rows:
        if "__error__" in r:
            out.append(r)
            continue
        out.append({f: (r.get(h) or "").strip() for f, h in mapping.items() if h})
    return out


# ------------------------------- Мастер -------------------------------
def upload(db: Session, actor: Actor, profile: str, filename: str, content: bytes, *, delimiter=None, encoding=None,
           sheet=None, header_row=1, mapping: dict | None = None, meta: dict | None = None,
           resolutions: dict | None = None) -> ImportBatch:
    if profile not in PROFILES:
        raise invalid("Неизвестный профиль импорта", {"profile": "enum"})
    if not actor.any("admin", "deputy") and not (profile == "opportunities" and actor.has("coordinator")):
        raise forbidden()
    lower = filename.lower()
    if any(k in lower for k in ("med", "мед", "biometr", "биометр", "permit", "разреш")):
        raise forbidden("Импорт медицинских файлов, биометрии и действующих разрешений общим мастером закрыт")
    headers, raw = parse_file(filename, content, delimiter, encoding, sheet, int(header_row or 1))
    mapping = mapping or auto_mapping(profile, headers)
    rows = apply_mapping(raw, mapping)
    meta = meta or {}
    b = ImportBatch(profile=profile, source=meta.get("source") or ("edupage" if profile.startswith("edupage") else "school"),
                    filename=filename, sha256=hashlib.sha256(content).hexdigest(), author_id=actor.id,
                    created_at=clock.now(), academic_year=meta.get("academicYear"),
                    period_from=_d(meta.get("periodFrom")), period_to=_d(meta.get("periodTo")),
                    exported_at=parse_dt(meta.get("exportedAt")), rows=rows, mapping=mapping,
                    preview={"headers": headers})
    db.add(b)
    db.flush()
    missing = [f for f in REQUIRED[profile] if f not in mapping]
    if profile == "edupage_timetable" and not ({"weekday", "date"} & set(mapping)):
        missing.append("weekday|date")
    if profile == "edupage_timetable" and "start" not in mapping and not db.scalar(select(func.count(BellTime.id))):
        missing.append("start/end (время звонков)")
    if missing:
        b.status = "rejected"
        b.reject_reason = ("В файле нет обязательных полей: " + ", ".join(missing) +
                           (". Похоже на таблицу учебной нагрузки без распределения по дням и часам — "
                            "нужен экспорт опубликованного расписания" if profile == "edupage_timetable" else ""))
        b.errors = [{"row": None, "field": f, "error": "missing_column"} for f in missing]
        return b
    stale = _stale_reason(db, b)
    if stale:
        b.status, b.reject_reason = "rejected", stale
        return b
    compute_preview(db, b, resolutions or {})
    audit(db, actor.id, "import.previewed", "import_batch", b.id, profile=profile, sha256=b.sha256)
    return b


def _d(v):
    if not v:
        return None
    return v if isinstance(v, date) else date.fromisoformat(str(v)[:10])


def _stale_reason(db: Session, b: ImportBatch) -> str | None:
    """Старый пакет не перезаписывает свежую версию (EDU-03)."""
    if b.profile not in ("edupage_timetable", "edupage_substitutions"):
        return None
    if not b.exported_at:
        return "Укажите время выгрузки из EduPage: без него нельзя проверить актуальность пакета"
    last = db.scalar(select(func.max(ImportBatch.exported_at)).where(
        ImportBatch.profile == b.profile, ImportBatch.status == "committed"))
    if last and b.exported_at < last:
        return (f"Пакет выгружен {clock.local(b.exported_at):%d.%m.%Y %H:%M}, а уже принята более свежая выгрузка "
                f"{clock.local(last):%d.%m.%Y %H:%M}. Рабочая версия сохранена.")
    return None


def compute_preview(db: Session, b: ImportBatch, resolutions: dict):
    fn = {"directory": _preview_directory, "edupage_timetable": _preview_timetable,
          "edupage_substitutions": _preview_subs, "opportunities": _preview_opps}[b.profile]
    changes, errors = fn(db, b, resolutions)
    summary = {"add": 0, "update": 0, "skip": 0, "conflict": 0, "error": len(errors)}
    for c in changes:
        summary[c["action"]] = summary.get(c["action"], 0) + 1
    b.preview = {**(b.preview or {}), "changes": changes, "resolutions": resolutions}
    b.errors = errors
    b.summary = summary
    b.preview_hash = hashlib.sha256(json.dumps({"c": changes, "e": errors}, sort_keys=True, default=str)
                                    .encode()).hexdigest()


def _ref(db, source, ref_type, ext_id):
    return db.scalar(select(ExternalRef).where(ExternalRef.source == source, ExternalRef.ref_type == ref_type,
                                               ExternalRef.external_id == ext_id))


def _preview_directory(db: Session, b: ImportBatch, resolutions: dict):
    changes, errors, seen = [], [], {}
    year = b.academic_year or _academic_year()
    for i, r in enumerate(b.rows, start=1):
        if "__error__" in r:
            errors.append({"row": i, "field": None, "error": r["__error__"]})
            continue
        src, ext, rtype = r.get("source") or b.source, r.get("external_id"), (r.get("record_type") or "").lower()
        if not ext:
            errors.append({"row": i, "field": "external_id", "error": "пусто"})
            continue
        key = (src, rtype, ext)
        if key in seen:
            errors.append({"row": i, "field": "external_id", "error": f"дубликат строки {seen[key]}"})
            continue
        seen[key] = i
        if rtype not in ("student", "staff", "guardian", "guardian_link", "ученик", "сотрудник", "родитель", "связь"):
            errors.append({"row": i, "field": "record_type", "error": "неизвестный тип записи"})
            continue
        rtype = {"ученик": "student", "сотрудник": "staff", "родитель": "guardian", "связь": "guardian_link"}.get(rtype, rtype)
        try:
            vf = _d(r.get("valid_from")) if r.get("valid_from") else None
            vt = _d(r.get("valid_to")) if r.get("valid_to") else None
            bd = _d(r.get("birth_date")) if r.get("birth_date") else None
        except ValueError:
            errors.append({"row": i, "field": "valid_from", "error": "неверная дата"})
            continue
        if rtype == "guardian_link":
            sid, gid = r.get("student_external_id"), r.get("guardian_external_id")
            if not sid or not gid or not vf or r.get("verification") not in ("pending", "verified", "disputed"):
                errors.append({"row": i, "field": "guardian_link",
                               "error": "для связи нужны оба ID, срок и статус проверки"})
                continue
            changes.append({"row": i, "action": "add", "type": rtype, "key": ext, "data": r})
            continue
        if not r.get("last_name") or not r.get("first_name"):
            errors.append({"row": i, "field": "last_name", "error": "ФИО обязательно"})
            continue
        if rtype == "student" and (not r.get("class") or not vf):
            errors.append({"row": i, "field": "class", "error": "для ученика обязательны класс и период"})
            continue
        if rtype == "staff" and not r.get("position"):
            errors.append({"row": i, "field": "position", "error": "для сотрудника обязательно назначение"})
            continue
        ref = _ref(db, src, "person", ext)
        data = {k: r.get(k) for k in ("last_name", "first_name", "middle_name", "email", "phone")}
        if ref:
            p = db.get(Person, ref.entity_id)
            diff = {k: [getattr(p, k), v] for k, v in data.items() if v and (getattr(p, k) or "") != v}
            if bd and p.birth_date != bd:
                diff["birth_date"] = [str(p.birth_date), str(bd)]
            if rtype == "student":
                cur_cls = _current_class_code(db, p.id)
                if cur_cls != r["class"]:
                    diff["class"] = [cur_cls, r["class"]]
            changes.append({"row": i, "action": "update" if diff else "skip", "type": rtype, "key": ext,
                            "personId": str(p.id), "diff": diff, "data": r})
            continue
        # Новый внешний ID. Совпадение только имени не объединяет людей → требуется сверка.
        q = select(Person).where(Person.kind == rtype, func.lower(Person.last_name) == r["last_name"].lower(),
                                 func.lower(Person.first_name) == r["first_name"].lower())
        cands = db.scalars(q).all()
        res = resolutions.get(str(i))
        if cands and not res:
            changes.append({"row": i, "action": "conflict", "type": rtype, "key": ext, "data": r,
                            "candidates": [{"id": str(c.id), "name": c.full_name,
                                            "birthDate": str(c.birth_date or ""),
                                            "class": _current_class_code(db, c.id)} for c in cands],
                            "reason": "Совпадает ФИО с существующей записью: выберите «это тот же человек» или «новая запись»"})
            continue
        if res and res.startswith("match:"):
            changes.append({"row": i, "action": "update", "type": rtype, "key": ext, "personId": res[6:],
                            "diff": {"external_id": [None, ext]}, "data": r, "matched": True})
        else:
            changes.append({"row": i, "action": "add", "type": rtype, "key": ext, "data": r})
    return changes, errors


def _current_class_code(db, person_id):
    m = db.scalar(select(ClassGroup.code).join(ClassMembership, ClassMembership.class_id == ClassGroup.id)
                  .where(ClassMembership.person_id == person_id, ClassMembership.valid_to.is_(None)))
    return m


def _academic_year() -> str:
    d = clock.today_local()
    y = d.year if d.month >= 8 else d.year - 1
    return f"{y}-{y + 1}"


def _teacher(db, code):
    ref = _ref(db, "edupage", "teacher", code)
    return ref.entity_id if ref else None


def _class(db, code, year=None):
    q = select(ClassGroup).where(ClassGroup.code == code)
    return db.scalar(q.order_by(ClassGroup.academic_year.desc()).limit(1))


def _parse_time(v: str) -> time | None:
    if not v:
        return None
    hh, mm = v.replace(".", ":").split(":")[:2]
    return time(int(hh), int(mm))


def _timetable_instances(db: Session, b: ImportBatch):
    """Строки недельного расписания → экземпляры уроков на даты периода действия."""
    errors, inst = [], []
    if not b.period_from or not b.period_to:
        return [], [{"row": None, "field": "period", "error": "укажите период действия пакета"}]
    for i, r in enumerate(b.rows, start=1):
        if "__error__" in r:
            errors.append({"row": i, "field": None, "error": r["__error__"]})
            continue
        try:
            period = int(r.get("period") or 0)
        except ValueError:
            period = 0
        if not period:
            errors.append({"row": i, "field": "period", "error": "нет номера урока"})
            continue
        cls = _class(db, r.get("class"))
        if not cls:
            errors.append({"row": i, "field": "class", "error": f"класс «{r.get('class')}» не найден в справочнике"})
            continue
        tid = _teacher(db, r.get("teacher"))
        if not tid:
            errors.append({"row": i, "field": "teacher", "error": f"нет соответствия педагога «{r.get('teacher')}»"})
            continue
        start, end = _parse_time(r.get("start", "")), _parse_time(r.get("end", ""))
        if not start:
            bt = db.scalar(select(BellTime).where(BellTime.period == period, BellTime.shift == cls.shift))
            if not bt:
                errors.append({"row": i, "field": "start", "error": "нет времени урока и звонков"})
                continue
            start, end = bt.starts, bt.ends
        dates = []
        if r.get("date"):
            try:
                dates = [_d(r["date"])]
            except ValueError:
                errors.append({"row": i, "field": "date", "error": "неверная дата"})
                continue
        else:
            wd = WEEKDAYS.get((r.get("weekday") or "").lower())
            if wd is None:
                errors.append({"row": i, "field": "weekday", "error": "нет дня недели"})
                continue
            d = b.period_from
            while d <= b.period_to:
                if d.weekday() == wd:
                    dates.append(d)
                d += timedelta(days=1)
        for d in dates:
            grp = r.get("group") or ""
            inst.append({"row": i, "key": f"edupage:{d}:{period}:{cls.code}:{grp}", "date": str(d), "period": period,
                         "start": clock.at_local(d, start.hour, start.minute).isoformat(),
                         "end": clock.at_local(d, end.hour, end.minute).isoformat(), "classId": str(cls.id),
                         "class": cls.code, "group": grp, "subject": r.get("subject"), "teacherId": str(tid),
                         "room": r.get("room") or ""})
    return inst, errors


def _preview_timetable(db: Session, b: ImportBatch, resolutions):
    inst, errors = _timetable_instances(db, b)
    changes, keys = [], set()
    busy = {}
    for x in inst:
        if x["key"] in keys:
            errors.append({"row": x["row"], "field": "period", "error": "дубликат урока"})
            continue
        keys.add(x["key"])
        bk = (x["teacherId"], x["date"], x["period"])
        if bk in busy and busy[bk] != x["class"]:
            changes.append({"row": x["row"], "action": "conflict", "type": "lesson", "key": x["key"],
                            "reason": "педагог занят в другом классе в это же время"})
            continue
        busy[bk] = x["class"]
        cur = db.scalar(select(Lesson).where(Lesson.external_key == x["key"]))
        if not cur:
            changes.append({"row": x["row"], "action": "add", "type": "lesson", "key": x["key"], "data": x})
        else:
            diff = {}
            if str(cur.teacher_id) != x["teacherId"] and not cur.is_substitution:
                diff["teacher"] = [str(cur.teacher_id), x["teacherId"]]
            if cur.starts_at != datetime.fromisoformat(x["start"]):
                diff["start"] = [cur.starts_at.isoformat(), x["start"]]
            if cur.status == "cancelled":
                diff["status"] = ["cancelled", "scheduled"]
            changes.append({"row": x["row"], "action": "update" if diff else "skip", "type": "lesson",
                            "key": x["key"], "lessonId": str(cur.id), "diff": diff, "data": x})
    # Будущие уроки периода, которых нет в пакете → снимаются (история и отметки сохраняются)
    today = clock.today_local()
    scope_classes = {x["classId"] for x in inst}  # охват выгрузки: только классы, присутствующие в пакете
    if b.period_from and b.period_to and scope_classes:
        for l in db.scalars(select(Lesson).where(Lesson.date >= max(today, b.period_from),
                                                 Lesson.class_id.in_(list(scope_classes)),
                                                 Lesson.date <= b.period_to, Lesson.status == "scheduled",
                                                 Lesson.external_key.like("edupage:%"))):
            if l.external_key not in keys:
                changes.append({"row": None, "action": "update", "type": "lesson", "key": l.external_key,
                                "lessonId": str(l.id), "diff": {"status": ["scheduled", "cancelled"]}, "data": None})
    return changes, errors


def _preview_subs(db: Session, b: ImportBatch, resolutions):
    changes, errors = [], []
    for i, r in enumerate(b.rows, start=1):
        try:
            d = _d(r.get("date"))
            period = int(r.get("period"))
        except (ValueError, TypeError):
            errors.append({"row": i, "field": "date", "error": "неверная дата или номер урока"})
            continue
        ctype = (r.get("change_type") or "").lower()
        ctype = {"замена": "substitution", "отмена": "cancel", "перенос": "move", "кабинет": "room"}.get(ctype, ctype)
        if ctype not in ("substitution", "cancel", "move", "room"):
            errors.append({"row": i, "field": "change_type", "error": "вид изменения: замена/отмена/перенос/кабинет"})
            continue
        key = f"edupage:{d}:{period}:{r.get('class')}:{r.get('group') or ''}"
        lesson = db.scalar(select(Lesson).where(Lesson.external_key == key))
        if not lesson:
            errors.append({"row": i, "field": "period", "error": "исходный урок не найден в принятом расписании"})
            continue
        diff = {}
        if ctype == "substitution":
            tid = _teacher(db, r.get("new_teacher"))
            if not tid:
                errors.append({"row": i, "field": "new_teacher", "error": "нет соответствия заменяющего педагога"})
                continue
            diff["teacher"] = [str(lesson.teacher_id), str(tid)]
        if ctype == "move":
            try:
                np = int(r.get("new_period"))
            except (TypeError, ValueError):
                errors.append({"row": i, "field": "new_period", "error": "укажите новый урок"})
                continue
            cls = db.get(ClassGroup, lesson.class_id)
            bt = db.scalar(select(BellTime).where(BellTime.period == np, BellTime.shift == (cls.shift if cls else 1)))
            if not bt:
                errors.append({"row": i, "field": "new_period", "error": "нет времени звонков для нового урока"})
                continue
            diff["period"] = [lesson.period, np]
            if r.get("new_teacher"):
                tid = _teacher(db, r.get("new_teacher"))
                if tid:
                    diff["teacher"] = [str(lesson.teacher_id), str(tid)]
        if ctype == "cancel":
            diff["status"] = [lesson.status, "cancelled"]
        if ctype == "room":
            diff["room"] = [None, r.get("new_room")]
        changes.append({"row": i, "action": "update", "type": "lesson", "key": key, "lessonId": str(lesson.id),
                        "changeType": ctype, "diff": diff, "affected": f"{d} {period} урок {r.get('class')}"})
    return changes, errors


def _preview_opps(db: Session, b: ImportBatch, resolutions):
    changes, errors = [], []
    for i, r in enumerate(b.rows, start=1):
        if r.get("kind") not in ("contest", "olympiad", "festival", "internship", "summer_school", "announcement"):
            errors.append({"row": i, "field": "kind", "error": "неизвестный вид"})
            continue
        try:
            parse_dt(r.get("school_deadline"))
            parse_dt(r.get("external_deadline"))
        except ValueError:
            errors.append({"row": i, "field": "school_deadline", "error": "неверная дата"})
            continue
        ref = _ref(db, "prototype", "opportunity", r["external_id"])
        changes.append({"row": i, "action": "skip" if ref else "add", "type": "opportunity", "key": r["external_id"],
                        "data": r})
    return changes, errors


def resolve(db: Session, actor: Actor, batch_id, resolutions: dict) -> ImportBatch:
    """Сопоставление строк с неоднозначностью: «match:<personId>» или «new». Пересчитывает предпросмотр."""
    b = db.get(ImportBatch, batch_id)
    if not b or b.status != "previewed":
        raise not_found()
    if not actor.any("admin", "deputy"):
        raise forbidden()
    merged = {**((b.preview or {}).get("resolutions") or {}), **{str(k): v for k, v in resolutions.items()}}
    compute_preview(db, b, merged)
    return b


def commit(db: Session, actor: Actor, batch_id, preview_hash: str) -> ImportBatch:
    """POST /imports/{id}/commit: проверка полномочий, хеша и отсутствия конфликта версий; атомарно."""
    b = db.get(ImportBatch, batch_id)
    if not b:
        raise not_found()
    if not actor.any("admin", "deputy") and not (b.profile == "opportunities" and actor.has("coordinator")):
        raise forbidden()
    db.execute(select(func.pg_advisory_xact_lock(7311)))  # две одновременные загрузки — по очереди
    db.refresh(b)
    if b.status == "committed":
        return b  # повтор применения не меняет результат
    if b.status != "previewed":
        raise conflict("invalid_state", b.reject_reason or "Пакет нельзя применить")
    same = db.scalar(select(ImportBatch).where(ImportBatch.sha256 == b.sha256, ImportBatch.profile == b.profile,
                                               ImportBatch.status == "committed"))
    if same:
        b.status, b.summary = "rejected", {**(b.summary or {}), "duplicateOf": str(same.id)}
        b.reject_reason = "Этот файл уже применён: повтор не меняет данные"
        return b
    stale = _stale_reason(db, b)
    if stale:
        b.status, b.reject_reason = "rejected", stale
        return b
    if preview_hash != b.preview_hash:
        raise conflict("preview_outdated", "Хеш не совпадает с последним предпросмотром")
    compute_preview(db, b, (b.preview or {}).get("resolutions", {}))
    if b.preview_hash != preview_hash:
        raise conflict("preview_outdated", "Данные изменились после предпросмотра: проверьте изменения ещё раз")
    if b.errors:
        raise conflict("batch_has_errors", "Пакет содержит ошибки и не применён: ранее записанные данные сохранены")
    fn = {"directory": _commit_directory, "edupage_timetable": _commit_timetable,
          "edupage_substitutions": _commit_subs, "opportunities": _commit_opps}[b.profile]
    with db.begin_nested():
        fn(db, b, actor)
    b.status, b.committed_at = "committed", clock.now()
    audit(db, actor.id, "import.committed", "import_batch", b.id, profile=b.profile, summary=b.summary)
    emit(db, "ImportCommitted", "import_batch", b.id, profile=b.profile)
    return b


def _change(db, b, etype, eid, action, before=None, after=None):
    db.add(ImportChange(batch_id=b.id, entity_type=etype, entity_id=eid, action=action, before=before, after=after))


def _commit_directory(db: Session, b: ImportBatch, actor: Actor):
    year = b.academic_year or _academic_year()
    for c in b.preview["changes"]:
        if c["action"] in ("skip", "conflict"):
            continue  # строки с неоднозначностью задержаны
        r, src = c["data"], c["data"].get("source") or b.source
        if c["type"] == "guardian_link":
            s_ref = _ref(db, src, "person", r["student_external_id"])
            g_ref = _ref(db, src, "person", r["guardian_external_id"])
            if not s_ref or not g_ref:
                raise conflict("batch_has_errors", f"Строка {c['row']}: связь ссылается на неизвестные ID")
            gl = GuardianLink(guardian_id=g_ref.entity_id, student_id=s_ref.entity_id, valid_from=_d(r["valid_from"]),
                              valid_to=_d(r.get("valid_to")) if r.get("valid_to") else None,
                              verification=r["verification"], relation="представитель")
            db.add(gl)
            db.flush()
            _change(db, b, "guardian_link", gl.id, "add")
            continue
        if c["action"] == "add":
            p = Person(kind=c["type"], last_name=r["last_name"], first_name=r["first_name"],
                       middle_name=r.get("middle_name") or None, email=r.get("email") or None,
                       phone=r.get("phone") or None, birth_date=_d(r.get("birth_date")) if r.get("birth_date") else None)
            db.add(p)
            db.flush()
            _change(db, b, "person", p.id, "add")
        else:
            p = db.get(Person, c["personId"])
            before = {k: str(getattr(p, k) or "") for k in ("last_name", "first_name", "middle_name", "email", "phone")}
            for k in ("last_name", "first_name", "middle_name", "email", "phone"):
                if r.get(k):
                    setattr(p, k, r[k])
            p.row_version += 1
            _change(db, b, "person", p.id, "update", before, {"row_version": p.row_version})
        if not _ref(db, src, "person", c["key"]):
            er = ExternalRef(source=src, ref_type="person", external_id=c["key"], entity_type="person",
                             entity_id=p.id, import_batch_id=b.id)
            db.add(er)
            db.flush()
            _change(db, b, "external_ref", er.id, "add")
        if r.get("skud_ref") and not _ref(db, "skud", "person", r["skud_ref"]):
            er = ExternalRef(source="skud", ref_type="person", external_id=r["skud_ref"], entity_type="person",
                             entity_id=p.id, import_batch_id=b.id)
            db.add(er)
            db.flush()
            _change(db, b, "external_ref", er.id, "add")
        if c["type"] == "student":
            cls = db.scalar(select(ClassGroup).where(ClassGroup.code == r["class"], ClassGroup.academic_year == year))
            if not cls:
                digits = "".join(ch for ch in r["class"] if ch.isdigit()) or "0"
                cls = ClassGroup(code=r["class"], grade=int(digits), academic_year=year)
                db.add(cls)
                db.flush()
                _change(db, b, "class_group", cls.id, "add")
            p.grade = cls.grade
            cur = db.scalar(select(ClassMembership).where(ClassMembership.person_id == p.id,
                                                          ClassMembership.valid_to.is_(None)))
            if not cur or cur.class_id != cls.id:
                vf = _d(r["valid_from"])
                if cur:
                    cur.valid_to = vf - timedelta(days=1)
                m = ClassMembership(person_id=p.id, class_id=cls.id, valid_from=vf,
                                    valid_to=_d(r.get("valid_to")) if r.get("valid_to") else None)
                db.add(m)
                db.flush()
                _change(db, b, "class_membership", m.id, "add")
        if c["type"] == "staff" and r.get("hr_id"):
            if not db.scalar(select(Employment).where(Employment.hr_id == r["hr_id"])):
                e = Employment(person_id=p.id, hr_id=r["hr_id"], position=r["position"],
                               start_at=parse_dt(r.get("valid_from")) or clock.now())
                db.add(e)
                db.flush()
                _change(db, b, "employment", e.id, "add")
    # Отсутствие человека в файле не увольняет его и не снимает родительскую связь (IMP-02) — ничего не делаем.


def _subject(db, code):
    s = db.scalar(select(Subject).where(Subject.code == code))
    if not s:
        s = Subject(code=code, name=code)
        db.add(s)
        db.flush()
    return s


def _room(db, code):
    if not code:
        return None
    r = db.scalar(select(Room).where(Room.code == code))
    if not r:
        r = Room(code=code, name=code)
        db.add(r)
        db.flush()
    return r


def _group(db, class_id, name):
    if not name:
        return None
    g = db.scalar(select(StudyGroup).where(StudyGroup.class_id == class_id, StudyGroup.name == name))
    if not g:
        g = StudyGroup(class_id=class_id, name=name)
        db.add(g)
        db.flush()
    return g


def _commit_timetable(db: Session, b: ImportBatch, actor: Actor):
    for c in b.preview["changes"]:
        if c["action"] in ("skip", "conflict"):
            continue
        x = c["data"]
        if c["action"] == "add":
            grp = _group(db, x["classId"], x["group"])
            room = _room(db, x["room"])
            l = Lesson(external_key=x["key"], date=_d(x["date"]), period=x["period"],
                       starts_at=datetime.fromisoformat(x["start"]), ends_at=datetime.fromisoformat(x["end"]),
                       class_id=x["classId"], study_group_id=grp.id if grp else None,
                       subject_id=_subject(db, x["subject"]).id, teacher_id=x["teacherId"],
                       original_teacher_id=x["teacherId"], room_id=room.id if room else None, source_batch_id=b.id)
            db.add(l)
            db.flush()
            _change(db, b, "lesson", l.id, "add")
        else:
            l = db.get(Lesson, c["lessonId"])
            before = {"teacher_id": str(l.teacher_id), "status": l.status, "starts_at": l.starts_at.isoformat()}
            if "status" in c["diff"]:
                l.status = c["diff"]["status"][1]
            if x:
                l.starts_at, l.ends_at = datetime.fromisoformat(x["start"]), datetime.fromisoformat(x["end"])
                if not l.is_substitution:
                    l.teacher_id = l.original_teacher_id = x["teacherId"]
            l.source_batch_id = b.id
            l.row_version += 1
            db.add(LessonChange(lesson_id=l.id, batch_id=b.id, change_type="timetable", before=before,
                                after={k: v[1] for k, v in c["diff"].items()}, at=clock.now()))
            _change(db, b, "lesson", l.id, "update", before)


def _commit_subs(db: Session, b: ImportBatch, actor: Actor):
    from .common import notify
    for c in b.preview["changes"]:
        l = db.get(Lesson, c["lessonId"])
        before = {"teacher_id": str(l.teacher_id), "status": l.status, "period": l.period,
                  "starts_at": l.starts_at.isoformat(), "ends_at": l.ends_at.isoformat()}
        d = c["diff"]
        if "teacher" in d:
            l.teacher_id = d["teacher"][1]
            l.is_substitution = l.teacher_id != l.original_teacher_id
        if "status" in d:
            l.status = "cancelled"
        if "period" in d:
            cls = db.get(ClassGroup, l.class_id)
            bt = db.scalar(select(BellTime).where(BellTime.period == d["period"][1],
                                                  BellTime.shift == (cls.shift if cls else 1)))
            l.period = d["period"][1]
            l.starts_at = clock.at_local(l.date, bt.starts.hour, bt.starts.minute)
            l.ends_at = clock.at_local(l.date, bt.ends.hour, bt.ends.minute)
        if "room" in d:
            l.room_id = _room(db, d["room"][1]).id
        l.change_batch_id = b.id
        l.row_version += 1
        db.add(LessonChange(lesson_id=l.id, batch_id=b.id, change_type=c["changeType"], before=before,
                            after={k: v[1] for k, v in d.items()}, at=clock.now()))
        _change(db, b, "lesson", l.id, "update", before)
        if "teacher" in d:
            notify(db, [l.teacher_id], "lesson", "Вам назначена замена урока", f"/teacher/lessons/{l.id}",
                   "lesson", l.id)


def _commit_opps(db: Session, b: ImportBatch, actor: Actor):
    for c in b.preview["changes"]:
        if c["action"] != "add":
            continue
        r = c["data"]
        o = Opportunity(kind=r["kind"], title=r["title"], direction=r.get("direction") or "Общее",
                        organizer=r["organizer"], source_url=r.get("source_url") or None,
                        school_deadline=parse_dt(r.get("school_deadline")),
                        external_deadline=parse_dt(r.get("external_deadline")),
                        grade_min=int(r["grade_min"]) if r.get("grade_min") else None,
                        grade_max=int(r["grade_max"]) if r.get("grade_max") else None,
                        status=r.get("status") or "published", created_by=actor.id, external_ref=r["external_id"],
                        has_enrollment=r["kind"] != "announcement")
        db.add(o)
        db.flush()
        db.add(ExternalRef(source="prototype", ref_type="opportunity", external_id=r["external_id"],
                           entity_type="opportunity", entity_id=o.id, import_batch_id=b.id))
        _change(db, b, "opportunity", o.id, "add")


def rollback(db: Session, actor: Actor, batch_id) -> ImportBatch:
    """Отмена пакета без последующих изменений; иначе — отчёт конфликтов (IMP-03)."""
    if not actor.any("admin"):
        raise forbidden()
    b = db.get(ImportBatch, batch_id)
    if not b or b.status != "committed":
        raise not_found()
    changes = db.scalars(select(ImportChange).where(ImportChange.batch_id == b.id)).all()
    ids = [c.entity_id for c in changes]
    later = db.scalar(select(func.count(ImportChange.id)).join(ImportBatch, ImportBatch.id == ImportChange.batch_id)
                      .where(ImportChange.entity_id.in_(ids), ImportBatch.committed_at > b.committed_at,
                             ImportBatch.status == "committed"))
    if later:
        raise conflict("later_changes", "Записи пакета изменены последующими пакетами: проведите корректирующий импорт")
    model = {"person": Person, "external_ref": ExternalRef, "class_membership": ClassMembership,
             "guardian_link": GuardianLink, "employment": Employment, "lesson": Lesson, "class_group": ClassGroup,
             "opportunity": Opportunity}
    for c in reversed(changes):
        obj = db.get(model[c.entity_type], c.entity_id)
        if not obj:
            continue
        if c.action == "add":
            try:
                with db.begin_nested():
                    db.delete(obj)
                    db.flush()
            except Exception:
                if hasattr(obj, "status"):
                    obj.status = "inactive" if c.entity_type == "person" else "cancelled"
        elif c.before:
            for k, v in c.before.items():
                if k in ("teacher_id",):
                    setattr(obj, k, v if v != "None" else None)
                elif k in ("starts_at", "ends_at"):
                    setattr(obj, k, datetime.fromisoformat(v))
                else:
                    setattr(obj, k, v or None)
    b.status = "rolled_back"
    audit(db, actor.id, "import.rolled_back", "import_batch", b.id)
    return b
