"""A16–A18 импорт EduPage, A19–A21 каталог конкурсов и сопровождение."""
from datetime import timedelta

from app import clock


def preview(api, content, profile="directory", filename="file.csv", meta=None, expect=200):
    data = {"profile": profile}
    if meta:
        import json
        data["meta"] = json.dumps(meta)
    return api("POST", "/imports/preview", "admin", files={"file": (filename, content, "text/csv")}, data=data,
               expect=expect).json()


def commit(api, b, expect=200):
    return api("POST", f"/imports/{b['id']}/commit", "admin", json={"previewHash": b["previewHash"]},
               expect=expect).json()


HDR = "source;external_id;record_type;last_name;first_name;class;valid_from;birth_date\n"


def test_a16_external_id_change_and_namesake(api):
    ids = api.ids
    f1 = (HDR + "edupage;A-100;student;Серикова;Алия;6А;2026-09-01;2014-03-01\n"
                "edupage;A-101;student;Бекова;Мира;6А;2026-09-01;2014-05-02\n"
                "edupage;A-102;student;Жанова;Айша;6А;2026-09-01;2014-07-03\n").encode()
    commit(api, preview(api, f1))
    again = preview(api, f1, filename="file-copy.csv")
    assert again["summary"]["skip"] == 3 and again["summary"]["add"] == 0
    from app.db import SessionMain
    from app.models import ExternalRef, Person, ProjectMember, Project, ProjectTeacher
    db = SessionMain()
    alia = db.query(ExternalRef).filter_by(source="edupage", external_id="A-100").one().entity_id
    # у ученицы есть прежняя работа
    p = Project(title="Исследование воды", goal="g", created_by=ids["teacher_phys"])
    db.add(p)
    db.flush()
    db.add(ProjectTeacher(project_id=p.id, teacher_id=ids["teacher_phys"], is_lead=True))
    db.add(ProjectMember(project_id=p.id, student_id=alia, role="автор", joined_on=clock.today_local()))
    db.commit()
    db.close()
    f2 = (HDR + "edupage;A-200;student;Серикова;Алия;6А;2026-09-01;2014-03-01\n"   # сменился внешний ID
                "edupage;A-101;student;Бекова;Мира;6А;2026-09-01;2014-05-02\n"
                "edupage;A-102;student;Жанова;Айша;6А;2026-09-01;2014-07-03\n"
                "edupage;A-103;student;Серикова;Дана;6А;2026-09-01;2014-09-09\n"   # однофамилица
                "edupage;A-104;student;Бекова;Мира;6А;2026-09-01;2014-11-11\n").encode()  # полное совпадение ФИО
    b = preview(api, f2)
    conflicts = [c for c in b["changes"] if c["action"] == "conflict"]
    assert {c["key"] for c in conflicts} == {"A-200", "A-104"}
    assert b["summary"]["add"] == 1  # однофамилица — отдельная новая запись
    row = [c for c in conflicts if c["key"] == "A-200"][0]
    b = api("POST", f"/imports/{b['id']}/resolve", "admin", json={"resolutions": {str(row["row"]): f"match:{alia}"}},
            expect=200).json()
    assert b["summary"]["conflict"] == 1  # неоднозначная строка задержана
    commit(api, b)
    db = SessionMain()
    assert db.query(ExternalRef).filter_by(source="edupage", external_id="A-200").one().entity_id == alia
    assert db.query(ProjectMember).filter_by(student_id=alia).count() == 1  # прежние работы у нужного ученика
    assert db.query(ExternalRef).filter_by(source="edupage", external_id="A-104").count() == 0
    assert db.query(Person).filter_by(last_name="Серикова").count() == 2
    db.close()


def tt_csv(rows):
    return ("день;урок;класс;предмет;учитель\n" + "\n".join(";".join(r) for r in rows)).encode()


