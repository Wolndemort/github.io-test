from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from services.gate_control import process_athlete_gate_pass


def make_db(student, club):
    db = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                SimpleNamespace(scalar_one_or_none=lambda: student),
                SimpleNamespace(scalar_one_or_none=lambda: club),
                SimpleNamespace(scalars=lambda: SimpleNamespace(first=lambda: None)),
            ]
        ),
        commit=AsyncMock(),
        rollback=AsyncMock(),
        flush=AsyncMock(),
        add=Mock(),
    )
    return db


def make_student(**overrides):
    values = {
        "id": 1,
        "club_id": 10,
        "name": "Тестовый атлет",
        "parent_id": 99,
        "expire_date": datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=30),
        "balance_lessons": 5,
        "last_visit": None,
        "is_frozen": 0,
        "frozen_at": None,
        "frozen_days": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class FakeRedis:
    def __init__(self):
        self.values = {}

    async def set(self, key, value, ex=None, px=None, nx=False):
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True

    async def delete(self, key):
        self.values.pop(key, None)
        return 1


@pytest.mark.asyncio
async def test_gate_rejects_student_from_another_club():
    student = make_student(club_id=20)
    db = make_db(student, None)

    result = await process_athlete_gate_pass(
        1, db, {}, expected_club_id=10
    )

    assert result == {"success": False, "message": "Атлет не найден в этом клубе."}
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_gate_rejects_expired_student_without_changing_balance():
    student = make_student(
        expire_date=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1)
    )
    db = make_db(student, SimpleNamespace(id=10, name="Клуб"))

    result = await process_athlete_gate_pass(1, db, {}, expected_club_id=10)

    assert result["success"] is False
    assert "истек" in result["message"]
    assert student.balance_lessons == 5
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_gate_opens_new_session_and_logs_visit():
    student = make_student()
    db = make_db(student, SimpleNamespace(id=10, name="Клуб"))

    result = await process_athlete_gate_pass(1, db, {}, expected_club_id=10)

    assert result["success"] is True
    assert result["is_inside_session"] is False
    assert student.last_visit is not None
    db.commit.assert_awaited_once()
    db.add.assert_called_once()


@pytest.mark.asyncio
async def test_gate_activates_paid_reserve_before_advance_warning(monkeypatch):
    student = make_student(balance_lessons=0)
    db = make_db(student, SimpleNamespace(id=10, name="Клуб"))

    async def activate_reserve(student, db, club_settings, *, now):
        student.expire_date = now + timedelta(days=30)
        student.balance_lessons = 999
        return {"activated": ("30.01.2027", None)}

    monkeypatch.setattr(
        "services.gate_control.activate_reserved_subscription_on_checkin",
        activate_reserve,
    )
    result = await process_athlete_gate_pass(
        1,
        db,
        {},
        expected_club_id=10,
        require_advance_confirmation=True,
    )

    assert result["success"] is True
    assert result["reserve_activated"] is True
    assert result["is_advance_visit"] is False


@pytest.mark.asyncio
async def test_client_gate_requires_birthday_but_staff_override_only_warns():
    student = make_student(birthday=None)
    club = SimpleNamespace(id=10, name="РљР»СѓР±")

    client_db = make_db(student, club)
    blocked = await process_athlete_gate_pass(1, client_db, {}, expected_club_id=10)
    assert blocked["success"] is False
    client_db.commit.assert_not_awaited()

    staff_student = make_student(birthday=None)
    staff_db = make_db(staff_student, club)
    allowed = await process_athlete_gate_pass(1, staff_db, {}, expected_club_id=10, require_birthday=False)
    assert allowed["success"] is True
    assert allowed["birthday_warning"] is True


@pytest.mark.asyncio
async def test_gate_rejects_rapid_repeat():
    recent_visit = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=2)
    student = make_student(last_visit=recent_visit)
    db = make_db(student, SimpleNamespace(id=10, name="Клуб"))

    result = await process_athlete_gate_pass(1, db, {}, expected_club_id=10)

    assert result["success"] is False
    assert "Не спамьте" in result["message"]
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_gate_early_unfreeze_returns_paid_freeze_duration():
    student = make_student(
        is_frozen=1,
        frozen_at=datetime.now(timezone.utc).replace(tzinfo=None),
        frozen_days=30,
        expire_date=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=40),
    )
    db = make_db(student, SimpleNamespace(id=10, name="Клуб"))

    result = await process_athlete_gate_pass(
        1, db, {"limits": {"freeze_days_step": 7}}, expected_club_id=10
    )

    assert result["success"] is True
    assert result["returned_early_days"] == 30
    assert student.is_frozen == 0
    assert student.frozen_at is None
    assert student.frozen_days is None
    assert student.expire_date <= datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=11)


@pytest.mark.asyncio
async def test_gate_early_unfreeze_legacy_freeze_uses_club_step():
    student = make_student(
        is_frozen=1,
        frozen_at=datetime.now(timezone.utc).replace(tzinfo=None),
        frozen_days=None,
        expire_date=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=20),
    )
    db = make_db(student, SimpleNamespace(id=10, name="Клуб"))

    result = await process_athlete_gate_pass(
        1, db, {"limits": {"freeze_days_step": 7}}, expected_club_id=10
    )

    assert result["success"] is True
    assert result["returned_early_days"] == 7


@pytest.mark.asyncio
async def test_gate_rolls_back_session_when_turnstile_rejects():
    student = make_student()
    db = make_db(student, SimpleNamespace(id=10, name="Клуб"))
    with pytest.MonkeyPatch.context() as mp:
        async def reject_turnstile(config):
            return False

        mp.setattr("handlers.skud.trigger_dingtian_turnstile", reject_turnstile)
        result = await process_athlete_gate_pass(
            1,
            db,
            {"turnstile": {"enabled": True, "base_url": "http://gate"}},
            expected_club_id=10,
        )

    assert result["success"] is False
    assert "Реле" in result["message"]
    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_gate_skips_double_relay_call_for_same_club_lock():
    club = SimpleNamespace(id=10, name="Клуб")
    redis = FakeRedis()
    first_student = make_student(id=1, name="Атлет 1", club_id=10, last_visit=None)
    second_student = make_student(id=2, name="Атлет 2", club_id=10, last_visit=None)

    first_db = make_db(first_student, club)
    second_db = make_db(second_student, club)
    relay_calls = []

    async def open_turnstile(config):
        relay_calls.append(config)
        return True

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("handlers.skud.trigger_dingtian_turnstile", open_turnstile)

        first_result = await process_athlete_gate_pass(
            1,
            first_db,
            {"turnstile": {"enabled": True, "base_url": "http://gate"}},
            expected_club_id=10,
            redis=redis,
        )
        second_result = await process_athlete_gate_pass(
            2,
            second_db,
            {"turnstile": {"enabled": True, "base_url": "http://gate"}},
            expected_club_id=10,
            redis=redis,
        )

    assert first_result["success"] is True
    assert second_result["success"] is True
    assert first_result["turnstile_status"] == "✅ Турникет открыт"
    assert second_result["turnstile_status"] == "ℹ️ Турникет уже открывается"
    assert len(relay_calls) == 1
