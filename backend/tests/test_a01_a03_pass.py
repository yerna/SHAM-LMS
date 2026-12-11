"""A01–A03: изоляция данных, двухэтапное согласование, погашение пропуска, сроки и инциденты."""
from datetime import timedelta

from app import clock


def mk_permit(api, who="parent", student=None, type_="temporary_exit", start_h=10, end_h=11, pickup="self"):
    ids = api.ids
    student = student or ids["students"]["8А"][0]
    d = clock.today_local()
    body = {"studentId": str(student), "type": type_, "from": clock.at_local(d, start_h).isoformat(),
            "until": clock.at_local(d, end_h).isoformat(), "reason": "Визит к стоматологу",
            "pickupMode": pickup, "pickupName": "Бабушка Ахметова Р." if pickup == "person" else None}
    guardian = ids["guardians"][ids["students"]["8А"].index(student)]
    r = api("POST", "/permits", guardian, json=body)
    assert r.status_code == 201, r.text
    return r.json()


def approve_both(api, p):
    p = api("POST", f"/permits/{p['id']}/decisions", "homeroom8a", expect=200,
            json={"version": p["currentVersion"], "stage": "homeroom", "decision": "approve"}).json()
    return api("POST", f"/permits/{p['id']}/decisions", "deputy", expect=200,
               json={"version": p["currentVersion"], "stage": "deputy", "decision": "approve"}).json()


def subs_import(api, rows, exported_at):
    csv = "date;period;class;change_type;new_teacher\n" + "\n".join(";".join(r) for r in rows)
    meta = '{"exportedAt": "%s"}' % exported_at.isoformat()
    r = api("POST", "/imports/preview", "admin", files={"file": ("zameny.csv", csv.encode(), "text/csv")},
            data={"profile": "edupage_substitutions", "meta": meta}, expect=200).json()
    assert r["status"] == "previewed", r
    return api("POST", f"/imports/{r['id']}/commit", "admin", json={"previewHash": r["previewHash"]}, expect=200).json()


def test_a01_foreign_family_and_substitution(api):
    ids = api.ids
    p = mk_permit(api)
    # Родитель другой семьи: заявка и портфолио закрыты и по прямой ссылке
    api("GET", f"/permits/{p['id']}", "guardian_8b", expect=404)
    api("GET", f"/portfolio/{ids['students']['8А'][0]}", "guardian_8b", expect=404)
    api("POST", "/permits", "guardian_8b", expect=404, json={
        "studentId": str(ids["students"]["8А"][0]), "type": "leave_for_day",
        "from": clock.now().isoformat(), "until": (clock.now() + timedelta(hours=2)).isoformat(),
        "reason": "x", "pickupMode": "self"})
    # Неподтверждённая связь не даёт доступа к ребёнку
    api("POST", "/permits", "guardian_pending", expect=404, json={
        "studentId": str(ids["students"]["8Б"][0]), "type": "leave_for_day",
        "from": clock.now().isoformat(), "until": (clock.now() + timedelta(hours=2)).isoformat(),
        "reason": "x", "pickupMode": "self"})
    # Замещение: учитель английского замещает физику 8А на 3-м уроке
    d = clock.today_local()
    subs_import(api, [(str(d), "3", "8А", "замена", "ESI")], clock.now() - timedelta(minutes=30))
    lessons = api("GET", "/lessons", "substitute", expect=200).json()
    phys = [l for l in lessons if l["period"] == 3 and "Физика" in l["label"]]
    assert phys, lessons
    lid = phys[0]["id"]
    roster = api("GET", f"/lessons/{lid}/roster", "substitute", expect=200).json()
    care_sid = str(ids["care_student"])
    assert any(s["id"] == care_sid and s["hasPlan"] for s in roster["students"])
    assert not any(s["hasPlan"] for s in roster["students"] if s["id"] != care_sid)
    api("GET", f"/care/briefs/{care_sid}", "substitute", params={"context": f"lesson:{lid}"}, expect=200)
    # Исходный учитель на время замены не видит урок
    api("GET", f"/lessons/{lid}/roster", "teacher_phys", expect=404)
    # Замещение прекращено: диспетчер публикует возврат урока исходному педагогу
    subs_import(api, [(str(d), "3", "8А", "замена", "TAZ")], clock.now() - timedelta(minutes=10))
    api("GET", f"/lessons/{lid}/roster", "substitute", expect=404)
    api("GET", f"/care/briefs/{care_sid}", "substitute", params={"context": f"lesson:{lid}"}, expect=404)
    api("GET", f"/lessons/{lid}/roster", "teacher_phys", expect=200)


def test_a01_substitution_expires_next_day(api):
    d = clock.today_local()
    subs_import(api, [(str(d), "3", "8А", "замена", "ESI")], clock.now() - timedelta(minutes=30))
    lid = [l for l in api("GET", "/lessons", "substitute").json() if l["period"] == 3][0]["id"]
    clock.advance(days=1)
    api._tokens.clear()  # сеанс истёк, новый вход
    api("GET", f"/lessons/{lid}/roster", "substitute", expect=404)


