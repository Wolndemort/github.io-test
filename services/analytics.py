import io
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List
from zoneinfo import ZoneInfo

import pandas as pd


MOSCOW_TZ = ZoneInfo("Europe/Moscow")


def _utc_naive(value: datetime | None) -> datetime | None:
    """Normalize a DB timestamp to the project's naive-UTC convention."""
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def reporting_periods(now: datetime | None = None) -> dict[str, datetime]:
    """Return UTC-naive boundaries for Moscow calendar periods."""
    now_utc = now or datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    local_now = now_utc.astimezone(MOSCOW_TZ)
    local_today = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    local_yesterday = local_today - timedelta(days=1)
    local_week = local_today - timedelta(days=local_today.weekday())
    local_month = local_today.replace(day=1)

    def to_db(value: datetime) -> datetime:
        return value.astimezone(timezone.utc).replace(tzinfo=None)

    return {
        "now": now_utc.astimezone(timezone.utc).replace(tzinfo=None),
        "today": to_db(local_today),
        "yesterday": to_db(local_yesterday),
        "week": to_db(local_week),
        "month": to_db(local_month),
        "local_now": local_now.replace(tzinfo=None),
    }


def moscow_date_boundary(value: date | str) -> datetime:
    """Convert a Moscow calendar date to the naive-UTC DB boundary."""
    if isinstance(value, str):
        value = date.fromisoformat(value)
    local_midnight = datetime.combine(value, datetime.min.time(), tzinfo=MOSCOW_TZ)
    return local_midnight.astimezone(timezone.utc).replace(tzinfo=None)


def moscow_weekday(value: datetime | None) -> int | None:
    value = _utc_naive(value)
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc).astimezone(MOSCOW_TZ).weekday()


def moscow_calendar_date(value: datetime | None) -> date | None:
    """Return the Moscow calendar date for a DB timestamp stored as UTC-naive."""
    value = _utc_naive(value)
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc).astimezone(MOSCOW_TZ).date()


def _balance(student: Any) -> int:
    return int(getattr(student, "balance_lessons", 0) or 0)


def subscription_expire_at_end_of_day(value: datetime | None) -> datetime | None:
    """Treat the stored subscription date as inclusive through 23:59:59."""
    value = _utc_naive(value)
    return value.replace(hour=23, minute=59, second=59, microsecond=0) if value else None


def is_subscription_active(student: Any, now: datetime | None = None) -> bool:
    """One status rule for admin UI, check-in search and reports."""
    now = _utc_naive(now) or datetime.now(timezone.utc).replace(tzinfo=None)
    expire_at = subscription_expire_at_end_of_day(getattr(student, "expire_date", None))
    return bool(not getattr(student, "is_frozen", 0) and expire_at and expire_at > now and _balance(student) > 0)


def _has_active_pass(student: Any, now: datetime) -> bool:
    return is_subscription_active(student, now)


def calculate_student_metrics(students_models: Iterable[Any], now: datetime | None = None, visit_logs: Iterable[Any] | None = None) -> Dict[str, Any]:
    """Single source of truth for athlete/status counters across all reports."""
    students = list(students_models)
    now = _utc_naive(now) or datetime.now(timezone.utc).replace(tzinfo=None)
    active_students = [s for s in students if _has_active_pass(s, now)]
    frozen_students = [s for s in students if bool(getattr(s, "is_frozen", 0))]
    inactive_students = [s for s in students if s not in active_students and s not in frozen_students]
    burning_students = [s for s in active_students if 0 < _balance(s) <= 3]
    # last_visit is a cache used for the active session.  The visit log is the
    # source of truth for historical reports (old data may have a stale/empty
    # cache after imports or migrations).
    latest_visits = {}
    if visit_logs is not None:
        for log in visit_logs:
            at = _utc_naive(getattr(log, "visited_at", None))
            student_id = getattr(log, "student_id", None)
            if at is not None and student_id is not None and (student_id not in latest_visits or at > latest_visits[student_id]):
                latest_visits[student_id] = at
    sleeping_students = [
        s for s in students
        # "Потеряшки" — это только клиенты с действующим абонементом,
        # которые давно не приходили. Новые/неактивные клиенты без визитов
        # не должны автоматически попадать в этот показатель.
        if not ((_utc_naive(getattr(s, "last_visit", None)) is not None)
                and _utc_naive(getattr(s, "last_visit", None)) > now - timedelta(minutes=150)) \
        and latest_visits.get(getattr(s, "id", None), _utc_naive(getattr(s, "last_visit", None))) is not None \
        and latest_visits.get(getattr(s, "id", None), _utc_naive(getattr(s, "last_visit", None))) <= now - timedelta(days=14)
    ]
    parent_ids = {int(s.parent_id) for s in students if getattr(s, "parent_id", None)}
    discipline_counts: dict[str, int] = {}
    for student in students:
        key = getattr(student, "discipline", None) or "boxing"
        discipline_counts[key] = discipline_counts.get(key, 0) + 1

    # 999 is a marker for unlimited, not 999 real lessons.
    finite_lessons = sum(_balance(s) for s in students if _balance(s) < 999)
    return {
        "total_athletes": len(students),
        "total_parents": len(parent_ids),
        "active_passes": len(active_students),
        "active_now_count": len(active_students),
        "frozen_passes": len(frozen_students),
        "inactive_passes": len(inactive_students),
        "burning_passes": len(burning_students),
        "total_lessons_left": finite_lessons,
        "retention_rate": round(((len(active_students) + len(frozen_students)) / len(students)) * 100, 1) if students else 0,
        "active_students": active_students,
        "inactive_students": inactive_students,
        "frozen_students": frozen_students,
        "burning_students": burning_students,
        "sleeping_students": sleeping_students,
        "discipline_counts": discipline_counts,
    }


