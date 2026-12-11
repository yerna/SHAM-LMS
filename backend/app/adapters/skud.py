"""Адаптер локального шлюза СКУД (GATE-02, HR-01).

Интерфейс неизвестного терминала описан как адаптер; имитатор заменяется только после испытания с поставщиком (§16).
* SkudSimulator — ТЕСТОВЫЙ РЕЖИМ: доступные терминалы подтверждают отключение, недоступные — нет.
* HttpSkudGateway — каркас для шлюза поставщика (REST), включается SKUD_GATEWAY_URL после обследования.
"""
import os

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import RevocationItem, GateDevice


class SkudSimulator:
    mode = "simulator"

    def __init__(self, db: Session):
        self.db = db

    def send_revocation(self, task_id, person_ref: str | None) -> dict:
        from ..services.hr import confirm_item, mark_sent
        from ..models import RevocationTask
        task = self.db.get(RevocationTask, task_id)
        items = self.db.scalars(select(RevocationItem).where(RevocationItem.task_id == task_id)).all()
        online = [i.device_id for i in items if self.db.get(GateDevice, i.device_id).online]
        mark_sent(self.db, task, set(online))
        for dev in online:
            confirm_item(self.db, task_id, dev, method="device")
        return {"sent": len(online), "offline": len(items) - len(online)}


class HttpSkudGateway:
    mode = "gateway"

    def __init__(self, db: Session):
        self.db = db
        self.url = os.environ.get("SKUD_GATEWAY_URL", "")
        self.key = os.environ.get("SKUD_GATEWAY_KEY", "")

    def send_revocation(self, task_id, person_ref: str | None) -> dict:
        from ..services.hr import mark_sent
        from ..models import RevocationTask
        r = httpx.post(f"{self.url}/revocations", json={"taskId": str(task_id), "personRef": person_ref},
                       headers={"X-Gateway-Key": self.key}, timeout=10)
        r.raise_for_status()
        mark_sent(self.db, self.db.get(RevocationTask, task_id))
        return r.json()


def get_gateway(db: Session):
    if os.environ.get("SKUD_GATEWAY_URL"):
        return HttpSkudGateway(db)
    return SkudSimulator(db)