def test_a02_two_approvals_new_version_two_posts(api):
    ids = api.ids
    clock.set_now(clock.at_local(clock.today_local(), 9, 30))
    sref = "K00001"  # СКУД-идентификатор первого ученика 8А
    p = mk_permit(api)
    # Порядок: завуч не может решать до классного руководителя
    api("POST", f"/permits/{p['id']}/decisions", "deputy", expect=409,
        json={"version": 1, "stage": "deputy", "decision": "approve"})
    # Чужой классный руководитель — запись скрыта (404)
    api("POST", f"/permits/{p['id']}/decisions", "homeroom8b", expect=404,
        json={"version": 1, "stage": "homeroom", "decision": "approve"})
    p = api("POST", f"/permits/{p['id']}/decisions", "homeroom8a", expect=200,
            json={"version": 1, "stage": "homeroom", "decision": "approve"}).json()
    assert p["status"] == "homeroom_approved"
    # После первого одобрения пропуска нет
    assert not [x for x in api("GET", "/post/board", "guard", expect=200).json()["permits"] if x["id"] == p["id"]]
    r = api.gate("T1", "e-1", sref, "out", clock.at_local(clock.today_local(), 10, 5))
    assert r.json()["decision"] == "incident"
    # Родитель меняет срок → новая версия, одобрения нужны заново
    p = api("POST", f"/permits/{p['id']}/versions", ids["guardians"][0], expect=200, json={
        "type": "temporary_exit", "from": clock.at_local(clock.today_local(), 10, 30).isoformat(),
        "until": clock.at_local(clock.today_local(), 11, 30).isoformat(), "reason": "Перенос приёма",
        "pickupMode": "self"}).json()
    assert p["currentVersion"] == 2 and p["status"] == "submitted"
    # Решение по устаревшей версии — конфликт
    api("POST", f"/permits/{p['id']}/decisions", "homeroom8a", expect=409,
        json={"version": 1, "stage": "homeroom", "decision": "approve"})
    p = approve_both(api, p)
    assert p["status"] == "published"
    board = api("GET", "/post/board", "guard").json()["permits"]
    card = [x for x in board if x["id"] == p["id"]][0]
    assert "reason" not in card  # причина видна только участникам согласования
    # Выход на двух постах: один физический выход погашает один пропуск
    clock.set_now(clock.at_local(clock.today_local(), 10, 40))
    g1 = api.gate("T1", "e-2", sref, "out", clock.now(), "granted").json()
    g2 = api.gate("T3", "e-3", sref, "out", clock.now(), "granted").json()
    assert g1["decision"] == "allow" and g2["decision"] == "deny"
    assert api.gate("T1", "e-4", sref, "out", clock.now(), "passed").json()["decision"] == "allow"
    # Повтор того же события — прежний результат
    assert api.gate("T1", "e-4", sref, "out", clock.now(), "passed").json()["duplicate"] is True
    # Второй физический выход — уже без разрешения
    assert api.gate("T3", "e-5", sref, "out", clock.now(), "passed").json()["decision"] == "incident"
    assert api("GET", f"/permits/{p['id']}", "deputy").json()["status"] == "exited"


def test_a02_double_approval_same_person_blocked(api):
    """Двойное одобрение одним лицом блокируется (§4)."""
    from app.db import SessionMain
    from app.models import RoleAssignment
    db = SessionMain()
    db.add(RoleAssignment(person_id=api.ids["homeroom8a"], role="deputy", valid_from=clock.now() - timedelta(days=1)))
    db.commit()
    db.close()
    p = mk_permit(api)
    api("POST", f"/permits/{p['id']}/decisions", "homeroom8a", expect=200,
        json={"version": 1, "stage": "homeroom", "decision": "approve"})
    api("POST", f"/permits/{p['id']}/decisions", "homeroom8a", expect=403,
        json={"version": 1, "stage": "deputy", "decision": "approve"})


def test_idempotency_key(api):
    ids = api.ids
    body = {"studentId": str(ids["students"]["8А"][0]), "type": "leave_for_day",
            "from": clock.now().isoformat(), "until": (clock.now() + timedelta(hours=3)).isoformat(),
            "reason": "Семейные обстоятельства", "pickupMode": "self"}
    h = {"Idempotency-Key": "key-123"}
    r1 = api("POST", "/permits", ids["guardians"][0], json=body, headers=dict(h), expect=201).json()
    r2 = api("POST", "/permits", ids["guardians"][0], json=body, headers=dict(h), expect=201).json()
    assert r1["id"] == r2["id"]
    body["reason"] = "Другое"
    err = api("POST", "/permits", ids["guardians"][0], json=body, headers=dict(h), expect=409).json()
    assert err["error"]["code"] == "idempotency_conflict" and err["error"]["requestId"]


