"""A04 выезды и согласия, A05 увольнение и терминалы, A06 урок и план помощи."""
from datetime import timedelta

from app import clock


def run_worker():
    from app.worker import run_once
    return run_once()


def make_trip(api, students, adult="no"):
    ids = api.ids
    d = clock.today_local()
    body = {"topic": "Съёмка короткого фильма", "goal": "Учебный медиапроект", "scenes": "Сцены в парке",
            "audience": "школьная", "adultContent": adult, "location": "Парк им. Первого Президента",
            "transport": "Школьный автобус", "meetingPoint": "Главный вход", "schedule": "11:00 сбор; 11:30 площадка",
            "departAt": clock.at_local(d, 11).isoformat(), "returnAt": clock.at_local(d, 15).isoformat(),
            "escortId": str(ids["teacher_media"]), "deputyEscortId": str(ids["mentor"]),
            "participants": [str(s) for s in students]}
    t = api("POST", "/trips", "teacher_media", json=body, expect=201).json()
    api("POST", f"/trips/{t['id']}/submit", "teacher_media", expect=200)
    return t


def approve_trip(api, t):
    v = api("GET", f"/trips/{t['id']}", "coordinator").json()["currentVersion"]
    api("POST", f"/trips/{t['id']}/review", "coordinator", json={"version": v, "step": "coordinator"}, expect=200)
    api("POST", f"/trips/{t['id']}/review", "deputy", json={"version": v, "step": "deputy"}, expect=200)
    api("POST", f"/trips/{t['id']}/review", "nurse", json={"version": v, "step": "nurse"}, expect=200)
    return api("POST", f"/trips/{t['id']}/review", "deputy", json={"version": v, "step": "order", "note": "15-В"},
               expect=200).json()


def consent(api, t, idx, decision, expect=200, purpose="participation"):
    ids = api.ids
    trip = api("GET", f"/trips/{t['id']}", ids["guardians"][idx]).json()
    part = [r for r in trip["roster"]["rows"] if r["studentId"] == str(ids["students"]["8А"][idx])][0]
    api("POST", "/auth/reauth", ids["guardians"][idx], json={"password": "Parent-2026!"}, expect=200)
    return api("POST", f"/trips/{t['id']}/consents", ids["guardians"][idx], expect=expect, json={
        "participantId": part["participantId"], "tripVersion": trip["currentVersion"], "decision": decision,
        "purpose": purpose})


def test_trip_acceptance_12_students(api):
    """Приёмка TRIP: 12 учеников, 10 согласий, 1 отказ, 1 без ответа; 9 вернулись, 1 просрочил."""
    ids = api.ids
    clock.set_now(clock.at_local(clock.today_local(), 9, 0))
    st = ids["students"]["8А"][:12]
    t = make_trip(api, st)
    t = approve_trip(api, t)
    assert t["status"] == "approved"
    for i in range(10):
        consent(api, t, i, "granted")
    consent(api, t, 10, "declined")
    # Согласие на изображение учитывается отдельно
    consent(api, t, 0, "declined", purpose="image")
    board = api("GET", "/post/board", "guard").json()["trips"]
    assert board[0]["count"] == 10  # на посту максимум десять разрешений
    assert "scenes" not in board[0]
    clock.set_now(clock.at_local(clock.today_local(), 11, 0))
    api("POST", f"/trips/{t['id']}/depart", "teacher_media", expect=200)
    roster = api("GET", f"/trips/{t['id']}", "teacher_media").json()["roster"]
    eligible = [r for r in roster["rows"] if r["state"] != "not_eligible"]
    assert len(eligible) == 10
    # выход на выезд не создаёт инцидент «без разрешения»
    r = api.gate("T1", "trip-1", "K00001", "out", clock.now()).json()
    assert r["decision"] == "allow" and r["reason"] == "trip"
    for r_ in eligible:
        api("POST", f"/trips/{t['id']}/checks", "teacher_media", json={"participantId": r_["participantId"],
                                                                        "stage": "gathered"}, expect=200)
    for r_ in eligible[:9]:
        api("POST", f"/trips/{t['id']}/checks", "teacher_media", json={"participantId": r_["participantId"],
                                                                        "stage": "returned"}, expect=200)
    clock.set_now(clock.at_local(clock.today_local(), 15, 10))
    run_worker()
    incs = [i for i in api("GET", "/incidents", "duty").json() if i["kind"] == "trip_return_overdue"]
    assert len(incs) == 1  # дежурный видит одного человека для проверки
    roster = api("GET", f"/trips/{t['id']}", "teacher_media").json()["roster"]
    assert roster["counts"]["returned"] == 9 and roster["counts"]["needs_check"] == 1
    # Закрыть выезд нельзя, пока не все отмечены
    api("POST", f"/trips/{t['id']}/close", "teacher_media", expect=409)


