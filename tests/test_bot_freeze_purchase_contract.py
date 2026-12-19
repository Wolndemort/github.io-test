from pathlib import Path


SOURCE = Path("handlers/payments.py").read_text(encoding="utf-8")


def test_bot_paid_freeze_keeps_a_freeze_payment_kind_and_does_not_require_direction():
    receive = SOURCE[SOURCE.index("async def receive_paid_freeze_days"):SOURCE.index("@router.callback_query(F.data == 'choose_section')")]
    assert "F.data.startswith('buy_') & (F.data != 'buy_freeze')" in SOURCE
    assert 'payment_kind="FREEZE"' in receive
    assert 'sport_type="freeze"' in receive

    manual = SOURCE[SOURCE.index("async def handle_receipt_submission"):]
    assert 'target_discipline = "freeze" if is_paid_freeze' in manual
    assert 'type="FREEZE_CASH" if is_paid_freeze else "CASH"' in manual
    assert '"freeze" if is_paid_freeze else "subscriptions"' in manual


def test_freeze_payment_orders_are_applied_by_the_freeze_webhook_path():
    webhook = Path("admin_module/payments_webhook.py").read_text(encoding="utf-8")
    block = webhook[webhook.index("order_result = await session.execute") :]
    assert 'order.type.startswith("FREEZE")' in block
    assert "purchase_student_freeze" in block