def test_a17_week_substitution_cancel(api):
    ids = api.ids
    d = clock.today_local()
    monday = d + timedelta(days=7 - d.weekday())
    meta = {"exportedAt": clock.now().isoformat(), "periodFrom": str(monday), "periodTo": str(monday + timedelta(days=4)),
            "academicYear": "2026-2027"}
    rows = [(str(wd), str(p), "9А", subj, t) for wd in range(1, 6) for p, subj, t in
            ((1, "PHYS", "TAZ"), (2, "MEDIA", "KIM"), (3, "MATH", "KAL"))]
    b = preview(api, tt_csv(rows), "edupage_timetable", meta=meta)
    assert b["status"] == "previewed" and not b["errors"], b
    commit(api, b)
    # повтор той же недели не создаёт дубликатов
    b2 = preview(api, tt_csv(rows), "edupage_timetable", filename="week2.csv",
                 meta={**meta, "exportedAt": (clock.now() + timedelta(minutes=1)).isoformat()})
    assert b2["summary"]["add"] == 0 and b2["summary"]["update"] == 0
    # Сегодня: проход ученика 8А до замен сохраняется
    api.gate("T1", "keep-1", "K00001", "in", clock.at_local(d, 8, 0))
    subs = ("date;period;class;change_type;new_teacher\n"
            f"{d};2;8А;замена;ESI\n{d};1;9А;отмена;\n").encode()
    sb = preview(api, subs, "edupage_substitutions", filename="subs.csv",
                 meta={"exportedAt": (clock.now() + timedelta(minutes=2)).isoformat()})
    assert len(sb["changes"]) == 2 and not sb["errors"]
    commit(api, sb)
    lessons = api("GET", "/lessons", "substitute").json()
    sub = [l for l in lessons if l["period"] == 2 and l["isSubstitution"]]
    assert sub and "Русский" in sub[0]["label"]
    assert not [l for l in api("GET", "/lessons", "teacher_rus").json() if l["id"] == sub[0]["id"]]
    # отменённый урок 9А снят с экрана учителя физики и из ожидаемых на 1-м уроке
    assert not [l for l in api("GET", "/lessons", "teacher_phys").json() if l["period"] == 1 and "9А" in l["label"]]
    clock.set_now(clock.at_local(d, 8, 40))
    s = api("GET", "/presence/summary", "director", params={"classId": str(ids["class_9А"])}).json()
    assert s["expected"] == 0
    from app.db import SessionMain
    from app.models import GateEvent, LessonChange
    db = SessionMain()
    assert db.query(GateEvent).filter_by(external_event_id="keep-1").count() == 1
    assert db.query(LessonChange).count() == 2  # история изменений сохранена
    db.close()


def test_a18_load_table_and_stale_package(api):
    load = "класс;предмет;учитель;часов в неделю\n9А;PHYS;TAZ;3\n".encode()
    from app.db import SessionMain
    from app.models import BellTime
    b = preview(api, load, "edupage_timetable", filename="nagruzka.csv",
                meta={"exportedAt": clock.now().isoformat(), "periodFrom": "2026-12-21", "periodTo": "2026-12-25"})
    assert b["status"] == "rejected" and "учебной нагрузки" in b["rejectReason"]
    d = clock.today_local()
    fresh = ("date;period;class;change_type;new_teacher\n" f"{d};2;8А;замена;ESI\n").encode()
    commit(api, preview(api, fresh, "edupage_substitutions", meta={"exportedAt": clock.now().isoformat()}))
    stale = ("date;period;class;change_type;new_teacher\n" f"{d};2;8А;замена;ORL\n").encode()
    b = preview(api, stale, "edupage_substitutions", filename="old.csv",
                meta={"exportedAt": (clock.now() - timedelta(hours=3)).isoformat()})
    assert b["status"] == "rejected" and "более свежая" in b["rejectReason"]
    # рабочая неделя и утверждённые данные доступны
    assert [l for l in api("GET", "/lessons", "substitute").json() if l["period"] == 2]


def test_a19_catalog(api):
    ids = api.ids
    s = ids["students"]["8А"][0]
    all_ = api("GET", "/opportunities", s, expect=200).json()
    titles = {o["id"]: o for o in all_}
    assert str(ids["opp_olymp"]) in titles and str(ids["opp_closed"]) in titles and str(ids["opp_announce"]) in titles
    assert titles[str(ids["opp_closed"])]["restriction"] == "Срок школьной регистрации истёк"
    assert "регистрация не требуется" in titles[str(ids["opp_announce"])]["restriction"]
    assert "10–11" in titles[str(ids["opp_senior"])]["restriction"]  # видна с пояснением
    found = api("GET", "/opportunities", s, params={"q": "олимпиада"}).json()
    assert [o["id"] for o in found] == [str(ids["opp_olymp"])]
    mine = api("GET", "/opportunities", s, params={"tab": "my_class"}).json()
    assert str(ids["opp_senior"]) not in {o["id"] for o in mine}
    oid = str(ids["opp_olymp"])
    a1 = api("POST", f"/opportunities/{oid}/respond", s, json={"action": "register"}, expect=200).json()
    a2 = api("POST", f"/opportunities/{oid}/respond", s, json={"action": "register"}, expect=200).json()
    a3 = api("POST", f"/opportunities/{oid}/respond", s, json={"action": "interest"}, expect=200).json()
    assert a1["id"] == a2["id"] == a3["id"]
    assert len(api("GET", "/opportunities", s, params={"tab": "mine"}).json()) == 1
    api("POST", f"/opportunities/{ids['opp_closed']}/respond", s, json={"action": "register"}, expect=422)
    api("POST", f"/opportunities/{ids['opp_announce']}/respond", s, json={"action": "register"}, expect=422)
    # Список участников другим ученикам недоступен
    api("GET", "/applications", ids["students"]["8А"][1], expect=403)