def test_a04_partial_consent_revoke_location_change(api):
    ids = api.ids
    clock.set_now(clock.at_local(clock.today_local(), 8, 0))
    st = ids["students"]["8А"][:4]
    t = approve_trip(api, make_trip(api, st))
    for i in range(3):
        consent(api, t, i, "granted")
    consent(api, t, 1, "revoked")  # отзыв до выхода снимает только этого участника
    trip = api("GET", f"/trips/{t['id']}", "coordinator").json()
    states = {r["studentId"]: r["state"] for r in trip["roster"]["rows"]}
    assert [states[str(s)] for s in st] == ["planned", "not_eligible", "planned", "not_eligible"]
    # Замена локации → новая версия, старые согласия недействительны
    trip = api("POST", f"/trips/{t['id']}/versions", "teacher_media", expect=200,
               json={"location": "Киностудия «Казахфильм»", "rowVersion": trip["rowVersion"]}).json()
    assert trip["currentVersion"] == 2 and trip["status"] == "review"
    assert all(r["state"] == "not_eligible" for r in trip["roster"]["rows"])
    # Согласие на старую версию отклоняется
    part = [r for r in trip["roster"]["rows"] if r["studentId"] == str(st[0])][0]
    api("POST", "/auth/reauth", ids["guardians"][0], json={"password": "Parent-2026!"}, expect=200)
    api("POST", f"/trips/{t['id']}/consents", ids["guardians"][0], expect=409, json={
        "participantId": part["participantId"], "tripVersion": 1, "decision": "granted"})
    t = approve_trip(api, trip)
    consent(api, t, 0, "granted")
    trip = api("GET", f"/trips/{t['id']}", "coordinator").json()
    assert sum(r["state"] == "planned" for r in trip["roster"]["rows"]) == 1


def test_trip_consent_requires_reauth_and_adult_content_blocks(api):
    ids = api.ids
    t = make_trip(api, ids["students"]["8А"][:1], adult="needs_review")
    v = 1
    api("POST", f"/trips/{t['id']}/review", "coordinator", json={"version": v, "step": "coordinator"}, expect=200)
    err = api("POST", f"/trips/{t['id']}/review", "deputy", json={"version": v, "step": "deputy"}, expect=409).json()
    assert err["error"]["code"] == "content_blocked"
    api("POST", f"/trips/{t['id']}/review", "deputy2", json={"version": v, "step": "content"}, expect=200)
    api("POST", f"/trips/{t['id']}/review", "deputy", json={"version": v, "step": "deputy"}, expect=200)
    api("POST", f"/trips/{t['id']}/review", "deputy", json={"version": v, "step": "order", "note": "16-В"}, expect=200)
    api("GET", "/me", ids["guardians"][0], expect=200)  # вход до паузы
    clock.advance(minutes=10)  # повторная аутентификация устарела
    trip = api("GET", f"/trips/{t['id']}", ids["guardians"][0]).json()
    part = trip["roster"]["rows"][0]
    r = api("POST", f"/trips/{t['id']}/consents", ids["guardians"][0], expect=401,
            json={"participantId": part["participantId"], "tripVersion": 1, "decision": "granted"})
    assert r.json()["error"]["code"] == "reauth_required"


