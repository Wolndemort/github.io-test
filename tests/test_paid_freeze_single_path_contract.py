from pathlib import Path


def test_bot_freeze_does_not_depend_on_a_sport_direction():
    source = Path("handlers/payments.py").read_text(encoding="utf-8")
    ui = Path("handlers/user_option.py").read_text(encoding="utf-8")
    assert 'freeze_price_per_day' in ui
    assert 'Цена: <b>{price:g} ₽ за 1 день</b>' in ui
    assert 'payment_kind="FREEZE"' in source
    assert 'sport_type="freeze"' in source
    assert 'target_discipline = "freeze" if is_paid_freeze' in source
    assert '"freeze", student_id' in source
    assert 'type="FREEZE_CASH" if is_paid_freeze else "CASH"' in source
    assert "F.data.startswith('buy_') & (F.data != 'buy_freeze')" in source
    assert 'total_kopecks = int(round(price * days * 100))' in source
    assert 'notify_payment_staff(callback.bot, club, session, alert_text)' in source


def test_web_and_bot_online_orders_share_the_freeze_webhook_path():
    cabinet = Path("admin_module/webapp_client_cabinet.py").read_text(encoding="utf-8")
    bot = Path("handlers/payments.py").read_text(encoding="utf-8")
    webhook = Path("admin_module/payments_webhook.py").read_text(encoding="utf-8")
    assert 'type=f"FREEZE_{days}"' in cabinet
    assert 'order_type = "FREEZE_SBP" if payment_kind == "FREEZE"' in bot
    assert 'type="FREEZE_FIRST" if payment_kind == "FREEZE"' in bot
    assert 'order.type.startswith("FREEZE")' in webhook
    assert "purchase_student_freeze" in webhook
    assert "paid_freeze_result = await purchase_student_freeze" in cabinet
    assert "new_expire = paid_freeze_result[0] if paid_freeze_result else None" in cabinet