def _payment_kopecks(payment: Any) -> int:
    return int(getattr(payment, "amount_kopecks", 0) or 0)


def _forecast_cart_unit_price(item: Any) -> int:
    """Use the net allocated cart price when the order had a discount."""
    realized = getattr(item, "forecast_unit_price_kopecks", None)
    if realized is not None:
        return int(round(float(realized)))
    return int(getattr(item, "unit_price_kopecks", 0) or 0)


def calculate_revenue_periods(payments: Iterable[Any], now: datetime | None = None) -> dict[str, float]:
    """Calculate revenue from confirmed PaymentOrder and CartOrder objects."""
    periods = reporting_periods(now)
    totals = {"today": 0, "week": 0, "month": 0, "all": 0}
    for payment in payments:
        amount = _payment_kopecks(payment)
        created_at = _utc_naive(getattr(payment, "created_at", None))
        totals["all"] += amount
        if created_at is None:
            continue
        if created_at >= periods["month"]:
            totals["month"] += amount
        if created_at >= periods["week"]:
            totals["week"] += amount
        if created_at >= periods["today"]:
            totals["today"] += amount
    return {key: round(value / 100, 2) for key, value in totals.items()}


def build_top_sales(
    payment_orders: Iterable[Any],
    cart_orders: Iterable[Any],
    cart_items: Iterable[Any],
    now: datetime | None = None,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Rank actually sold positions by quantity and realized revenue.

    This intentionally uses confirmed orders, never catalogue stock. The
    window is a rolling 30 days and cart discounts are allocated proportionally
    to line items so the displayed revenue matches the paid order total.
    """
    current = _utc_naive(now) or datetime.now(timezone.utc).replace(tzinfo=None)
    cutoff = current - timedelta(days=30)
    totals: dict[tuple[str, str], dict[str, Any]] = {}

    def add(category: str, name: str, quantity: int, amount: int) -> None:
        key = name.strip() or "Без названия"
        row = totals.setdefault((category, key), {"category": category, "name": key, "quantity": 0, "amount_kopecks": 0})
        row["quantity"] += max(1, int(quantity or 1))
        row["amount_kopecks"] += max(0, int(amount or 0))

    for order in payment_orders:
        created_at = _utc_naive(getattr(order, "created_at", None))
        if str(getattr(order, "status", "")) != "CONFIRMED" or not created_at or created_at < cutoff:
            continue
        if str(getattr(order, "type", "")).upper().startswith("FREEZE"):
            name = f"Заморозка · {int(getattr(order, 'days_to_add', 0) or 0)} дн."
        else:
            discipline = str(getattr(order, "discipline", None) or "Абонемент")
            lessons = int(getattr(order, "lesson_count", 0) or 0)
            days = int(getattr(order, "days_to_add", 0) or 0)
            name = f"Абонемент · {discipline} · {lessons} занятий / {days} дн."
        add("subscriptions", name, 1, getattr(order, "amount_kopecks", 0))

    orders_by_id = {
        getattr(order, "id", None): order
        for order in cart_orders
        if str(getattr(order, "status", "")) == "CONFIRMED"
        and (created_at := _utc_naive(getattr(order, "created_at", None)))
        and created_at >= cutoff
    }
    items_by_order: dict[str, list[Any]] = {}
    for item in cart_items:
        if getattr(item, "cart_order_id", None) in orders_by_id:
            items_by_order.setdefault(item.cart_order_id, []).append(item)
    for order_id, items in items_by_order.items():
        order = orders_by_id[order_id]
        raw_total = sum(int(getattr(item, "unit_price_kopecks", 0) or 0) * max(1, int(getattr(item, "quantity", 1) or 1)) for item in items)
        allocated = 0
        for index, item in enumerate(items):
            quantity = max(1, int(getattr(item, "quantity", 1) or 1))
            raw_line = int(getattr(item, "unit_price_kopecks", 0) or 0) * quantity
            if index == len(items) - 1:
                line_amount = int(getattr(order, "amount_kopecks", 0) or 0) - allocated
            elif raw_total > 0:
                line_amount = int(int(getattr(order, "amount_kopecks", 0) or 0) * raw_line / raw_total)
            else:
                line_amount = 0
            allocated += line_amount
            category = "products" if str(getattr(item, "item_type", "")).lower() == "product" else "subscriptions"
            add(category, str(getattr(item, "title", None) or "Продажа"), quantity, line_amount)

    result = []
    for row in sorted(totals.values(), key=lambda item: (-item["quantity"], -item["amount_kopecks"], item["name"]))[:max(1, limit)]:
        result.append({**row, "amount": round(row["amount_kopecks"] / 100, 2)})
    return result


def build_sales_breakdown(payment_orders, cart_orders, cart_items, now=None, limit: int = 5):
    """Return separate top lists for sold products and subscriptions."""
    rows = build_top_sales(payment_orders, cart_orders, cart_items, now=now, limit=10_000)
    return {
        "products": [row for row in rows if row["category"] == "products"][:max(1, limit)],
        "subscriptions": [row for row in rows if row["category"] == "subscriptions"][:max(1, limit)],
    }


def _legacy_calculate_projected_renewal_revenue(
    students_models: Iterable[Any],
    visit_logs: Iterable[Any] | None = None,
    payments: Iterable[Any] | None = None,
    club_settings: dict | None = None,
    date_from: date | str | None = None,
    date_to: date | str | None = None,
    now: datetime | None = None,
    visit_window_days: int = 30,
    cart_items: Iterable[Any] | None = None,
) -> dict[str, Any]:
    """Estimate renewals for recently visiting athletes.

    The reporting window is [date_from, date_to]; expired passes are included
    as well as passes expiring by date_to. Price is the most frequently sold
    configured tariff, with a transparent fallback to the most popular
    configured tariff when sales do not contain tariff metadata.
    """
    current = _utc_naive(now) or datetime.now(timezone.utc).replace(tzinfo=None)
    start = date.fromisoformat(date_from) if isinstance(date_from, str) else date_from
    finish = date.fromisoformat(date_to) if isinstance(date_to, str) else date_to
    start = start or current.date()
    finish = finish or start
    if finish < start:
        raise ValueError("date_to must not be earlier than date_from")
    latest = {}
    for log in visit_logs or []:
        if str(getattr(log, "source", "") or "").strip().lower() == "repeat":
            continue
        at = _utc_naive(getattr(log, "visited_at", None)); sid = getattr(log, "student_id", None)
        if sid is not None and at and (sid not in latest or at > latest[sid]): latest[sid] = at
    candidates = []
    for student in students_models:
        expiry = _utc_naive(getattr(student, "expire_date", None))
        last = latest.get(getattr(student, "id", None), _utc_naive(getattr(student, "last_visit", None)))
        expiry_day = moscow_calendar_date(expiry)
        if (
            expiry_day
            and start <= expiry_day <= finish
            and last
            and current - timedelta(days=visit_window_days) <= last <= current
        ):
            candidates.append(student)

    settings = club_settings or {}
    configured = []
    for discipline, block in (settings.get("disciplines", {}) or {}).items():
        for idx, tariff in enumerate((block or {}).get("tariffs", []) or []):
            price = int(float(tariff.get("price", 0) or 0) * 100)
            if price > 0: configured.append((discipline, idx, tariff, price))
    sales = {}
    sales_amounts = {}
    student_purchase_counts = Counter()
    for payment in payments or []:
        if str(getattr(payment, "status", "CONFIRMED")) != "CONFIRMED": continue
        lesson_count = int(getattr(payment, "lesson_count", 0) or 0)
        days_to_add = int(getattr(payment, "days_to_add", 0) or 0)
        if lesson_count <= 0 or days_to_add <= 0: continue
        amount = int(getattr(payment, "amount_kopecks", 0) or 0)
        key = (getattr(payment, "discipline", None), lesson_count, days_to_add)
        sales[key] = sales.get(key, 0) + 1
        sales_amounts[key] = sales_amounts.get(key, 0) + amount
        if getattr(payment, "student_id", None) is not None:
            student_purchase_counts[int(payment.student_id)] += 1
    for item in cart_items or []:
        if str(getattr(item, "item_type", "")) != "subscription": continue
        payload = getattr(item, "payload", None) or {}
        lesson_count = int(payload.get("count", 0) or 0)
        days_to_add = int(payload.get("days", 0) or 0)
        discipline = payload.get("discipline")
        if lesson_count <= 0 or days_to_add <= 0: continue
        key = (discipline, lesson_count, days_to_add)
        quantity = max(1, int(getattr(item, "quantity", 1) or 1))
        sales[key] = sales.get(key, 0) + quantity
        sales_amounts[key] = sales_amounts.get(key, 0) + _forecast_cart_unit_price(item) * quantity
        if payload.get("student_id") is not None:
            student_purchase_counts[int(payload["student_id"])] += quantity
    selected_by_discipline = {}
    selected_sales_count = {}
    for discipline in {getattr(student, "discipline", None) or "boxing" for student in candidates}:
        options = [item for item in configured if item[0] == discipline]
        if not options: continue
        matching = []
        for key, count in sales.items():
            if key[0] == discipline:
                matching.extend([item for item in options if int(item[2].get("count", 0) or 0) == key[1] and int(item[2].get("days", 0) or 0) == key[2]] * count)
        selected = max(matching, key=lambda item: matching.count(item)) if matching else options[0]
        selected_by_discipline[discipline] = selected
        # Discounted sales still belong to the same tariff popularity bucket.
        selected_sales_count[discipline] = sum(count for key, count in sales.items() if key[0] == discipline and key[1] == int(selected[2].get("count", 0) or 0) and key[2] == int(selected[2].get("days", 0) or 0))
    projected_kopecks = sum(selected_by_discipline.get(getattr(student, "discipline", None) or "boxing", (None, 0, {}, 0))[3] for student in candidates)
    source = "самый продаваемый подтверждённый тариф по каждому направлению" if sales and selected_by_discipline else "нет настроенного тарифа для направления"
    tariffs_by_discipline = {discipline: {"name": item[2].get("name") or (f"{int(item[2].get('count', 0))} посещений" if int(item[2].get("count", 0) or 0) != 999 else "Безлимит"), "price": round(item[3] / 100, 2), "count": int(item[2].get("count", 0) or 0), "days": int(item[2].get("days", 0) or 0), "sales_count": selected_sales_count.get(discipline, 0)} for discipline, item in selected_by_discipline.items()}
    tariff_label = ", ".join(f"{discipline}: {data['name']} ({data['price']:.2f} ₽)" for discipline, data in tariffs_by_discipline.items()) or "Нет настроенного тарифа"
    average_price = projected_kopecks / len(candidates) if candidates else 0
    return {"count": len(candidates), "projected_revenue": round(projected_kopecks / 100, 2), "students": candidates, "tariff_name": tariff_label, "tariff_discipline": next(iter(selected_by_discipline.values()), (None,))[0] if selected_by_discipline else None, "price": round(average_price / 100, 2), "price_source": source, "tariffs_by_discipline": tariffs_by_discipline}


def calculate_projected_renewal_revenue(
    students_models: Iterable[Any],
    visit_logs: Iterable[Any] | None = None,
    payments: Iterable[Any] | None = None,
    club_settings: dict | None = None,
    date_from: date | str | None = None,
    date_to: date | str | None = None,
    now: datetime | None = None,
    visit_window_days: int = 30,
    cart_items: Iterable[Any] | None = None,
) -> dict[str, Any]:
    """Return potential and historically weighted renewal revenue.

    The legacy candidate/tariff selection remains the source of the potential
    cohort. This wrapper corrects the money side with net paid prices from
    both direct payments and subscription cart items, then adds a smoothed
    repeat-purchase probability for the expected figure.
    """
    students = list(students_models)
    payment_rows = list(payments or [])
    cart_rows = list(cart_items or [])
    result = _legacy_calculate_projected_renewal_revenue(
        students, visit_logs, payment_rows, club_settings, date_from, date_to, now, visit_window_days
    )
    selected = result.get("tariffs_by_discipline", {})
    sales = {}
    purchase_counts = Counter()
    subscription_revenue = 0
    paying_client_ids = set()
    for payment in payment_rows:
        if str(getattr(payment, "status", "CONFIRMED")) != "CONFIRMED":
            continue
        count = int(getattr(payment, "lesson_count", 0) or 0)
        days = int(getattr(payment, "days_to_add", 0) or 0)
        if count <= 0 or days <= 0:
            continue
        key = (getattr(payment, "discipline", None), count, days)
        amount = int(getattr(payment, "amount_kopecks", 0) or 0)
        sales.setdefault(key, []).append(amount)
        if amount > 0:
            subscription_revenue += amount
            client_id = getattr(payment, "student_id", None) or getattr(payment, "user_id", None)
            if client_id is not None:
                paying_client_ids.add(("client", int(client_id)))
        if getattr(payment, "student_id", None) is not None:
            purchase_counts[int(payment.student_id)] += 1
    for item in cart_rows:
        if str(getattr(item, "item_type", "")) != "subscription":
            continue
        payload = getattr(item, "payload", None) or {}
        count = int(payload.get("count", 0) or 0)
        days = int(payload.get("days", 0) or 0)
        if count <= 0 or days <= 0:
            continue
        quantity = max(1, int(getattr(item, "quantity", 1) or 1))
        key = (payload.get("discipline"), count, days)
        amount = _forecast_cart_unit_price(item)
        sales.setdefault(key, []).extend([amount] * quantity)
        if amount > 0:
            subscription_revenue += amount * quantity
            client_id = payload.get("student_id")
            if client_id is not None:
                paying_client_ids.add(("client", int(client_id)))
        if payload.get("student_id") is not None:
            purchase_counts[int(payload["student_id"])] += quantity

    price_by_discipline = {}
    for discipline, tariff in selected.items():
        key = (discipline, int(tariff.get("count", 0) or 0), int(tariff.get("days", 0) or 0))
        observed = sales.get(key, [])
        if observed:
            tariff["price"] = round(sum(observed) / len(observed) / 100, 2)
            tariff["price_source"] = "фактическая средняя цена"
        price_by_discipline[discipline] = float(tariff.get("price", 0) or 0) * 100
    candidates = result.get("students", [])
    potential = sum(price_by_discipline.get(getattr(student, "discipline", None) or "boxing", 0) for student in candidates)
    paying = len(purchase_counts)
    repeat = sum(1 for count in purchase_counts.values() if count >= 2)
    renewal_rate = ((repeat + 1) / (paying + 2)) if paying else None
    expected = potential * renewal_rate if renewal_rate is not None else potential
    result.update({
        "projected_revenue": round(potential / 100, 2),
        "expected_revenue": round(expected / 100, 2),
        "renewal_rate": round(renewal_rate * 100, 1) if renewal_rate is not None else None,
        "historical_purchase_count": paying,
        "historical_repeat_count": repeat,
        "confidence": "высокая" if paying >= 30 else ("средняя" if paying >= 10 else "низкая"),
        "price": round(subscription_revenue / len(paying_client_ids) / 100, 2) if paying_client_ids else (round(potential / len(candidates) / 100, 2) if candidates else 0),
        "price_source": "средняя выручка на уникального клиента" if paying_client_ids else result.get("price_source"),
    })
    return result


def build_registration_series(students: Iterable[Any], start: date | str, finish: date | str, today: date | None = None) -> dict[str, Any]:
    """Return actual registrations and weekday-based new-client estimates."""
    start = date.fromisoformat(start) if isinstance(start, str) else start
    finish = date.fromisoformat(finish) if isinstance(finish, str) else finish
    today = today or datetime.now(MOSCOW_TZ).date()
    history = Counter()
    for student in students:
        created = moscow_calendar_date(getattr(student, "created_at", None))
        if created and created <= today:
            history[created] += 1
    weekday_totals = Counter()
    weekday_counts = Counter()
    for day, count in history.items():
        weekday_totals[day.weekday()] += count
        weekday_counts[day.weekday()] += 1
    series = []
    for offset in range((finish - start).days + 1):
        day = start + timedelta(days=offset)
        actual = history.get(day, 0)
        future = day > today
        estimate = actual if not future else (weekday_totals[day.weekday()] / weekday_counts[day.weekday()] if weekday_counts[day.weekday()] else 0)
        series.append({"date": day.isoformat(), "count": round(estimate, 2), "kind": "Прогноз" if future else "Факт"})
    return {"series": series, "actual_count": sum(point["count"] for point in series if point["kind"] == "Факт"), "forecast_count": round(sum(point["count"] for point in series if point["kind"] == "Прогноз"), 2)}


def build_expiry_series(rows: Iterable[dict[str, Any]], start: date | str, finish: date | str) -> dict[str, Any]:
    """Build a daily expiry series and peak days for the selected window."""
    start = date.fromisoformat(start) if isinstance(start, str) else start
    finish = date.fromisoformat(finish) if isinstance(finish, str) else finish
    if finish < start:
        raise ValueError("finish must not be earlier than start")
    counts = {}
    for row in rows:
        value = getattr(row.get("expire_date"), "date", lambda: row.get("expire_date"))()
        if value and start <= value <= finish:
            counts[value.isoformat()] = counts.get(value.isoformat(), 0) + 1
    series = [{"date": (start + timedelta(days=offset)).isoformat(), "count": counts.get((start + timedelta(days=offset)).isoformat(), 0)} for offset in range((finish - start).days + 1)]
    peak = max((point["count"] for point in series), default=0)
    return {"series": series, "peak_count": peak, "peak_days": [point["date"] for point in series if peak and point["count"] == peak]}


def build_visit_series(visits: Iterable[Any], start: date | str, finish: date | str) -> dict[str, Any]:
    """Build a daily visit series and peak days for the selected window."""
    start = date.fromisoformat(start) if isinstance(start, str) else start
    finish = date.fromisoformat(finish) if isinstance(finish, str) else finish
    if finish < start:
        raise ValueError("finish must not be earlier than start")
    counts = {}
    for visit in visits:
        # Повторный проход внутри активной сессии не является новым
        # посещением: он лишь фиксирует факт повторного открытия прохода.
        if str(getattr(visit, "source", "") or "").strip().lower() == "repeat":
            continue
        value = moscow_calendar_date(getattr(visit, "visited_at", None))
        if value:
            if start <= value <= finish:
                counts[value.isoformat()] = counts.get(value.isoformat(), 0) + 1
    series = [{"date": (start + timedelta(days=offset)).isoformat(), "count": counts.get((start + timedelta(days=offset)).isoformat(), 0)} for offset in range((finish - start).days + 1)]
    peak = max((point["count"] for point in series), default=0)
    return {"series": series, "peak_count": peak, "peak_days": [point["date"] for point in series if peak and point["count"] == peak]}


def build_revenue_series(payments: Iterable[Any], cart_orders: Iterable[Any], cash_entries: Iterable[Any], start: date | str, finish: date | str, today: date | None = None) -> dict[str, Any]:
    """Daily actual revenue plus weekday-based estimates for future dates."""
    start = date.fromisoformat(start) if isinstance(start, str) else start
    finish = date.fromisoformat(finish) if isinstance(finish, str) else finish
    today = today or datetime.now(MOSCOW_TZ).date()
    reversed_cash_ids = {getattr(row, "reversed_entry_id", None) for row in cash_entries if getattr(row, "reversed_entry_id", None) is not None}
    actual = {}
    def add(value, at):
        day = moscow_calendar_date(at)
        if day and start <= day <= finish: actual[day] = actual.get(day, 0) + int(value or 0)
    for row in payments:
        if str(getattr(row, "status", "CONFIRMED")) == "CONFIRMED": add(getattr(row, "amount_kopecks", 0), getattr(row, "created_at", None))
    for row in cart_orders:
        if str(getattr(row, "status", "CONFIRMED")) == "CONFIRMED": add(getattr(row, "amount_kopecks", 0), getattr(row, "created_at", None))
    for row in cash_entries:
        if str(getattr(row, "entry_type", "")).lower() == "income" and getattr(row, "id", None) not in reversed_cash_ids: add(getattr(row, "amount_kopecks", 0), getattr(row, "created_at", None))
    weekday_totals = {}; weekday_counts = {}
    # Forecast baselines must use all available historical actuals, including
    # rows outside the selected future-only chart window.
    historical_actual = {}
    for row in payments:
        if str(getattr(row, "status", "CONFIRMED")) == "CONFIRMED":
            day = moscow_calendar_date(getattr(row, "created_at", None))
            if day and day <= today: historical_actual[day] = historical_actual.get(day, 0) + int(getattr(row, "amount_kopecks", 0) or 0)
    for row in cart_orders:
        if str(getattr(row, "status", "CONFIRMED")) == "CONFIRMED":
            day = moscow_calendar_date(getattr(row, "created_at", None))
            if day and day <= today: historical_actual[day] = historical_actual.get(day, 0) + int(getattr(row, "amount_kopecks", 0) or 0)
    for row in cash_entries:
        if str(getattr(row, "entry_type", "")).lower() == "income" and getattr(row, "id", None) not in reversed_cash_ids:
            day = moscow_calendar_date(getattr(row, "created_at", None))
            if day and day <= today: historical_actual[day] = historical_actual.get(day, 0) + int(getattr(row, "amount_kopecks", 0) or 0)
    for day, amount in historical_actual.items():
        weekday_totals[day.weekday()] = weekday_totals.get(day.weekday(), 0) + amount
        weekday_counts[day.weekday()] = weekday_counts.get(day.weekday(), 0) + 1
    series = []
    for offset in range((finish - start).days + 1):
        day = start + timedelta(days=offset); is_future = day > today
        amount = actual.get(day, 0) if not is_future else (weekday_totals.get(day.weekday(), 0) / weekday_counts[day.weekday()] if weekday_counts.get(day.weekday()) else 0)
        series.append({"date": day.isoformat(), "amount": round(amount / 100, 2), "kind": "Прогноз" if is_future else "Факт"})
    peak = max(series, key=lambda item: item["amount"], default={"amount": 0, "date": None})
    return {"series": series, "peak_amount": peak["amount"], "peak_day": peak["date"]}


def calculate_cash_flow_periods(
    entries: Iterable[Any],
    now: datetime | None = None,
    cash_sales: Iterable[Any] | None = None,
) -> dict[str, float]:
    """Calculate cash flow from cash entries only.

    Income is positive cash movement, expense is outgoing cash.
    """
    periods = reporting_periods(now)
    totals = {"today_income": 0, "today_expense": 0, "week_income": 0, "week_expense": 0, "month_income": 0, "month_expense": 0, "all_income": 0, "all_expense": 0, "today_deploy_expense": 0, "week_deploy_expense": 0, "month_deploy_expense": 0, "all_deploy_expense": 0}
    for entry in entries:
        amount = _payment_kopecks(entry)
        created_at = _utc_naive(getattr(entry, "created_at", None))
        kind = str(getattr(entry, "entry_type", "") or "").strip().lower()
        if kind not in {"income", "expense"}:
            continue
        if kind == "income":
            totals["all_income"] += amount
        else:
            totals["all_expense"] += amount
            if str(getattr(entry, "category", "") or "").strip().casefold() in {"deploy", "деплой"}:
                totals["all_deploy_expense"] += amount
        if created_at is None:
            continue
        if created_at >= periods["month"]:
            totals[f"month_{kind}"] += amount
            if kind == "expense" and str(getattr(entry, "category", "") or "").strip().casefold() in {"deploy", "деплой"}:
                totals["month_deploy_expense"] += amount
        if created_at >= periods["week"]:
            totals[f"week_{kind}"] += amount
            if kind == "expense" and str(getattr(entry, "category", "") or "").strip().casefold() in {"deploy", "деплой"}:
                totals["week_deploy_expense"] += amount
        if created_at >= periods["today"]:
            totals[f"today_{kind}"] += amount
            if kind == "expense" and str(getattr(entry, "category", "") or "").strip().casefold() in {"deploy", "деплой"}:
                totals["today_deploy_expense"] += amount
    # Confirmed cash sales live in PaymentOrder/CartOrder, not CashEntry.
    # Include them in cash flow without requiring a second manual cash entry.
    for sale in cash_sales or []:
        provider = str(getattr(sale, "provider_payment_id", "") or "").upper()
        order_type = str(getattr(sale, "type", "") or "").upper()
        if not (provider.startswith(("CASH", "OVERRIDE:CASH")) or order_type.startswith("CASH")):
            continue
        if str(getattr(sale, "status", "CONFIRMED") or "CONFIRMED").upper() != "CONFIRMED":
            continue
        amount = _payment_kopecks(sale)
        created_at = _utc_naive(getattr(sale, "created_at", None))
        totals["all_income"] += amount
        if created_at is None:
            continue
        for period, boundary in (("month", periods["month"]), ("week", periods["week"]), ("today", periods["today"])):
            if created_at >= boundary:
                totals[f"{period}_income"] += amount
    result = {key: round(value / 100, 2) for key, value in totals.items()}
    result["today_margin"] = round(result["today_income"] - result["today_expense"], 2)
    result["week_margin"] = round(result["week_income"] - result["week_expense"], 2)
    result["month_margin"] = round(result["month_income"] - result["month_expense"], 2)
    result["all_margin"] = round(result["all_income"] - result["all_expense"], 2)
    return result


def calculate_club_metrics(students_models: List[Any], confirmed_payments: List[Any]) -> Dict[str, Any]:
    metrics = calculate_student_metrics(students_models)
    revenue = int(calculate_revenue_periods(confirmed_payments)["all"])
    if not students_models:
        return {"empty": True, "revenue": revenue, **metrics}
    metrics.update({"empty": False, "revenue": revenue})
    return metrics


def _student_export_row(student: Any, now: datetime) -> dict[str, Any]:
    expire_date = _utc_naive(getattr(student, "expire_date", None))
    if getattr(student, "is_frozen", 0):
        status = "Заморожен"
    elif _has_active_pass(student, now):
        status = "Активен"
    else:
        status = "Истек/без абонемента"
    return {
        "ФИО Атлета": getattr(student, "name", None) or "Не указано",
        "Остаток занятий": _balance(student),
        "Статус": status,
        "Дата окончания": expire_date.strftime("%d.%m.%Y") if expire_date else "Не ограничено",
        "Телефон родителя": getattr(student, "parent_phone", None) or "Не указан",
        "Последний визит": _utc_naive(getattr(student, "last_visit", None)).strftime("%d.%m.%Y %H:%M") if getattr(student, "last_visit", None) else "Нет визитов",
    }


def generate_students_excel(students_models: List[Any]) -> io.BytesIO:
    """Export every athlete in the club, including unlimited athletes."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    df = pd.DataFrame([_student_export_row(s, now) for s in students_models])
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="Атлеты клуба")
    output.seek(0)
    return output