def test_a05_dismissal_terminal_offline_repeat(api):
    ids = api.ids
    from app.db import SessionMain
    from app.models import Employment
    db = SessionMain()
    emp = db.query(Employment).filter_by(person_id=ids["teacher_rus"]).one()
    db.close()
    # Сотрудник вошёл в систему, есть активный сеанс
    api("GET", "/me", "teacher_rus", expect=200)
    api("POST", "/test/gate/devices/T3/online", json={"online": False}, expect=200)  # один терминал отключён
    eff = clock.now() + timedelta(hours=2)
    body = {"externalEventId": "HR-EV-77", "employmentId": emp.hr_id, "effectiveAt": eff.isoformat(),
            "status": "terminated"}
    r1 = api("POST", "/hr/employment-events", "hr", json=body, expect=200).json()
    r2 = api("POST", "/hr/employment-events", "hr", json=body, expect=200).json()
    assert r2["duplicate"] and r1["eventId"] == r2["eventId"]
    assert r1["revocationTaskId"] is None  # будущее увольнение вступает в силу в заданный момент
    api("GET", "/me", "teacher_rus", expect=200)
    clock.set_now(eff + timedelta(seconds=5))
    api._tokens.clear()
    for dev in ("T1", "T2", "P1"):  # доступные терминалы шлют heartbeat
        api.c.post("/api/v1/gate/heartbeat", json={"deviceId": dev}, headers={"X-Gateway-Key": "test-gateway-key"})
    run_worker()  # применение события и доставка в шлюз (имитатор)
    run_worker()
    # Права портала отозваны: старый сеанс недействителен, роли сняты
    from app.db import SessionMain
    from app.models import UserSession, Account, RoleAssignment
    db = SessionMain()
    acc = db.query(Account).filter_by(person_id=ids["teacher_rus"]).one()
    assert all(s.revoked_at for s in db.query(UserSession).filter_by(account_id=acc.id))
    assert all(r.revoked_at for r in db.query(RoleAssignment).filter_by(person_id=ids["teacher_rus"]))
    db.close()
    revs = api("GET", "/hr/revocations", "guard_head", expect=200).json()
    assert len(revs) == 1
    task = revs[0]
    by_dev = {i["device"]: i["status"] for i in task["items"]}
    assert by_dev["T1"] == "confirmed" and by_dev["T3"] == "pending" and task["status"] == "sent"
    # Охрана предупреждена по независимому каналу (шлюз недоступен)
    titles = [n["title"] for n in api("GET", "/notifications", "guard").json()]
    assert any("Шлюз СКУД недоступен" in t for t in titles) and any("Отключите пропуск" in t for t in titles)
    # Через 5 минут без подтверждения — руководителю охраны
    clock.advance(minutes=6)
    run_worker()
    task = api("GET", "/hr/revocations", "guard_head").json()[0]
    assert task["status"] == "manual_check"
    assert any(i["kind"] == "revocation_unconfirmed" for i in api("GET", "/incidents", "guard_head").json())
    # Оператор подтверждает терминал: исполнитель и время обязательны
    t3 = [i for i in task["items"] if i["device"] == "T3"][0]
    api("POST", f"/hr/revocations/{task['id']}/items/{t3['deviceId']}/confirm", "guard_head",
        json={"at": clock.now().isoformat()}, expect=200)
    task = api("GET", "/hr/revocations", "guard_head").json()[0]
    assert task["status"] != "confirmed"  # работа открыта до обработки шаблона
    api("POST", f"/hr/revocations/{task['id']}/template-removed", "guard_head", expect=200)
    task = api("GET", "/hr/revocations", "guard_head").json()[0]
    assert task["status"] == "confirmed"
    # Проход по отозванному допуску — инцидент
    api("POST", "/test/gate/devices/T3/online", json={"online": True}, expect=200)
    assert api.gate("T1", "rev-1", "S-HR-012", "in", clock.now()).json()["decision"] == "deny"
    # Повтор сообщения HR не создаёт вторую задачу
    api("POST", "/hr/employment-events", "hr", json=body, expect=200)
    assert len(api("GET", "/hr/revocations", "guard_head").json()) == 1


