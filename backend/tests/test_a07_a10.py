"""A07 импорт и календарь, A08 оценки и архив, A09 конкурсы и мероприятие, A10 сбой поста и восстановление БД."""
import os
import subprocess
import time
from datetime import timedelta

from app import clock


def run_worker():
    from app.worker import run_once
    return run_once()


def preview(api, content: bytes, filename="spisok.csv", profile="directory", who="admin", **data):
    return api("POST", "/imports/preview", who, files={"file": (filename, content, "text/csv")},
               data={"profile": profile, **data}, expect=200).json()


def commit(api, b, who="admin", expect=200):
    return api("POST", f"/imports/{b['id']}/commit", who, json={"previewHash": b["previewHash"]}, expect=expect).json()


def count_people():
    from app.db import SessionMain
    from app.models import Person
    db = SessionMain()
    n = db.query(Person).count()
    db.close()
    return n


CSV = ("source;external_id;record_type;last_name;first_name;class;valid_from\n"
       "nobd;007001;student;Әбілқасымова;Іңкәр;7А;2026-09-01\n"
       "nobd;007002;student;Құрманғалиев;Ұлан;7А;2026-09-01\n"
       "nobd;007003;student;Өтеуліұлы;Үміт;7А;2026-09-01\n").encode()


def test_a07_import_twice_and_conflict(api):
    n0 = count_people()
    b = preview(api, CSV)
    assert b["summary"]["add"] == 3 and not b["errors"]
    c = commit(api, b)
    assert c["status"] == "committed"
    assert count_people() == n0 + 3
    # ведущие нули в кодах сохранены
    from app.db import SessionMain
    from app.models import ExternalRef
    db = SessionMain()
    assert db.query(ExternalRef).filter_by(source="nobd", external_id="007001").count() == 1
    db.close()
    # Повтор уже применённого файла не меняет результат
    b2 = preview(api, CSV)
    assert b2["summary"]["skip"] == 3
    r = commit(api, b2)
    assert r["status"] == "rejected" and "уже применён" in r["rejectReason"]
    assert count_people() == n0 + 3
    # Конфликтный пакет: ошибка блокирует пакет целиком
    bad = (CSV.decode() + "nobd;007004;student;Новиков;Пётр;;2026-09-01\n"
                          "nobd;007005;student;Сидоров;Иван;7А;31.02.2026\n"
                          "nobd;007005;student;Сидоров;Иван;7А;2026-09-01\n").encode()
    b3 = preview(api, bad)
    assert b3["summary"]["error"] == 3
    err = commit(api, b3, expect=409)
    assert err["error"]["code"] == "batch_has_errors"
    assert count_people() == n0 + 3  # частичной записи нет


def test_a07_concurrent_uploads(api):
    csv1 = CSV
    csv2 = CSV.replace(b"\xd2\xae\xd0\xbc\xd1\x96\xd1\x82", "Үміт".encode())  # тот же состав, другой файл
    csv2 = csv2 + "nobd;007009;student;Ким;Алина;7А;2026-09-01\n".encode()
    a = preview(api, csv1)
    b = preview(api, csv2)
    commit(api, a)
    err = commit(api, b, expect=409)  # вторая загрузка устарела после применения первой
    assert err["error"]["code"] == "preview_outdated"
    b = api("POST", f"/imports/{b['id']}/resolve", "admin", json={"resolutions": {}}, expect=200).json()
    assert b["summary"]["add"] == 1 and b["summary"]["skip"] == 3
    commit(api, b)


def test_import_1000_rows_and_rollback(api):
    rows = ["source;external_id;record_type;last_name;first_name;class;valid_from"]
    for i in range(1000):
        rows.append(f"nobd;{i:06d};student;Қайратұлы{i};Әлижан;10Ә;2026-09-01")
    data = "\n".join(rows).encode("cp1251", errors="ignore") if False else "\n".join(rows).encode()
    t0 = time.time()
    b = preview(api, data)
    assert b["summary"]["add"] == 1000
    c = commit(api, b)
    assert c["status"] == "committed"
    assert time.time() - t0 < 60
    n = count_people()
    api("POST", f"/imports/{c['id']}/rollback", "admin", expect=200)
    assert count_people() == n - 1000


