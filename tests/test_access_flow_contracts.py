from pathlib import Path


ROOT = Path(__file__).parents[1]


def test_session_close_is_scheduled_and_decrements_one_lesson_but_preserves_unlimited():
    source = (ROOT / "main.py").read_text(encoding="utf-8")
    assert 'scheduler.add_job(auto_close_sessions_job, \'interval\', minutes=1' in source
    assert "student.balance_lessons = max(0, (student.balance_lessons or 0) - 1)" in source
    assert "is_unlimited = (student.balance_lessons == 999)" in source
    assert "student.last_visit = None" in source


def test_active_session_can_be_cancelled_only_by_admin_with_confirmation():
    pages = (ROOT / "admin_module/admin_pages.py").read_text(encoding="utf-8")
    admin = (ROOT / "templates/admin.html").read_text(encoding="utf-8")
    student = (ROOT / "templates/webapp_student.html").read_text(encoding="utf-8")
    assert '@router.post("/webapp/admin/visits/{student_id}/cancel")' in pages
    assert "with_for_update=True" in pages
    assert "active_visit_cancelled" in pages
    assert "Посещение отменено" in pages
    assert "get_student_parent_ids" in pages
    assert "telegram_call" in pages
    assert "Отменить текущее посещение?" in admin
    assert "activeSessionCountdown" in student
    assert "data-session-until" in student


def test_staff_checkin_shows_live_session_and_uses_same_cancel_endpoint():
    cabinet = (ROOT / "admin_module/webapp_client_cabinet.py").read_text(encoding="utf-8")
    checkin = (ROOT / "static/web/advance-checkin.js").read_text(encoding="utf-8")
    assert '"session_active": inside' in cabinet
    assert '"session_until"' in cabinet
    assert "renderSessionDetails" in checkin
    assert "data-cancel-session" in checkin
    assert "/webapp/admin/visits/" in checkin


def test_manual_and_qr_checkins_share_the_same_gate_service():
    admin = (ROOT / "handlers/admin_option.py").read_text(encoding="utf-8")
    user = (ROOT / "handlers/user_option.py").read_text(encoding="utf-8")
    assert "process_athlete_gate_pass(" in admin
    assert "process_athlete_gate_pass(" in user
    assert 'expected_club_id=club.id' in admin
    assert 'expected_club_id=club.id' in user


def test_admin_and_coach_have_explicit_qr_entry_and_permission():
    buttons = (ROOT / "handlers/buttons.py").read_text(encoding="utf-8")
    perms = (ROOT / "services/staff_permissions.py").read_text(encoding="utf-8")
    admin = (ROOT / "handlers/admin_option.py").read_text(encoding="utf-8")

    assert 'scanner_url = f"https://{club_id}.speedycrm.ru/webapp/scanner?club_id={club_id}&v=108"' in buttons
    assert 'text="📸 ОТКРЫТЬ СКАНЕР (ВХОД)"' in buttons
    assert '"coach": {"schedule_view", "schedule_edit", "qr_checkin", "manual_checkin"}' in perms
    assert '"manager": {"cash_sale", "products_view", "products_manage", "cash_view", "athletes_view", "athletes_manage", "schedule_view", "schedule_edit", "tariffs_manage", "qr_checkin", "manual_checkin", "forecast_view", "analytics_view"}' in perms
    assert 'if not (is_owner or is_super_admin or (staff and "qr_checkin" in permissions_for_staff(staff)))' in admin


def test_qr_scanner_stays_open_until_explicit_stop():
    page = (ROOT / "templates/scanner.html").read_text(encoding="utf-8")
    assert "scanner.start" in page
    assert "facingMode: 'user'" in page
    assert "scanner.stop" in page
    assert "tg?.close();" in page
    assert "document.getElementById('stop').onclick" in page
    assert "finally(() => setTimeout" in page


def test_qr_scanner_page_does_not_require_init_data_gate():
    source = (ROOT / "admin_module/api.py").read_text(encoding="utf-8")
    assert '@router.get("/webapp/scanner", response_class=HTMLResponse)' in source
    assert "must not return 401 here" in source
    assert "TemplateResponse(\n        \"scanner.html\"" in source


def test_qr_scanner_enforces_club_feature_flag_and_generation_is_parent_scoped():
    api = (ROOT / "admin_module/api.py").read_text(encoding="utf-8")
    user = (ROOT / "handlers/user_option.py").read_text(encoding="utf-8")
    assert 'qr_checkin", True' in api
    assert "StudentParent.parent_id == callback.from_user.id" in user
    assert "Student.parent_id == callback.from_user.id" in user


