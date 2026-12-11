"""Синтетические данные для тестового режима и автотестов. Все имена и ID вымышлены.
Запуск: python -m app.seed  (очищает БД тестового стенда!)"""
import random
from datetime import date, time, timedelta, datetime

from sqlalchemy import text

from . import clock
from .config import get_settings
from .db import Base, CareBase, SessionMain, SessionCare, engine
from .models import (Person, Account, RoleAssignment, ClassGroup, ClassMembership, GuardianLink, Employment,
                     ExternalRef, Subject, Room, BellTime, Lesson, Checkpoint, GateDevice, Venue, CalendarSource,
                     Rubric, Criterion, Opportunity, TelegramChat, StudyGroup, StudyGroupMember)
from .security import hash_password, hash_token

GATEWAY_KEY = "test-gateway-key"
PARENT_PASSWORD = "Parent-2026!"

LAST = ["Ахметов", "Беков", "Сарсенов", "Жумабаев", "Иванов", "Ким", "Нуртаев", "Оспанов", "Петров", "Рахимов",
        "Сейткали", "Тлеубаев", "Утепов", "Хасенов", "Шайхин", "Ыбыраев", "Әлиев", "Құдайберген", "Өтегенов",
        "Үсенов", "Ғабитов", "Қасымов", "Мұратов", "Нұрланов", "Есенов", "Жаксылыков", "Касенов", "Ли",
        "Смагулов", "Темиров", "Абенов", "Бакытов", "Габдуллин", "Дауренов", "Ержанов", "Зейнуллин"]
FIRST_M = ["Арман", "Нурлан", "Тимур", "Әли", "Данияр", "Ерлан", "Айбек", "Санжар", "Олжас", "Мирас", "Іляс"]
FIRST_F = ["Айгерим", "Дана", "Әсем", "Мадина", "Камила", "Жанель", "Аружан", "Томирис", "Інкәр", "Сабина"]


def reset_db():
    with engine("main").begin() as c:
        tables = ", ".join(f'"{t.name}"' for t in reversed(Base.metadata.sorted_tables))
        c.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    with engine("care").begin() as c:
        tables = ", ".join(f'"{t.name}"' for t in reversed(CareBase.metadata.sorted_tables))
        c.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))