def test_import_wizard_cp1251_xls_freetext(api):
    data = "источник;внешний id;тип;фамилия;имя;класс;с\nnobd;9001;student;Иванов;Иван;7А;2026-09-01\n"
    b = preview(api, data.encode("cp1251"), encoding="cp1251")
    assert b["summary"]["add"] == 1 and b["mapping"]["last_name"] == "фамилия"
    r = api("POST", "/imports/preview", "admin", files={"file": ("old.xls", b"\xd0\xcf", "application/vnd.ms-excel")},
            data={"profile": "directory"}, expect=422).json()
    assert "xlsx" in r["error"]["message"]
    r = api("POST", "/imports/preview", "admin", files={"file": ("note.txt", "просто текст без таблицы".encode(), "text/plain")},
            data={"profile": "directory"}, expect=422).json()
    assert "разделитель" in r["error"]["message"]
    api("POST", "/imports/preview", "admin", files={"file": ("med_spravki.csv", b"a;b\n1;2", "text/csv")},
        data={"profile": "directory"}, expect=403)
    api("POST", "/imports/preview", "teacher_rus", files={"file": ("x.csv", CSV, "text/csv")},
        data={"profile": "directory"}, expect=403)


def _pavilion_event(api, event_id, start, end, status="confirmed"):
    return api("POST", "/test/calendar/pavilion@group.calendar.google.com/events", json={
        "id": event_id, "event": {"summary": "Аренда: репетиция театра", "status": status,
                                  "start": {"dateTime": start.isoformat()}, "end": {"dateTime": end.isoformat()},
                                  "organizer": {"email": "pavilion@sham.edu.kz"}}}, expect=200).json()


def test_a07_calendar_outage_and_restore(api):
    ids = api.ids
    cal = str(ids["calendar_pavilion"])
    d = clock.today_local() + timedelta(days=2)
    s, e = clock.at_local(d, 15), clock.at_local(d, 17)
    _pavilion_event(api, "ext-1", s, e)
    r = api("POST", f"/calendars/{cal}/sync", "pavilion", expect=200).json()
    assert r["stats"]["created"] == 1
    # повторная доставка не создаёт дубликат
    api("POST", f"/calendars/{cal}/sync", "pavilion", expect=200)
    bookings = api("GET", "/bookings", "pavilion").json()
    assert len(bookings) == 1 and bookings[0]["status"] == "draft"
    bid = bookings[0]["id"]
    api("PATCH", f"/bookings/{bid}", "pavilion", json={"hostStaffId": str(ids["pavilion"])}, expect=200)
    api("POST", f"/bookings/{bid}/approve", "pavilion", expect=200)
    r = api("POST", f"/calendars/{cal}/sync", "pavilion", expect=200).json()
    assert r["stats"]["published"] == 1
    # Календарь недоступен
    api("POST", "/test/calendar/down", json={"down": True}, expect=200)
    _pavilion_event(api, "ext-1", s + timedelta(hours=1), e + timedelta(hours=1))  # перенос во внешнем мире
    r = api("POST", f"/calendars/{cal}/sync", "pavilion", expect=200).json()
    assert r["status"] == "unavailable" and r["lastSuccessAt"]
    assert any("недоступен" in n["title"] and not n["ackedAt"] for n in api("GET", "/notifications", "admin").json())
    # После восстановления перенос виден в той же карточке, уведомление о сбое снимается
    api("POST", "/test/calendar/down", json={"down": False}, expect=200)
    r = api("POST", f"/calendars/{cal}/sync", "pavilion", expect=200).json()
    assert r["status"] == "ok"
    b = api("GET", f"/bookings/{bid}", "pavilion").json()
    from datetime import datetime
    assert b["status"] == "suspended" and datetime.fromisoformat(b["eventFrom"]) == s + timedelta(hours=1)
    assert all(n["ackedAt"] for n in api("GET", "/notifications", "admin").json() if n["kind"] == "calendar")
    _pavilion_event(api, "ext-1", s + timedelta(hours=1), e + timedelta(hours=1), status="cancelled")
    api("POST", f"/calendars/{cal}/sync", "pavilion", expect=200)
    b = api("GET", f"/bookings/{bid}", "pavilion").json()
    assert b["status"] == "cancelled"
    assert len(api("GET", "/bookings", "pavilion").json()) == 1


