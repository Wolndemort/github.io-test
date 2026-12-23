from pathlib import Path


ROOT = Path(__file__).parents[1]


def test_coach_has_manual_checkin_permission():
    source = (ROOT / "services/staff_permissions.py").read_text(encoding="utf-8")
    assert '"coach"' in source and '"manual_checkin"' in source


def test_staff_webapp_has_both_checkin_modes_and_search():
    source = (ROOT / "admin_module/webapp_client_cabinet.py").read_text(encoding="utf-8")
    page = (ROOT / "templates/staff_checkin.html").read_text(encoding="utf-8")
    script = (ROOT / "static/web/advance-checkin.js").read_text(encoding="utf-8")
    assert "/webapp/staff-checkin/search" in source
    assert "open_turnstile" in source
    assert "open_turnstile = bool" in source
    assert "open_turnstile=open_turnstile" in source
    assert "Без турникета" in script and "С турникетом" in script
    assert "encodeURIComponent(q)" in script


def test_staff_search_exposes_discipline_and_remaining_visits():
    source = (ROOT / "admin_module/webapp_client_cabinet.py").read_text(encoding="utf-8")
    page = (ROOT / "static/web/advance-checkin.js").read_text(encoding="utf-8")
    assert '"discipline": discipline_name or discipline_code' in source
    assert '"remaining_lessons": remaining_lessons' in source
    assert '"reserve_pending": reserve_pending' in source
    assert "can_edit_birthday" in source
    assert "birthday-edit-button" in page
    assert "client-cabinet/student/birthday" in page
    assert "Остаток" in page
    assert "Дисциплина" in page


def test_manual_bot_checkin_uses_no_relay_mode():
    source = (ROOT / "handlers/admin_option.py").read_text(encoding="utf-8")
    assert "open_turnstile=use_relay" in source
    assert "без турникета" in source and "с турникетом" in source