def _dashboard_student_row(student: Any) -> dict[str, Any]:
    expire_date = subscription_expire_at_end_of_day(getattr(student, "expire_date", None))
    frozen_at = _utc_naive(getattr(student, "frozen_at", None))
    frozen_days = int(getattr(student, "frozen_days", 0) or 0)
    frozen_until = frozen_at + timedelta(days=frozen_days) if frozen_at and frozen_days > 0 else None
    balance = _balance(student)
    if balance <= 0 and not expire_date:
        reason = "нет занятий и срока"
    elif balance <= 0:
        reason = "закончились занятия"
    elif not is_subscription_active(student):
        reason = "закончился срок"
    else:
        reason = "активен"
    return {
        "name": getattr(student, "name", None) or "Атлет",
        "balance": balance,
        "expire_date": expire_date,
        "status_reason": reason,
        "is_frozen": bool(getattr(student, "is_frozen", 0)),
        "frozen_until": frozen_until,
        "parent_id": getattr(student, "parent_id", None),
        "phone": getattr(student, "parent_phone", None),
    }


def calculate_admin_dashboard(students_models: List[Any], visit_logs: Iterable[Any] | None = None) -> Dict[str, Any]:
    """Data for the admin dashboard using the same counters as revenue reports."""
    students = list(students_models)
    if not students:
        return {"empty": True, "total_athletes": 0, "total_parents": 0, "active_now_count": 0}
    metrics = calculate_student_metrics(students, visit_logs=visit_logs)
    return {
        "empty": False,
        "total_athletes": metrics["total_athletes"],
        "total_parents": metrics["total_parents"],
        "active_now_count": metrics["active_now_count"],
        "active_passes": metrics["active_passes"],
        "frozen_passes": metrics["frozen_passes"],
        "inactive_passes": metrics["inactive_passes"],
        "burning_passes": metrics["burning_passes"],
        "retention_rate": metrics["retention_rate"],
        "total_lessons_left": metrics["total_lessons_left"],
        "expired_students": [_dashboard_student_row(s) for s in metrics["inactive_students"]],
        "inactive_students": [_dashboard_student_row(s) for s in metrics["inactive_students"]],
        "frozen_students": [_dashboard_student_row(s) for s in metrics["frozen_students"]],
        "burning_students": [{**_dashboard_student_row(s), "balance": _balance(s)} for s in metrics["burning_students"]],
        "sleeping_students": [_dashboard_student_row(s) for s in metrics["sleeping_students"]],
        "all_athletes": [_dashboard_student_row(s) for s in students],
    }


