from pathlib import Path


ROOT = Path(__file__).parents[1]


def test_webapp_cash_subscription_is_separate_from_bot_and_uses_manager_permission():
    api = (ROOT / "admin_module/api.py").read_text(encoding="utf-8")
    page = (ROOT / "templates/admin_cash_subscription.html").read_text(encoding="utf-8")
    buttons = (ROOT / "handlers/buttons.py").read_text(encoding="utf-8")
    assert '@router.get("/webapp/admin-cash-subscription"' in api
    assert '@router.post("/webapp/admin-cash-subscription"' in api
    assert 'verify_webapp_staff(club, init_data, db, "cash_view")' in api
    assert 'verify_webapp_staff(club, payload.init_data, db, "cash_view")' in api
    assert 'provider_payment_id=f"CASH:{order_id}"' in api
    assert "await add_abon" in api
    assert "/webapp/admin-cash-subscription" in buttons
    assert "Поиск атлета" in page or "Поиск по имени" in page
    assert "до ${until}" in page or "Продано до" in page


def test_cash_sale_supports_multi_select_and_shows_selected_athletes():
    page = (ROOT / "templates/admin_cash_subscription.html").read_text(encoding="utf-8")
    assert "selectedStudents" in page
    assert "selected-chip" in page
    assert "bulk_" in page
    assert "Promise.all(selectedStudents.map" in page
    assert "Вы оформляете абонемент" in page


def test_cashier_does_not_have_cash_view_permission():
    permissions = (ROOT / "services/staff_permissions.py").read_text(encoding="utf-8")
    assert '"cashier": {"cash_sale", "products_view", "products_manage", "forecast_view"}' in permissions
    assert '"manager": {"cash_sale", "products_view", "products_manage", "cash_view"' in permissions


def test_cash_subscription_keeps_telegram_auth_when_opened_in_browser():
    page = (ROOT / "templates/admin_cash_subscription.html").read_text(encoding="utf-8")
    assert "tg.initData||new URLSearchParams(window.location.search).get('init_data')||''" in page


def test_cash_subscription_restores_active_automatic_discounts_after_tariff_switch():
    page = (ROOT / "templates/admin_cash_subscription.html").read_text(encoding="utf-8")
    assert "function restoreAutomaticDiscounts()" in page
    assert "selected.auto_discount_ids" in page
    assert "discipline.addEventListener('change',()=>{restoreAutomaticDiscounts();fill(true)})" in page
    assert "tariff.addEventListener('change',()=>{restoreAutomaticDiscounts();fill(false)})" in page


def test_cash_subscription_builds_order_before_extending_subscription():
    api = (ROOT / "admin_module/api.py").read_text(encoding="utf-8")
    order_pos = api.index("payment_order = PaymentOrder(")
    abon_pos = api.index("abon_result = await add_abon(")
    assert order_pos < abon_pos
    assert "db.add(payment_order)" in api


def test_cash_sale_allows_admin_to_finish_without_birthday_and_offers_inline_update():
    api = (ROOT / "admin_module/api.py").read_text(encoding="utf-8")
    page = (ROOT / "templates/admin_cash_subscription.html").read_text(encoding="utf-8")
    assert '"birthday": s.birthday.isoformat() if s.birthday else None' in api
    assert "if age_error and student.birthday:" in api
    assert 'id="birthdayNotice"' in page
    assert 'id="saveBirthday"' in page
    assert "/webapp/client-cabinet/student/birthday" in page