def test_a08_two_teachers_two_students_archive(api):
    ids = api.ids
    s1, s2 = ids["students"]["8А"][0], ids["students"]["8А"][1]
    p = api("POST", "/projects", "teacher_media", expect=201, json={
        "title": "Короткий фильм о школе", "goal": "Снять 3-минутный фильм", "leadTeacherId": str(ids["teacher_media"]),
        "subjects": ["MEDIA"], "coTeachers": [{"id": str(ids["teacher_phys"]), "subject": "PHYS"}],
        "members": [{"id": str(s1), "role": "режиссёр"}, {"id": str(s2), "role": "оператор"}]}).json()
    api("POST", f"/projects/{p['id']}/milestones", "teacher_media", expect=200, json={
        "stage": "work", "title": "Раскадровка", "expectedResult": "20 кадров", "dueOn": str(clock.today_local())})
    v1 = api("POST", f"/projects/{p['id']}/submissions", s1, expect=201,
             files={"file": ("storyboard.pdf", b"%PDF synthetic v1", "application/pdf")},
             data={"kind": "script", "title": "Раскадровка"}).json()
    v2 = api("POST", f"/projects/{p['id']}/submissions", s1, expect=201,
             files={"file": ("storyboard.pdf", b"%PDF synthetic v2", "application/pdf")},
             data={"submissionId": v1["submissionId"]}).json()
    assert v2["version"] == 2
    for st, pts in ((s1, 4), (s2, 2)):
        api("POST", f"/submissions/{v2['id']}/scores", "teacher_media", expect=201,
            json={"studentId": str(st), "criterionId": str(ids["crit_STORY"]), "points": pts, "comment": "ок"})
        api("POST", f"/submissions/{v2['id']}/scores", "teacher_phys", expect=201,
            json={"studentId": str(st), "criterionId": str(ids["crit_CALC"]), "points": pts - 1})
    # педагог оценивает только свои критерии
    api("POST", f"/submissions/{v2['id']}/scores", "teacher_phys", expect=403,
        json={"studentId": str(s1), "criterionId": str(ids["crit_STORY"]), "points": 1})
    # балл вне шкалы
    api("POST", f"/submissions/{v2['id']}/scores", "teacher_media", expect=422,
        json={"studentId": str(s1), "criterionId": str(ids["crit_CAMERA"]), "points": 9})
    api("POST", f"/projects/{p['id']}/publish", "teacher_phys", expect=403, json={"summary": "x"})
    api("POST", f"/projects/{p['id']}/publish", "teacher_media", expect=200, json={"summary": "Фильм готов"})
    # исправление после публикации требует основания и сохраняет прежнюю оценку
    api("POST", f"/submissions/{v2['id']}/scores", "teacher_media", expect=422,
        json={"studentId": str(s1), "criterionId": str(ids["crit_STORY"]), "points": 3})
    api("POST", f"/submissions/{v2['id']}/scores", "teacher_media", expect=201,
        json={"studentId": str(s1), "criterionId": str(ids["crit_STORY"]), "points": 3,
              "correctionReason": "Пересмотр по апелляции"})
    hist = api("GET", f"/submissions/{v2['id']}/scores", "teacher_media").json()
    assert len([h for h in hist if h["studentId"] == str(s1) and h["criterionId"] == str(ids["crit_STORY"])]) == 2
    # портфолио: ученик добавляет, учитель утверждает для семьи, работа архивируется
    e = api("POST", "/portfolio", s1, expect=200, json={"submissionId": v1["submissionId"],
                                                        "reflection": "Научился планировать кадры"}).json()
    api("POST", f"/portfolio/{e['id']}/approve", "teacher_media", expect=200)
    api("POST", f"/files/{v2['fileId']}/archive", "teacher_media", expect=200, json={"allowCopy": True})
    # увольнение автора материалов
    from app.db import SessionMain
    from app.models import Employment
    db = SessionMain()
    emp = db.query(Employment).filter_by(person_id=ids["teacher_media"]).one()
    db.close()
    api("POST", "/hr/employment-events", "hr", expect=200, json={
        "externalEventId": "HR-EV-A08", "employmentId": emp.hr_id, "effectiveAt": clock.now().isoformat()})
    parent = ids["guardians"][0]
    port = api("GET", f"/portfolio/{s1}", parent, expect=200).json()
    assert len(port["entries"]) == 1
    entry = port["entries"][0]
    assert entry["archive"] == "archived" and entry["compareVersion"] is None
    crits = {(s["criterion"], s["points"]) for s in entry["scores"]}
    assert ("Раскадровка", 3.0) in crits and ("Точность расчёта", 3.0) in crits
    assert len(entry["scores"]) == 2  # без чужих индивидуальных оценок
    r = api("GET", f"/files/{entry['fileId']}", parent, expect=200)
    assert r.content == b"%PDF synthetic v2"
    # родитель второго ученика не видит работу первого
    api("GET", f"/files/{entry['fileId']}", ids["guardians"][1], expect=404)
    # родитель видит только разрешённые работы: у второго ученика портфолио пустое
    assert api("GET", f"/portfolio/{s2}", ids["guardians"][1], expect=200).json()["entries"] == []
    # прогресс ученика: «Одна оценённая работа»
    prog = api("GET", f"/portfolio/{s1}", s1).json()["progress"]
    assert any(p_["note"] == "Одна оценённая работа" for p_ in prog)