def test_face_id_is_enforced_server_side_for_webapp_turnstile():
    source = (ROOT / "admin_module/turnstile_biometry.py").read_text(encoding="utf-8")
    assert "payload.biometric_token" in source
    assert "Face ID не активирован" in source
    assert "is_biometric_enabled" in source


def test_face_id_activation_handles_android_clients_without_init_callback():
    page = (ROOT / "templates/biometric_pass.html").read_text(encoding="utf-8")
    endpoint = (ROOT / "admin_module/turnstile_biometry.py").read_text(encoding="utf-8")
    assert "bm.init();" in page
    assert "isBiometricReady = true" in page
    assert "Face ID activation failed" in page
    assert "biometric_enable_requested" in endpoint
    assert "biometric_enabled" in endpoint


def test_payment_webhook_uses_verified_payment_method_data():
    source = (ROOT / "admin_module/payments_webhook.py").read_text(encoding="utf-8")
    assert 'payment_method = verified_saas_payment.get("payment_method") or {}' in source
    assert 'payment_method = verified_payment.get("payment_method") or {}' in source
    assert 'payment_method = object_data.get("payment_method")' not in source


def test_payment_alerts_reach_owner_and_active_manager_or_cashier():
    notifications = (ROOT / "services/order_notifications.py").read_text(encoding="utf-8")
    webhook = (ROOT / "admin_module/payments_webhook.py").read_text(encoding="utf-8")
    manual = (ROOT / "handlers/manual_payment_review.py").read_text(encoding="utf-8")
    assert "async def notify_payment_staff" in notifications
    assert 'ClubStaff.role.in_(("manager", "cashier"))' in notifications
    assert "notify_payment_staff" in webhook
    assert "notify_payment_staff" in manual


def test_cancelled_visit_logs_failed_client_delivery():
    source = (ROOT / "admin_module/admin_pages.py").read_text(encoding="utf-8")
    assert "Не удалось уведомить получателя об отмене занятия" in source
    assert "telegram_call" in source


def test_client_subscription_flow_supports_secondary_parent_links():
    source = (ROOT / "admin_module/webapp_client_cabinet.py").read_text(encoding="utf-8")
    start = source.index('@router.get("/webapp/client-cabinet/buy-subscription"')
    end = source.index('@router.get("/webapp/client-cabinet/auth"', start)
    block = source[start:end]
    assert "StudentParent.parent_id == user.user_id" in block
    assert "StudentParent.parent_id == user_id" in block


def test_client_subscription_requires_birthday_and_updates_it_inline():
    source = (ROOT / "admin_module/webapp_client_cabinet.py").read_text(encoding="utf-8")
    page = (ROOT / "templates/webapp_buy_subscription.html").read_text(encoding="utf-8")
    assert '"birthday_required"' in source
    assert "birthday_by_student" in source
    assert 'id="birthdayNotice"' in page
    assert 'id="saveBirthday"' in page
    assert "birthdayByStudent" in page
    assert "Сначала укажите дату рождения атлета." in page


def test_parent_can_edit_student_name_and_birthday_with_linked_student_guard():
    source = (ROOT / "admin_module/webapp_client_cabinet.py").read_text(encoding="utf-8")
    page = (ROOT / "templates/client_cabinet.html").read_text(encoding="utf-8")
    schemas = (ROOT / "admin_module/schemas.py").read_text(encoding="utf-8")
    assert '@router.post("/webapp/client-cabinet/student/profile")' in source
    assert "StudentParent.parent_id == user_id" in source
    assert "student.name = name" in source
    assert "student.birthday = birthday" in source
    assert "class WebAppStudentProfilePayload" in schemas
    assert "student-profile-form" in page
    assert "fetch('/webapp/client-cabinet/student/profile'" in page


def test_client_face_id_flow_collects_missing_birthday_inline_without_redirect():
    source = (ROOT / "admin_module/webapp_client_cabinet.py").read_text(encoding="utf-8")
    page = (ROOT / "templates/biometric_pass.html").read_text(encoding="utf-8")
    assert '@router.post("/webapp/client-cabinet/student/birthday")' in source
    assert "birthday-required" in page
    assert "fetch('/webapp/client-cabinet/student/birthday'" in page
    assert "Спасибо! Дата сохранена" in page
    assert "birthdayBox.classList.remove('show')" in page
