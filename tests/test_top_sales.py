from datetime import datetime, timedelta
from types import SimpleNamespace
from pathlib import Path

from services.analytics import build_sales_breakdown, calculate_admin_dashboard


def test_sales_are_split_into_products_and_subscriptions_and_ignore_stock():
    now = datetime(2026, 7, 24, 12, 0)
    payments = [SimpleNamespace(status="CONFIRMED", type="FIRST", discipline="boxing", lesson_count=8, days_to_add=30, amount_kopecks=50000, created_at=now)]
    orders = [SimpleNamespace(id="cart-1", status="CONFIRMED", amount_kopecks=30000, created_at=now)]
    items = [SimpleNamespace(cart_order_id="cart-1", item_type="product", title="Перчатки", quantity=2, unit_price_kopecks=15000)]

    result = build_sales_breakdown(payments, orders, items, now=now)

    assert result["subscriptions"][0]["quantity"] == 1
    assert result["subscriptions"][0]["amount"] == 500
    assert result["products"][0]["name"] == "Перчатки"
    assert result["products"][0]["quantity"] == 2
    assert result["products"][0]["amount"] == 300


def test_sales_window_excludes_orders_older_than_30_days():
    now = datetime(2026, 7, 24, 12, 0)
    old = SimpleNamespace(status="CONFIRMED", type="FIRST", discipline="old", lesson_count=8, days_to_add=30, amount_kopecks=99999, created_at=now - timedelta(days=31))
    assert build_sales_breakdown([old], [], [], now=now) == {"products": [], "subscriptions": []}


def test_frozen_dashboard_row_exposes_freeze_end_date():
    now = datetime(2026, 7, 24, 12, 0)
    student = SimpleNamespace(id=1, name="Тест", parent_id=10, balance_lessons=5, expire_date=now + timedelta(days=30), is_frozen=1, frozen_at=now, frozen_days=7, last_visit=None, discipline="boxing", parent_phone=None)
    row = calculate_admin_dashboard([student])["frozen_students"][0]
    assert row["frozen_until"] == now + timedelta(days=7)


def test_stats_and_dashboard_templates_expose_the_two_sales_groups_and_freezes():
    stats = Path("templates/stats.html").read_text(encoding="utf-8")
    admin = Path("templates/admin.html").read_text(encoding="utf-8")
    pages = Path("admin_module/admin_pages.py").read_text(encoding="utf-8")
    assert "top_subscriptions" in stats
    assert "top_products" in stats
    assert "top_sales_period" in stats
    assert "sales_breakdown" in pages
    assert "student.frozen_until" in admin