def test_a09_contests_and_mentor_event(api):
    ids = api.ids
    # Конкурс с нулём откликов
    api("POST", f"/opportunities/{ids['opp_closed']}/distribute", "coordinator", expect=200,
        json={"classIds": [str(ids["class_8Б"])]})
    o = api("POST", f"/opportunities/{ids['opp_closed']}/close", "coordinator", expect=200, json={}).json()
    assert o["closureNote"] == "Отправлено, заинтересованных нет, участников нет"
    assert o["summary"]["distributed"] == 8 and o["summary"]["noResponse"] == 8 and o["summary"]["declined"] == 0
    # Олимпиада с отправленной заявкой
    oid = str(ids["opp_olymp"])
    d = api("POST", f"/opportunities/{oid}/distribute", "coordinator", expect=200,
            json={"classIds": [str(ids["class_8А"])]}).json()
    assert d["recipients"] == 30
    s1 = ids["students"]["8А"][0]
    a = api("POST", f"/opportunities/{oid}/respond", s1, json={"action": "register"}, expect=200).json()
    api("POST", f"/opportunities/{oid}/respond", ids["students"]["8А"][1], json={"action": "decline"}, expect=200)
    # без ответственного заявка не считается принятой в сопровождение
    api("POST", f"/applications/{a['id']}/progress", "career", expect=409, json={"stage": "preparation"})
    api("POST", f"/applications/{a['id']}/assign", "coordinator", expect=200,
        json={"responsibleId": str(ids["career"])})
    api("POST", f"/applications/{a['id']}/progress", "career", expect=422, json={"stage": "external_submission"})
    api("POST", f"/applications/{a['id']}/progress", "career", expect=200, json={
        "stage": "external_submission", "submittedAt": clock.now().isoformat(), "proof": "Квитанция № 4471"})
    s = api("GET", f"/opportunities/{oid}/summary", "coordinator").json()
    assert s["submitted"] == 1 and s["declined"] == 1 and s["noResponse"] == 28
    # Менторское мероприятие
    ev = api("POST", "/events", "mentor", expect=201, json={
        "classId": str(ids["class_8А"]), "startsAt": clock.now().isoformat(), "topic": "Командная работа",
        "goal": "Развить навыки договорённости", "expectedResult": "Каждая команда распределила роли"}).json()
    api("POST", "/events", "mentor", expect=403, json={
        "classId": str(ids["class_8Б"]), "startsAt": clock.now().isoformat(), "topic": "x", "goal": "x",
        "expectedResult": "x"})
    for sid in ids["students"]["8А"][:20]:
        api("POST", f"/events/{ev['id']}/attendance", "mentor", json={"personId": str(sid), "attended": True},
            expect=200)
    api("POST", f"/events/{ev['id']}/report", "mentor", expect=200,
        json={"actualResult": "Роли распределены в 5 из 6 команд", "followupOn": str(clock.today_local() + timedelta(days=30))})
    for sid in ids["students"]["8А"][:4]:
        api("POST", f"/events/{ev['id']}/feedback", sid, json={"score": 4, "text": "Полезно"}, expect=200)
    api("POST", f"/events/{ev['id']}/feedback", "homeroom8a", json={"score": 5, "text": "Заметен прогресс"}, expect=200)
    api("POST", f"/events/{ev['id']}/feedback", "mentor", json={"score": 4}, expect=200)
    api("POST", f"/events/{ev['id']}/followup", "mentor", json={"note": "Через месяц команды работают без ментора"},
        expect=200)
    card = api("GET", f"/events/{ev['id']}", "mentor", expect=200).json()
    assert card["invited"] == 30 and card["attended"] == 20 and card["rate"] == 67
    fb = card["feedback"]
    assert fb["student"]["count"] == 4 and not fb["student"]["hidden"]
    assert fb["teacher"]["hidden"] is True and fb["teacher"]["avg"] is None  # малая группа скрыта
    assert card["event"]["followupNote"]
    api("GET", f"/events/{ev['id']}", "homeroom8b", expect=404)