def calculate_daily_business_report(students_models: List[Any], today_payments: List[Any], yesterday_payments: List[Any], visit_logs: Iterable[Any] | None = None) -> dict:
    """Daily report metrics; caller supplies payments from both payment tables."""
    today_revenue = calculate_revenue_periods(today_payments)["all"]
    yesterday_revenue = calculate_revenue_periods(yesterday_payments)["all"]
    revenue_diff = today_revenue - yesterday_revenue
    revenue_percent = round((revenue_diff / yesterday_revenue) * 100, 1) if yesterday_revenue else (100.0 if today_revenue else 0.0)
    sign = "📈 +" if revenue_diff >= 0 else "📉 "
    metrics = calculate_student_metrics(students_models)
    if not students_models:
        return {"revenue_today": int(today_revenue), "revenue_diff_text": f"{sign}{int(revenue_diff)} ₽ ({revenue_percent}%)", "top_discipline": "Нет данных", "peak_hours": "Нет данных", "total_athletes": 0, "total_parents": 0}

    discipline = metrics["discipline_counts"]
    top_key = max(discipline, key=discipline.get) if discipline else None
    periods = reporting_periods()
    today_local_date = periods["local_now"].date()
    visit_hours = []
    if visit_logs is not None:
        for visit_log in visit_logs:
            visit = _utc_naive(getattr(visit_log, "visited_at", None))
            if visit and visit.replace(tzinfo=timezone.utc).astimezone(MOSCOW_TZ).date() == today_local_date:
                visit_hours.append(visit.replace(tzinfo=timezone.utc).astimezone(MOSCOW_TZ).hour)
    else:
        for student in students_models:
            visit = _utc_naive(getattr(student, "last_visit", None))
            if visit and visit.replace(tzinfo=timezone.utc).astimezone(MOSCOW_TZ).date() == today_local_date:
                visit_hours.append(visit.replace(tzinfo=timezone.utc).astimezone(MOSCOW_TZ).hour)
    hour_counts = Counter(visit_hours)
    peak_hours = ", ".join(f"{hour}:00 ({count})" for hour, count in hour_counts.most_common(2)) if visit_hours else "Нет чекинов сегодня"
    return {
        "revenue_today": int(today_revenue),
        "revenue_diff_text": f"{sign}{int(revenue_diff)} ₽ ({revenue_percent}%)",
        "top_discipline": str(top_key).upper() if top_key else "НЕТ АТЛЕТОВ",
        "peak_hours": peak_hours,
        "total_athletes": metrics["total_athletes"],
        "total_parents": metrics["total_parents"],
    }