def test_a06_lesson_care_plan(api):
    ids = api.ids
    clock.set_now(clock.at_local(clock.today_local(), 9, 0))
    care_sid = str(ids["care_student"])
    lesson = [l for l in api("GET", "/lessons", "teacher_rus").json() if "8А" in l["label"]][0]
    roster = api("GET", f"/lessons/{lesson['id']}/roster", "teacher_rus", expect=200).json()
    flags = {s["id"]: s["hasPlan"] for s in roster["students"]}
    assert flags[care_sid] is True and sum(flags.values()) == 1
    # Отметка урока
    for s in roster["students"][:3]:
        api("POST", f"/lessons/{lesson['id']}/attendance", "teacher_rus", expect=200,
            json={"studentId": s["id"], "status": "present"})
    # Назначенный учитель читает выдержку; посторонний учитель и охрана — нет
    brief = api("GET", f"/care/briefs/{care_sid}", "teacher_rus", params={"context": f"lesson:{lesson['id']}"},
                expect=200).json()
    assert brief["diagnosis"] is None  # диагноз виден лишь конкретному сотруднику с правом
    api("GET", f"/care/briefs/{care_sid}", "teacher_phys", params={"context": f"lesson:{lesson['id']}"}, expect=404)
    api("GET", f"/care/briefs/{care_sid}", "guard", params={"context": f"lesson:{lesson['id']}"}, expect=404)
    api("GET", f"/care/briefs/{care_sid}", ids["guardians"][5], expect=404)
    # Классный руководитель с правом видит диагноз
    assert api("GET", f"/care/briefs/{care_sid}", "homeroom8a", expect=200).json()["diagnosis"]
    # Ознакомление: «Не найдено» → задача медработнику и дежурному
    api("POST", f"/care/briefs/{care_sid}/ack", "teacher_rus", expect=200,
        json={"context": f"lesson:{lesson['id']}", "read": True, "supplies": "not_found"})
    assert any("не найдены" in n["title"] for n in api("GET", "/notifications", "nurse").json())
    assert any("не найдены" in n["title"] for n in api("GET", "/notifications", "duty").json())
    api("POST", f"/care/briefs/{care_sid}/ack", "teacher_rus", expect=200,
        json={"context": f"lesson:{lesson['id']}", "read": True, "supplies": "ok"})
    b = api("GET", f"/care/briefs/{care_sid}", "teacher_rus", params={"context": f"lesson:{lesson['id']}"}).json()
    assert b["acknowledged"]
    # Новая версия плана → требуется новое ознакомление
    d = clock.today_local()
    v = api("POST", f"/care/plans/{care_sid}/versions", "nurse", expect=200, json={
        "author": "Синтетический врач", "documentDate": str(d), "reviewDue": str(d + timedelta(days=90)),
        "signs": "Обновлённые признаки", "actions": "Обновлённые действия", "suppliesLocation": "Медкабинет",
        "authorizedPersons": "Медсестра", "emergencyContacts": "внутр. 105"}).json()
    api("POST", f"/care/plans/{care_sid}/versions", "teacher_rus", expect=403, json={})
    api("POST", f"/care/versions/{v['id']}/publish", "nurse", expect=200)
    b = api("GET", f"/care/briefs/{care_sid}", "teacher_rus", params={"context": f"lesson:{lesson['id']}"}).json()
    assert b["version"] == 2 and not b["acknowledged"]
    # Журнал просмотров в медицинской БД
    from app.db import SessionCare
    from app.models.care import CareAudit
    cdb = SessionCare()
    acts = [a.action for a in cdb.query(CareAudit).all()]
    cdb.close()
    assert "brief.read" in acts and "brief.denied" in acts and "diagnosis.read" in acts


def test_doctor_invite_upload(api):
    ids = api.ids
    sid = str(ids["students"]["8Б"][0])
    inv = api("POST", f"/care/plans/{sid}/invites", "nurse", expect=200,
              json={"doctorName": "Доктор Синтетический", "doctorLicense": "LIC-1"}).json()
    token = inv["link"].rsplit("/", 1)[1]
    r = api.c.post(f"/doctor/{token}", data={"code": "000000", "license": "LIC-1", "documentDate": "2026-12-01",
                                              "reviewDue": "2027-06-01", "signs": "s", "actions": "a",
                                              "suppliesLocation": "l", "authorizedPersons": "p",
                                              "emergencyContacts": "c"},
                   files={"file": ("doc.pdf", b"%PDF-1.4 synthetic", "application/pdf")})
    assert r.status_code == 403
    r = api.c.post(f"/doctor/{token}", data={"code": inv["testCheckCode"], "license": "LIC-1",
                                              "documentDate": "2026-12-01", "reviewDue": "2027-06-01", "signs": "s",
                                              "actions": "a", "suppliesLocation": "l", "authorizedPersons": "p",
                                              "emergencyContacts": "c"},
                   files={"file": ("doc.pdf", b"%PDF-1.4 synthetic", "application/pdf")})
    assert r.status_code == 200, r.text
    # Файл хранится зашифрованным
    from app.db import SessionCare
    from app.models.care import CareFile
    cdb = SessionCare()
    f = cdb.query(CareFile).one()
    raw = open(f.storage_path, "rb").read()
    cdb.close()
    assert b"PDF" not in raw