def seed(today: date | None = None) -> dict:
    rnd = random.Random(42)
    today = today or clock.today_local()
    year = f"{today.year if today.month >= 8 else today.year - 1}-{(today.year if today.month >= 8 else today.year - 1) + 1}"
    start_of_year = clock.now() - timedelta(days=200)
    db = SessionMain()
    ids: dict = {"today": today}

    def person(kind, last, first, middle=None, email=None, grade=None):
        p = Person(kind=kind, last_name=last, first_name=first, middle_name=middle, email=email, grade=grade)
        db.add(p)
        db.flush()
        return p

    def role(p, r, scope_type=None, scope_id=None):
        db.add(RoleAssignment(person_id=p.id, role=r, scope_type=scope_type, scope_id=str(scope_id) if scope_id else None,
                              valid_from=start_of_year, reason="синтетические данные"))

    def staff(key, last, first, roles, hr_id, position, short=None):
        p = person("staff", last, first, email=f"{key}@sham.edu.kz")
        db.add(Employment(person_id=p.id, hr_id=hr_id, position=position, start_at=start_of_year))
        db.add(ExternalRef(source="skud", ref_type="person", external_id=f"S-{hr_id}", entity_type="person",
                           entity_id=p.id))
        if short:
            db.add(ExternalRef(source="edupage", ref_type="teacher", external_id=short, entity_type="person",
                               entity_id=p.id))
        for r in roles:
            if isinstance(r, tuple):
                role(p, *r)
            else:
                role(p, r)
        ids[key] = p.id
        return p

    # Классы и звонки
    classes = {}
    for code, grade, shift in (("8А", 8, 1), ("8Б", 8, 1), ("9А", 9, 1), ("5А", 5, 2)):
        c = ClassGroup(code=code, grade=grade, shift=shift, academic_year=year)
        db.add(c)
        db.flush()
        classes[code] = c
        ids[f"class_{code}"] = c.id
    for shift, base in ((1, time(8, 30)), (2, time(13, 30))):
        cur = datetime.combine(today, base)
        for period in range(1, 8):
            db.add(BellTime(shift=shift, period=period, starts=cur.time(), ends=(cur + timedelta(minutes=45)).time()))
            cur += timedelta(minutes=55)
    subjects = {}
    for code, name in (("MATH", "Математика"), ("RUS", "Русский язык"), ("KAZ", "Казахский язык"),
                       ("ENG", "Английский язык"), ("PHYS", "Физика"), ("MEDIA", "Медиа"), ("HIST", "История"),
                       ("INF", "Информатика")):
        s = Subject(code=code, name=name)
        db.add(s)
        subjects[code] = s
    db.flush()
    room = Room(code="201", name="Кабинет 201")
    db.add(room)

    # Сотрудники
    staff("director", "Нурпеисова", "Гульнара", ["director"], "HR-001", "Директор")
    staff("deputy", "Сагинтаева", "Жанар", ["deputy"], "HR-002", "Заместитель директора по УВР")
    staff("deputy2", "Абдрахманов", "Ерлан", ["deputy"], "HR-003", "Заместитель директора по ВР")
    staff("homeroom8a", "Калиева", "Айжан", ["teacher", ("homeroom", "class", classes["8А"].id)], "HR-010",
          "Учитель математики", short="KAL")
    staff("homeroom8b", "Мусин", "Бауыржан", ["teacher", ("homeroom", "class", classes["8Б"].id)], "HR-011",
          "Учитель истории", short="MUS")
    staff("teacher_rus", "Орлова", "Елена", ["teacher"], "HR-012", "Учитель русского языка", short="ORL")
    staff("teacher_phys", "Тажибаев", "Марат", ["teacher"], "HR-013", "Учитель физики", short="TAZ")
    staff("teacher_media", "Ким", "Виктория", ["teacher", ("mentor", "class", classes["9А"].id)], "HR-014",
          "Учитель медиа", short="KIM")
    staff("substitute", "Есимова", "Динара", ["teacher"], "HR-015", "Учитель английского языка", short="ESI")
    staff("mentor", "Жакупов", "Нурсултан", [("mentor", "class", classes["8А"].id)], "HR-020", "Ментор")
    staff("coordinator", "Байжанова", "Асель", ["coordinator"], "HR-021", "Координатор возможностей")
    staff("career", "Ахметжанова", "Сауле", [("career", "direction", "STEM")], "HR-022", "Профориентатор")
    staff("nurse", "Ибраева", "Роза", ["nurse"], "HR-030", "Медицинская сестра")
    staff("guard", "Сапаров", "Канат", ["guard"], "HR-040", "Охранник")
    staff("guard2", "Ильясов", "Бахыт", ["guard"], "HR-041", "Охранник")
    staff("guard_head", "Омаров", "Серик", ["guard_head", "guard"], "HR-042", "Руководитель охраны")
    staff("duty", "Тулегенова", "Мария", ["duty"], "HR-043", "Дежурный администратор")
    staff("hr", "Каримова", "Лаура", ["hr"], "HR-050", "Специалист по кадрам")
    staff("it", "Пак", "Денис", ["it"], "HR-060", "Системный администратор")
    staff("admin", "Сулейменов", "Азамат", ["admin"], "HR-061", "Администратор SHAM")
    staff("auditor", "Жунусова", "Айнур", ["auditor"], "HR-062", "Аудитор")
    staff("pavilion", "Рыскулов", "Ержан", ["pavilion"], "HR-070", "Ответственный за павильон")

    # Ученики
    students = {}
    sizes = {"8А": 30, "8Б": 8, "9А": 8, "5А": 6}
    n = 0
    for code, size in sizes.items():
        for i in range(size):
            n += 1
            female = i % 2 == 1
            last = LAST[(n * 7) % len(LAST)] + ("а" if female and LAST[(n * 7) % len(LAST)].endswith("ов") else "")
            first = (FIRST_F if female else FIRST_M)[(n * 3) % (len(FIRST_F) if female else len(FIRST_M))]
            s = person("student", last, first, grade=classes[code].grade)
            db.add(ClassMembership(person_id=s.id, class_id=classes[code].id, valid_from=today - timedelta(days=100)))
            db.add(ExternalRef(source="edupage", ref_type="person", external_id=f"EP{n:05d}", entity_type="person",
                               entity_id=s.id))
            db.add(ExternalRef(source="skud", ref_type="person", external_id=f"K{n:05d}", entity_type="person",
                               entity_id=s.id))
            students.setdefault(code, []).append(s)
    ids["students"] = {k: [s.id for s in v] for k, v in students.items()}
    # Подгруппа английского 8А
    g = StudyGroup(class_id=classes["8А"].id, name="8А англ-1")
    db.add(g)
    db.flush()
    for s in students["8А"][:15]:
        db.add(StudyGroupMember(group_id=g.id, person_id=s.id))
    ids["group_8a_eng1"] = g.id

    # Представители: у каждого ученика 8А — проверенный родитель; одна семья с двумя детьми (8А и 5А)
    guardians = []
    for i, s in enumerate(students["8А"]):
        gp = person("guardian", s.last_name, "Родитель", middle=f"№{i + 1}", email=f"parent{i + 1:02d}@example.kz")
        db.add(GuardianLink(guardian_id=gp.id, student_id=s.id, valid_from=today - timedelta(days=100),
                            verification="verified", relation="мать" if i % 2 else "отец"))
        db.add(Account(person_id=gp.id, login=f"parent{i + 1:02d}", password_hash=hash_password(PARENT_PASSWORD),
                       recovery_channel="email", recovery_contact=gp.email))
        guardians.append(gp)
    db.add(GuardianLink(guardian_id=guardians[0].id, student_id=students["5А"][0].id,
                        valid_from=today - timedelta(days=100), verification="verified", relation="отец"))
    # второй законный представитель первого ученика
    g2 = person("guardian", students["8А"][0].last_name, "Второй", middle="представитель", email="parent-b@example.kz")
    db.add(GuardianLink(guardian_id=g2.id, student_id=students["8А"][0].id, valid_from=today - timedelta(days=100),
                        verification="verified", relation="мать"))
    db.add(Account(person_id=g2.id, login="parent-b", password_hash=hash_password(PARENT_PASSWORD)))
    # неподтверждённая связь (самопривязка невозможна — ждёт проверки)
    g3 = person("guardian", "Неподтверждённый", "Родитель", email="pending@example.kz")
    db.add(GuardianLink(guardian_id=g3.id, student_id=students["8Б"][0].id, valid_from=today - timedelta(days=10),
                        verification="pending"))
    # родитель ученика 8Б (для проверки чужих данных)
    g4 = person("guardian", students["8Б"][1].last_name, "Родитель", middle="8Б", email="parent-8b@example.kz")
    db.add(GuardianLink(guardian_id=g4.id, student_id=students["8Б"][1].id, valid_from=today - timedelta(days=100),
                        verification="verified"))
    db.add(Account(person_id=g4.id, login="parent8b", password_hash=hash_password(PARENT_PASSWORD)))
    ids["guardians"] = [gp.id for gp in guardians]
    ids["guardian_b"] = g2.id
    ids["guardian_pending"] = g3.id
    ids["guardian_8b"] = g4.id
    db.flush()

    # Посты и устройства СКУД (имитатор)
    main = Checkpoint(code="MAIN", name="Главный вход", zone="main", is_perimeter=True, last_sync_at=clock.now())
    back = Checkpoint(code="BACK", name="Запасной вход", zone="main", is_perimeter=True, last_sync_at=clock.now())
    pav = Checkpoint(code="PAV", name="Переход в павильон", zone="pavilion", is_perimeter=False,
                     last_sync_at=clock.now())
    db.add_all([main, back, pav])
    db.flush()
    for code, cp, direction in (("T1", main, None), ("T2", main, None), ("T3", back, None), ("P1", pav, None)):
        d = GateDevice(code=code, checkpoint_id=cp.id, kind="turnstile", direction=direction,
                       gateway_key_hash=hash_token(GATEWAY_KEY), online=True, last_seen_at=clock.now())
        db.add(d)
        db.flush()
        ids[f"device_{code}"] = d.id
    db.add(GateDevice(code="post-MAIN", checkpoint_id=main.id, kind="manual_post", has_pass_sensor=False))
    ids.update(cp_main=main.id, cp_back=back.id, cp_pav=pav.id)

    # Расписание (как принятый пакет EduPage): неделя назад и две недели вперёд, Пн–Пт
    plan = {  # класс → [(период, предмет, учитель, группа)]
        "8А": [(1, "MATH", "homeroom8a", None), (2, "RUS", "teacher_rus", None), (3, "PHYS", "teacher_phys", None),
               (4, "ENG", "substitute", "8А англ-1"), (5, "MEDIA", "teacher_media", None), (6, "HIST", "homeroom8b", None)],
        "8Б": [(1, "HIST", "homeroom8b", None), (2, "MATH", "homeroom8a", None), (3, "RUS", "teacher_rus", None),
               (4, "MEDIA", "teacher_media", None)],
        "9А": [(1, "PHYS", "teacher_phys", None), (2, "MEDIA", "teacher_media", None), (3, "MATH", "homeroom8a", None)],
        "5А": [(1, "MATH", "homeroom8a", None), (2, "RUS", "teacher_rus", None)],
    }
    from .models import BellTime as BT
    bells = {(b.shift, b.period): b for b in db.query(BT).all()}
    d = today - timedelta(days=7)
    while d <= today + timedelta(days=14):
        if d.weekday() < 5:
            for code, rows in plan.items():
                cls = classes[code]
                for period, subj, teacher, grp in rows:
                    b = bells[(cls.shift, period)]
                    db.add(Lesson(external_key=f"edupage:{d}:{period}:{code}:{grp or ''}", date=d, period=period,
                                  starts_at=clock.at_local(d, b.starts.hour, b.starts.minute),
                                  ends_at=clock.at_local(d, b.ends.hour, b.ends.minute), class_id=cls.id,
                                  study_group_id=ids["group_8a_eng1"] if grp else None,
                                  subject_id=subjects[subj].id, teacher_id=ids[teacher],
                                  original_teacher_id=ids[teacher], room_id=room.id))
        d += timedelta(days=1)

    # Павильон, календари, рубрики, возможности, Telegram
    v = Venue(code="PAVILION", name="Павильон", zone="pavilion", entrance="Вход павильона со стороны улицы",
              child_zone_route=False)
    db.add(v)
    db.flush()
    ids["venue"] = v.id
    for purpose, name, ext in (("events", "Мероприятия SHAM", "events@group.calendar.google.com"),
                               ("pavilion", "Павильон SHAM", "pavilion@group.calendar.google.com")):
        src = CalendarSource(kind="google", purpose=purpose, name=name, external_calendar_id=ext)
        db.add(src)
        db.flush()
        ids[f"calendar_{purpose}"] = src.id
    r = Rubric(name="Медиапроект: раскадровка", subject="MEDIA")
    r2 = Rubric(name="Физика: расчёт", subject="PHYS")
    db.add_all([r, r2])
    db.flush()
    for rub, code, name in ((r, "STORY", "Раскадровка"), (r, "CAMERA", "Операторская работа"),
                            (r2, "CALC", "Точность расчёта")):
        c = Criterion(rubric_id=rub.id, code=code, name=name, scale_max=4)
        db.add(c)
        db.flush()
        ids[f"crit_{code}"] = c.id
    for key, kind, title, direction, gmin, gmax, sd, internal in (
            ("opp_olymp", "olympiad", "Республиканская олимпиада по физике", "STEM", 8, 11, 20, False),
            ("opp_closed", "contest", "Конкурс короткометражных фильмов", "Медиа", 7, 11, -3, False),
            ("opp_announce", "announcement", "Открытая лекция университета", "STEM", None, None, None, False),
            ("opp_festival", "festival", "Школьный фестиваль проектов", "Медиа", 5, 11, 10, True),
            ("opp_senior", "internship", "Стажировка для старшеклассников", "STEM", 10, 11, 30, False)):
        o = Opportunity(kind=kind, title=title, direction=direction, organizer="Синтетический организатор",
                        source_url="https://example.org/opportunity", grade_min=gmin, grade_max=gmax,
                        description="Синтетическое описание возможности для тестового стенда.",
                        conditions="Условия участия (синтетические).",
                        school_deadline=clock.now() + timedelta(days=sd) if sd is not None else None,
                        external_deadline=clock.now() + timedelta(days=sd + 7) if sd is not None else None,
                        is_internal=internal, has_enrollment=kind != "announcement", created_by=ids["coordinator"],
                        status="published")
        db.add(o)
        db.flush()
        ids[key] = o.id
    db.add(TelegramChat(chat_id=-100500, title="Администрация SHAM (тест)", kind="supergroup",
                        coordinator_id=ids["coordinator"]))
    db.add(TelegramChat(chat_id=-100600, title="Канал школы (тест)", kind="channel", public_username="sham_school_test",
                        coordinator_id=ids["coordinator"]))
    db.commit()
    db.close()

    # Медицинская БД: синтетический план помощи (содержание — условное, определяет врач, CARE-04)
    from .models.care import CarePlan, CarePlanVersion
    cdb = SessionCare()
    sid = ids["students"]["8А"][2]
    plan = CarePlan(student_id=sid, current_version=1)
    cdb.add(plan)
    cdb.flush()
    cdb.add(CarePlanVersion(plan_id=plan.id, version=1, source="guardian_document", author="Синтетический врач",
                            document_date=today - timedelta(days=30), review_due=today + timedelta(days=150),
                            signs="Условные признаки из документа врача (синтетические)",
                            actions="Действия по инструкции врача; вызвать медсестру (каб. 105)",
                            supplies_location="Медкабинет, шкаф 2, контейнер с именем ученика",
                            authorized_persons="Медсестра, дежурный администратор",
                            emergency_contacts="Медсестра: внутр. 105; представитель: см. портал",
                            diagnosis="Синтетический диагноз (тест)", diagnosis_reader_ids=[str(ids["homeroom8a"])],
                            status="published", verified_by=ids["nurse"], published_at=clock.now()))
    cdb.commit()
    cdb.close()
    ids["care_student"] = sid
    return ids


def main():
    s = get_settings()
    if not s.is_test_mode:
        raise SystemExit("Синтетические данные загружаются только в тестовом режиме (APP_MODE=test)")
    reset_db()
    ids = seed()
    print("Синтетические данные загружены. Родители: parent01..parent30, пароль:", PARENT_PASSWORD)
    print("Ключ шлюза СКУД (тест):", GATEWAY_KEY)


if __name__ == "__main__":
    main()
