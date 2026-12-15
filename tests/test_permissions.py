from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.bale import BaleClient, Update
from app.cli import provision
from app.models import Audit, Outbox, ReceivedUpdate, RoleAssignment, SystemState, User, now
from app.runtime import Runtime
from app.services import DelegationService, RuleError, Service


def test_deputy_delegation_expires_without_losing_operational_access(database):
    with Session(database) as db, db.begin():
        provision(db, 100, "مالک")
        deputy = User(bale_id=101, name="معاون", status="ACTIVE")
        db.add(deputy)
        db.flush()
        db.add(RoleAssignment(user_id=deputy.id, role="DEPUTY"))
        state = db.get(SystemState, 1)
        owner = db.scalar(select(User).where(User.bale_id == 100))
        service = Service(db, deputy, state)
        service.check("operate")
        with pytest.raises(RuleError):
            service.check("archive")
        with pytest.raises(RuleError):
            DelegationService(service).change("emergency", 1)
        state.emergency_minutes = 60
        state.emergency_grants = ["archive"]
        DelegationService(Service(db, owner, state)).change("start", minutes=30, delay=1, grants=["projects"])
        with pytest.raises(RuleError):
            Service(db, deputy, state).check("projects")
        DelegationService(Service(db, owner, state)).change("stop")
        DelegationService(service).change("emergency", 15)
        active = Service(db, deputy, state)
        active.check("archive")
        with pytest.raises(RuleError):
            active.manage_user(owner.id, "disable")
        assert db.scalar(select(Outbox)).payload["chat_id"] == 100
        assert db.scalar(select(Audit).where(Audit.action == "delegation_emergency")).actor_id == deputy.id
        state.delegation = {"start": (now() - timedelta(hours=2)).isoformat(),
                            "end": (now() - timedelta(hours=1)).isoformat(), "grants": ["archive"]}
        expired = Service(db, deputy, state)
        expired.check("operate")
        with pytest.raises(RuleError):
            expired.check("archive")


def test_postgresql_duplicate_updates_are_serialized(database, settings):
    if database.dialect.name != "postgresql":
        pytest.skip("This test checks PostgreSQL row locking")
    update = Update.model_validate({"update_id": 88, "message": {
        "from": {"id": 200, "first_name": "کاربر"}, "chat": {"id": 200, "type": "private"}, "text": "/start",
    }})
    name = Update.model_validate({"update_id": 89, "message": {
        "from": {"id": 200}, "chat": {"id": 200, "type": "private"}, "text": "محمد احمدی",
    }})
    with httpx.Client(transport=httpx.MockTransport(lambda request: pytest.fail(str(request)))) as client:
        runtime = Runtime(database, settings, BaleClient("test", client))
        with ThreadPoolExecutor(max_workers=4) as threads:
            list(threads.map(runtime.update, [update] * 8))
            list(threads.map(runtime.update, [name] * 8))
    with Session(database) as db:
        for model, count in ((User, 1), (ReceivedUpdate, 2), (Outbox, 2), (Audit, 1)):
            assert db.scalar(select(func.count()).select_from(model)) == count