def run_worker():
    from app.worker import run_once
    return run_once()


def test_a03_expiry_incidents_escalation(api):
    ids = api.ids
    day = clock.today_local()
    clock.set_now(clock.at_local(day, 9, 0))
    s = ids["students"]["8А"]
    # 1) выход с возвратом — ученик вышел и не вернулся
    p1 = approve_both(api, mk_permit(api, student=s[0], type_="temporary_exit", start_h=9, end_h=10))
    # 2) выход с возвратом без факта выхода
    p2 = approve_both(api, mk_permit(api, student=s[1], type_="temporary_exit", start_h=9, end_h=10))
    # 3) уход до конца дня
    p3 = approve_both(api, mk_permit(api, student=s[3], type_="leave_for_day", start_h=9, end_h=10))
    clock.set_now(clock.at_local(day, 9, 15))
    api.gate("T1", "x-1", "K00001", "out", clock.now())
    api.gate("T1", "x-2", "K00004", "out", clock.now())
    assert api("GET", f"/permits/{p3['id']}", "deputy").json()["status"] == "closed"
    clock.set_now(clock.at_local(day, 10, 0, ) + timedelta(seconds=30))
    run_worker()
    inc = [i for i in api("GET", "/incidents", "duty", expect=200).json() if i["kind"] == "return_not_confirmed"]
    assert len(inc) == 1 and inc[0]["studentId"] == str(s[0])
    assert inc[0]["notifiedAt"] is not None  # уведомление в пределах 60 секунд
    assert api("GET", f"/permits/{p2['id']}", "deputy").json()["status"] == "expired_unused"
    run_worker()  # повторный проход не создаёт второй инцидент
    assert len([i for i in api("GET", "/incidents", "duty").json() if i["kind"] == "return_not_confirmed"]) == 1
    # Классный руководитель тоже уведомлён
    notes = api("GET", "/notifications", "homeroom8a").json()
    assert any(n["entityId"] == inc[0]["id"] and n["ackRequired"] for n in notes)
    # Молчание 5 минут → эскалация завучу
    clock.advance(minutes=6)
    run_worker()
    i = api("GET", f"/incidents/{inc[0]['id']}", "duty").json()
    assert i["status"] == "escalated"
    assert any(n["entityId"] == inc[0]["id"] for n in api("GET", "/notifications", "deputy").json())
    # Завуч подтверждает получение, записывает попытку связи
    api("POST", f"/incidents/{i['id']}/ack", "deputy", expect=200)
    api("POST", f"/incidents/{i['id']}/actions", "deputy", expect=200,
        json={"action": "contact_attempt", "note": "Звонок представителю: не ответил"})
    # Поздний вход сохраняется и связывается с инцидентом
    clock.advance(minutes=20)
    api.gate("T1", "x-3", "K00001", "in", clock.now())
    i = api("GET", f"/incidents/{i['id']}", "duty").json()
    assert "returnedAt" in i["details"] and any(a["action"] == "linked" for a in i["actions"])
    assert api("GET", f"/permits/{p1['id']}", "deputy").json()["returnAt"] is not None
    api("POST", f"/incidents/{i['id']}/close", "duty", expect=422, json={"basis": ""})
    api("POST", f"/incidents/{i['id']}/close", "duty", expect=200, json={"basis": "Ученик вернулся, проверен лично"})


def test_exit_without_permit_notifies_teachers(api):
    clock.set_now(clock.at_local(clock.today_local(), 10, 0))
    r = api.gate("T1", "np-1", "K00002", "out", clock.now()).json()
    assert r["decision"] == "incident"
    inc = api("GET", f"/incidents/{r['incidentId']}", "duty", expect=200).json()
    assert inc["kind"] == "exit_without_permit" and inc["details"]["lessons"]
    # учителю сообщено о затронутых уроках; проход не проставляет явку
    assert any("без разрешения" in n["title"] for n in api("GET", "/notifications", "teacher_phys").json())


def test_manual_post_and_paper_log(api):
    """GATE-03: ручное подтверждение и запись из бумажного журнала с причиной."""
    ids = api.ids
    clock.set_now(clock.at_local(clock.today_local(), 8, 20))
    sid = str(ids["students"]["8А"][5])
    api("POST", "/post/passages", "guard", expect=200,
        json={"checkpointId": str(ids["cp_main"]), "personId": sid, "direction": "in"})
    api("POST", "/post/passages", "guard", expect=422,
        json={"checkpointId": str(ids["cp_main"]), "personId": sid, "direction": "out", "source": "paper"})
    api("POST", "/post/passages", "duty", expect=200,
        json={"checkpointId": str(ids["cp_main"]), "personId": sid, "direction": "out", "source": "paper",
              "occurredAt": clock.now().isoformat(), "note": "Связь восстановлена, перенос из журнала"})
    api("POST", "/post/passages", "teacher_rus", expect=403,
        json={"checkpointId": str(ids["cp_main"]), "personId": sid, "direction": "in"})
