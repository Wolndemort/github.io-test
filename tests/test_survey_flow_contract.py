from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.surveys import _matches_filters, _multi_question_keyboard


ROOT = Path(__file__).parents[1]


@pytest.mark.asyncio
async def test_filter_only_manual_survey_accepts_student_without_visit():
    student = SimpleNamespace(id=7, club_id=2, discipline="boxing", expire_date=None, last_visit=None)
    survey = SimpleNamespace(filters={"absence_days": None, "disciplines": ["boxing"], "tariffs": [], "require_no_renewal": False}, trigger_days=None)
    club = SimpleNamespace(id=2)
    session = SimpleNamespace(scalar=AsyncMock(return_value=None))

    matched, cycle = await _matches_filters(session, club, student, survey, datetime(2026, 12, 28))

    assert matched is True
    assert "activity:none" in cycle


def test_multi_question_keyboard_has_toggle_and_done_actions():
    question = SimpleNamespace(id=11, options=["Утро", "Вечер"])

    keyboard = _multi_question_keyboard(20, question, selected_mask=1)
    callbacks = [button.callback_data for row in keyboard.inline_keyboard for button in row]

    assert "survey_multi:20:11:1:0" in callbacks
    assert "survey_multi:20:11:1:1" in callbacks
    assert "survey_multi_done:20:11:1" in callbacks


def test_survey_frontend_uses_dedicated_resend_route_and_multi_editor():
    template = (ROOT / "templates/admin_surveys.html").read_text(encoding="utf-8")

    assert "/webapp/admin-surveys/${context.surveyId}/resend" in template
    assert "option value=\"multi\"" in template
    assert "Будут выбраны все недоставленные отправки" in template
    assert template.count("$('create').onclick") == 1