def test_a20_staff_scopes(api):
    ids = api.ids
    s8a, s9a = ids["students"]["8А"][0], ids["students"]["9А"][0]
    oid = str(ids["opp_olymp"])
    a = api("POST", f"/opportunities/{oid}/respond", s8a, json={"action": "register"}, expect=200).json()
    b = api("POST", f"/opportunities/{oid}/respond", s9a, json={"action": "interest"}, expect=200).json()
    media = str(ids["opp_festival"])
    c = api("POST", f"/opportunities/{media}/respond", s8a, json={"action": "interest"}, expect=200).json()
    api("POST", f"/applications/{a['id']}/assign", "coordinator", json={"responsibleId": str(ids["mentor"])}, expect=200)
    api("POST", f"/applications/{c['id']}/assign", "coordinator", json={"responsibleId": str(ids["mentor"])}, expect=200)
    api("POST", f"/applications/{b['id']}/assign", "coordinator", json={"responsibleId": str(ids["career"])}, expect=200)
    # Ментор 8А меняет этап у закреплённого ученика
    api("POST", f"/applications/{a['id']}/progress", "mentor", expect=200,
        json={"stage": "preparation", "studentNote": "Решай задачи из сборника", "internalNote": "Нужна поддержка"})
    # Профориентатор (STEM) назначает следующий шаг
    api("POST", f"/applications/{a['id']}/progress", "career", expect=200,
        json={"nextAction": "Пробный тур", "nextDue": (clock.now() + timedelta(days=3)).isoformat()})
    # За пределами назначения — отказ
    api("POST", f"/applications/{b['id']}/progress", "mentor", expect=403, json={"stage": "preparation"})
    api("POST", f"/applications/{c['id']}/progress", "career", expect=403, json={"stage": "preparation"})
    # Списки по назначениям
    assert {x["id"] for x in api("GET", "/applications", "mentor").json()} == {a["id"], c["id"]}
    assert {x["id"] for x in api("GET", "/applications", "career").json()} == {a["id"], b["id"]}
    # Заместитель и администратор видят обновление и фиксируют результат
    for who in ("deputy", "admin"):
        got = api("GET", f"/applications/{a['id']}", who, expect=200).json()
        assert got["nextAction"] == "Пробный тур"
    api("POST", f"/applications/{a['id']}/progress", "deputy", expect=200,
        json={"stage": "result", "place": "2 место", "diploma": "Диплом II степени", "result": "Призёр"})
    hist = api("GET", f"/applications/{a['id']}", "admin").json()["history"]
    authors = [h["authorId"] for h in hist]
    assert str(ids["mentor"]) in authors and str(ids["career"]) in authors and str(ids["deputy"]) in authors
    # Ученик видит поля для ученика, но не внутренние заметки
    card = api("GET", f"/opportunities/{oid}", s8a).json()
    assert any(h["note"] == "Решай задачи из сборника" for h in card["history"])
    assert "Нужна поддержка" not in str(card)


def test_a21_summary_receipt_withdraw(api):
    ids = api.ids
    oid = str(ids["opp_olymp"])
    s = ids["students"]["8А"][0]
    a = api("POST", f"/opportunities/{oid}/respond", s, json={"action": "register"}, expect=200).json()
    api("POST", f"/applications/{a['id']}/assign", "coordinator", json={"responsibleId": str(ids["career"])}, expect=200)
    before = api("GET", f"/opportunities/{oid}/summary", "coordinator").json()
    assert before["submitted"] == 0 and before["byStage"]["school_registration"] == 1
    for proof in ("Квитанция 1", "Квитанция 1 (повтор)"):
        api("POST", f"/applications/{a['id']}/progress", "career", expect=200, json={
            "stage": "external_submission", "submittedAt": clock.now().isoformat(), "proof": proof})
    after = api("GET", f"/opportunities/{oid}/summary", "coordinator").json()
    assert after["submitted"] == 1 and after["byStage"]["external_submission"] == 1
    api("POST", f"/opportunities/{oid}/respond", s, json={"action": "withdraw"}, expect=200)
    hist = api("GET", f"/applications/{a['id']}", "coordinator").json()["history"]
    assert [h["action"] for h in hist][-1] == "student.withdraw" and len(hist) >= 4
    s2 = api("GET", f"/opportunities/{oid}/summary", "coordinator").json()
    assert s2["withdrawn"] == 1 and s2["submitted"] == 1