def test_a10_post_offline_replay_no_double_pass(api):
    ids = api.ids
    from tests.test_a01_a03_pass import mk_permit, approve_both
    clock.set_now(clock.at_local(clock.today_local(), 9, 30))
    p = approve_both(api, mk_permit(api))
    api("POST", "/test/gate/devices/T1/online", json={"online": False}, expect=200)
    clock.set_now(clock.at_local(clock.today_local(), 10, 10))
    summ = api("GET", "/presence/summary", "director", expect=200).json()
    assert summ["incomplete"] and any("Главный вход" in r for r in summ["incompleteReasons"])
    # Ручной порядок: пост подтверждает выход по разрешению
    r = api("POST", "/post/passages", "guard", expect=200, json={
        "checkpointId": str(ids["cp_main"]), "personId": str(ids["students"]["8А"][0]), "direction": "out"}).json()
    assert r["decision"] == "allow"
    # Связь восстановлена: шлюз догружает буфер, в том числе тот же выход и повтор события
    api("POST", "/test/gate/devices/T1/online", json={"online": True}, expect=200)
    occurred = clock.now() - timedelta(seconds=20)
    r1 = api.gate("T1", "buf-1", "K00001", "out", occurred).json()
    r2 = api.gate("T1", "buf-1", "K00001", "out", occurred).json()
    assert r1["decision"] == "duplicate_passage" and r2["duplicate"]
    assert not [i for i in api("GET", "/incidents", "duty").json() if i["kind"] == "exit_without_permit"]
    assert api("GET", f"/permits/{p['id']}", "deputy").json()["status"] == "exited"
    summ = api("GET", "/presence/summary", "director").json()
    assert not summ["incomplete"]


def test_a10_backup_restore_clean_stand(api, tmp_path):
    """Резервная копия и восстановление на чистом стенде; проверка согласованности журналов."""
    from tests.test_a01_a03_pass import mk_permit
    mk_permit(api)
    root = os.path.dirname(os.path.dirname(__file__))
    env = {**os.environ, "PGHOST": "localhost", "PGUSER": "postgres"}
    t0 = time.time()
    subprocess.run(["bash", os.path.join(root, "..", "scripts", "backup.sh"), str(tmp_path), "sham_test",
                    "sham_care_test"], check=True, env=env)
    subprocess.run(["bash", os.path.join(root, "..", "scripts", "restore.sh"), str(tmp_path), "sham_restore",
                    "sham_care_restore"], check=True, env=env)
    rto = time.time() - t0

    def counts(dbname, tables):
        out = subprocess.run(["psql", "-h", "localhost", "-U", "postgres", "-d", dbname, "-tAc",
                              ";".join(f"select count(*) from {t}" for t in tables)], capture_output=True, text=True,
                             check=True).stdout.split()
        return out
    tables = ["person", "permit", "permit_version", "audit_event", "outbox", "lesson", "gate_event"]
    assert counts("sham_test", tables) == counts("sham_restore", tables)
    assert counts("sham_care_test", ["care_plan", "care_plan_version"]) == \
        counts("sham_care_restore", ["care_plan", "care_plan_version"])
    assert rto < 4 * 3600
