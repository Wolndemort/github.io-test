import io
from datetime import date, datetime, timedelta, timezone
from html import escape

from aiogram import Bot
from fastapi import Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from loguru import logger
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from admin_module.router_base import router, templates
from admin_module.utils import get_club_id_from_host, verify_webapp_admin, verify_webapp_staff, webapp_auth_gate
from admin_module.webapp_verify import verify_telegram_data
from database.db import CartItem, CartOrder, CashEntry, Club, PaymentOrder, Student, User, VisitLog, get_session, get_student_parent_ids
from services.analytics import build_expiry_series, build_registration_series, build_revenue_series, build_sales_breakdown, build_visit_series, calculate_admin_dashboard, calculate_cash_flow_periods, calculate_projected_renewal_revenue, calculate_revenue_periods, calculate_student_metrics, generate_students_excel, reporting_periods, moscow_calendar_date, moscow_date_boundary
from services.schedule_utils import normalize_schedule_block
from services.audit import audit_event
from services.delivery import telegram_call
from services.visit_cancellation import restore_cancelled_visit_balance


def _forecast_date_range(date_from: str | None, date_to: str | None, default_start: date, default_finish: date) -> tuple[str, str, date, date]:
    """Parse and validate one independent Forecast date filter."""
    start_text = date_from or default_start.isoformat()
    finish_text = date_to or default_finish.isoformat()
    try:
        start = date.fromisoformat(start_text)
        finish = date.fromisoformat(finish_text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Даты должны быть в формате YYYY-MM-DD") from exc
    if finish < start or finish - start > timedelta(days=366):
        raise HTTPException(status_code=400, detail="Период должен быть от 0 до 366 дней")
    return start_text, finish_text, start, finish


@router.get("/admin", response_class=HTMLResponse)
async def get_admin_dashboard(
    request: Request,
    session: AsyncSession = Depends(get_session),
    init_data: str | None = Query(default=None),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
):
    club_id = get_club_id_from_host(request)
    if not init_data:
        return HTMLResponse("""<!doctype html><meta charset='utf-8'>
<script src='https://telegram.org/js/telegram-web-app.js'></script>
<script>
const tg=window.Telegram.WebApp; tg.ready();
if (!tg.initData) document.body.innerText='Откройте админку из Telegram';
else location.replace(location.pathname+'?club_id=' + encodeURIComponent(new URLSearchParams(location.search).get('club_id') || '') + '&init_data=' + encodeURIComponent(tg.initData));
</script>""", status_code=401)
    club = (await session.execute(select(Club).where(Club.id == club_id))).scalar_one_or_none()
    await verify_webapp_admin(club, init_data)
    club_settings = club.club_settings or {} if club else {}
    timeout_minutes = club_settings.get("limits", {}).get("session_timeout_minutes", 150)
    students = list((await session.execute(select(Student).where(Student.club_id == club_id))).scalars().all())
    students_by_id = {student.id: student for student in students}
    visit_logs = list((await session.execute(
        select(VisitLog).where(VisitLog.club_id == club_id).order_by(VisitLog.visited_at.desc())
    )).scalars().all())
    now_local = reporting_periods()["now"]
    start_date = moscow_date_boundary(date_from).date() if date_from else None
    end_date = moscow_date_boundary(date_to).date() if date_to else None
    active_sessions, past_sessions = [], []
    for student in students:
        if student.last_visit:
            last_visit_naive = student.last_visit.replace(tzinfo=None)
            time_passed = now_local - last_visit_naive
            session_end = last_visit_naive + timedelta(minutes=timeout_minutes)
            # БД хранит наивные UTC-времена; для админского интерфейса показываем МСК.
            display_last_visit = last_visit_naive + timedelta(hours=3)
            display_session_end = session_end + timedelta(hours=3)
            display_date = display_last_visit.date()
            if start_date and display_date < start_date:
                continue
            if end_date and display_date > end_date:
                continue
            info = {"student_id": student.id, "name": student.name, "balance": student.balance_lessons or 0, "parent_id": student.parent_id, "last_visit": display_last_visit.strftime("%d.%m.%Y %H:%M"), "session_end": display_session_end.strftime("%H:%M"), "time_passed_mins": int(time_passed.total_seconds() // 60)}
            (active_sessions if time_passed < timedelta(minutes=timeout_minutes) else past_sessions).append(info)
            if time_passed < timedelta(minutes=timeout_minutes):
                info["mins_left"] = max(0, int((session_end - now_local).total_seconds() // 60))
    # История должна строиться по журналу СКУД, а не по последнему визиту
    # ученика: last_visit хранит только одну (последнюю) отметку.
    past_sessions = []
    for visit in visit_logs:
        student = students_by_id.get(visit.student_id)
        if not student or not visit.visited_at:
            continue
        visit_at = visit.visited_at.replace(tzinfo=None)
        display_visit_at = visit_at + timedelta(hours=3)
        if start_date and display_visit_at.date() < start_date:
            continue
        if end_date and display_visit_at.date() > end_date:
            continue
        elapsed = now_local - visit_at
        if elapsed < timedelta(minutes=timeout_minutes):
            continue
        past_sessions.append({
            "student_id": student.id,
            "name": student.name,
            "balance": student.balance_lessons or 0,
            "parent_id": student.parent_id,
            "last_visit": display_visit_at.strftime("%d.%m.%Y %H:%M"),
            "session_end": (visit_at + timedelta(minutes=timeout_minutes, hours=3)).strftime("%H:%M"),
            "time_passed_mins": int(elapsed.total_seconds() // 60),
        })
    active_sessions.sort(key=lambda x: x["time_passed_mins"])
    past_sessions.sort(key=lambda x: x["last_visit"], reverse=True)
    return templates.TemplateResponse("admin.html", {"request": request, "club_id": club_id, "active_sessions": active_sessions, "past_sessions": past_sessions, "timeout_minutes": timeout_minutes, "filters": {"date_from": date_from or "", "date_to": date_to or ""}, **calculate_admin_dashboard(students, visit_logs=visit_logs)})


@router.post("/webapp/admin/visits/{student_id}/cancel")
async def cancel_active_visit(
    student_id: int,
    club_id: int = Query(...),
    init_data: str = Query(...),
    session: AsyncSession = Depends(get_session),
):
    """Cancel only the currently active check-in and restore its accounting."""
    club = await session.get(Club, club_id)
    actor = await verify_webapp_staff(club, init_data, session, "manual_checkin")
    student = await session.get(Student, student_id, with_for_update=True)
    if not student or student.club_id != club_id:
        raise HTTPException(status_code=404, detail="Атлет не найден")
    timeout_minutes = int(((club.club_settings or {}).get("limits", {}) or {}).get("session_timeout_minutes", 150) or 150)
    now_local = reporting_periods()["now"]
    active_visit = (await session.execute(
        select(VisitLog)
        .where(
            VisitLog.club_id == club_id,
            VisitLog.student_id == student_id,
            or_(VisitLog.source.is_(None), VisitLog.source != "repeat"),
        )
        .order_by(VisitLog.visited_at.desc())
        .limit(1)
        .with_for_update()
    )).scalar_one_or_none()
    if not active_visit or not active_visit.visited_at or now_local - active_visit.visited_at.replace(tzinfo=None) >= timedelta(minutes=timeout_minutes):
        raise HTTPException(status_code=409, detail="Активная сессия уже закончилась")

    deleted_logs = (await session.execute(
        select(VisitLog).where(
            VisitLog.club_id == club_id,
            VisitLog.student_id == student_id,
            VisitLog.visited_at >= active_visit.visited_at,
        )
    )).scalars().all()
    deleted_advance = any(log.source == "advance" for log in deleted_logs)
    for log in deleted_logs:
        await session.delete(log)

    # A paid check-in is accounted for when the session is closed.  If an
    # administrator cancels that active session, the reserved lesson must be
    # returned immediately.  Advance visits are debt entries and are handled
    # separately below.
    restore_cancelled_visit_balance(student, deleted_logs)

    previous_visit = await session.scalar(
        select(VisitLog.visited_at)
        .where(
            VisitLog.club_id == club_id,
            VisitLog.student_id == student_id,
            VisitLog.visited_at < active_visit.visited_at,
            or_(VisitLog.source.is_(None), VisitLog.source != "repeat"),
        )
        .order_by(VisitLog.visited_at.desc())
        .limit(1)
    )
    student.last_visit = previous_visit
    if deleted_advance:
        remaining_advance = list((await session.scalars(
            select(VisitLog.visited_at)
            .where(VisitLog.club_id == club_id, VisitLog.student_id == student_id, VisitLog.source == "advance")
            .order_by(VisitLog.visited_at.asc())
        )).all())
        student.advance_debt_lessons = len(remaining_advance)
        student.advance_debt_days = (
            max(1, (remaining_advance[-1].date() - remaining_advance[0].date()).days + 1)
            if remaining_advance else 0
        )
    await session.commit()
    audit_event("active_visit_cancelled", club_id=club_id, action="cancel", object_type="student", object_id=student_id)
    actor_name = escape(str(actor.get("first_name") or actor.get("username") or "администратор"))
    entered_at = active_visit.visited_at.replace(tzinfo=None).strftime("%d.%m.%Y %H:%M")
    parent_ids = await get_student_parent_ids(student.id, session)
    recipients = {int(parent_id) for parent_id in parent_ids}
    if club.owner_id:
        recipients.add(int(club.owner_id))
    bot = Bot(club.bot_token)
    try:
        client_text = (
            f"↩️ <b>Посещение отменено</b>\nАтлет: <b>{escape(student.name)}</b>\n"
            f"Вход: {entered_at}\nПосещение отменено администратором. Занятие не списано."
        )
        admin_text = (
            f"↩️ <b>Посещение отменено</b>\nАтлет: <b>{escape(student.name)}</b>\n"
            f"Вход: {entered_at}\nАдминистратор: {actor_name}\nСписание не произведено."
        )
        for recipient_id in recipients:
            text = admin_text if club.owner_id and int(recipient_id) == int(club.owner_id) else client_text
            try:
                await telegram_call(lambda recipient_id=recipient_id, text=text: bot.send_message(recipient_id, text, parse_mode="HTML"))
            except Exception as exc:
                logger.warning("Не удалось уведомить получателя об отмене занятия chat=%s student=%s: %s", recipient_id, student_id, exc)
    finally:
        await bot.session.close()
    return {"ok": True, "student_id": student_id, "deleted_logs": len(deleted_logs)}


@router.get("/revenue", response_class=HTMLResponse)
async def get_revenue_stats(request: Request, session: AsyncSession = Depends(get_session), init_data: str | None = Query(default=None), date_from: str | None = Query(default=None), date_to: str | None = Query(default=None)):
    club_id = get_club_id_from_host(request)
    club = (await session.execute(select(Club).where(Club.id == club_id))).scalar_one_or_none()
    if not init_data:
        return webapp_auth_gate(request, club_id)
    if isinstance(init_data, str) or init_data is None:
        await verify_webapp_admin(club, init_data)
    club_name = ((club.club_settings or {}).get("ui", {}).get("club_name") if club else None) or (club.name if club else "Фитнес-клуб")
    periods = reporting_periods()
    start = moscow_date_boundary(date_from) if date_from else periods["month"]
    end = moscow_date_boundary(date_to) + timedelta(days=1) if date_to else None
    payment_filter = [PaymentOrder.club_id == club_id, PaymentOrder.status == "CONFIRMED", PaymentOrder.created_at >= start]
    cart_filter = [CartOrder.club_id == club_id, CartOrder.status == "CONFIRMED", CartOrder.created_at >= start]
    cash_filter = [CashEntry.club_id == club_id, CashEntry.created_at >= start]
    if end:
        payment_filter.append(PaymentOrder.created_at < end); cart_filter.append(CartOrder.created_at < end); cash_filter.append(CashEntry.created_at < end)
    payments = (await session.execute(select(PaymentOrder.student_id, PaymentOrder.amount_kopecks, PaymentOrder.created_at, PaymentOrder.provider_payment_id, PaymentOrder.type).where(*payment_filter))).all()
    cart_payments = (await session.execute(select(CartOrder.amount_kopecks, CartOrder.created_at, CartOrder.provider_payment_id).where(*cart_filter))).all()
    cash_entries = (await session.execute(select(CashEntry).where(*cash_filter))).scalars().all()
    rows = [type("PaymentRow", (), {"amount_kopecks": amount, "created_at": created_at}) for _student_id, amount, created_at in payments]
    rows.extend(type("PaymentRow", (), {"amount_kopecks": amount, "created_at": created_at}) for amount, created_at in cart_payments)
    rows.extend(type("PaymentRow", (), {"amount_kopecks": entry.amount_kopecks, "created_at": entry.created_at}) for entry in cash_entries if entry.entry_type == "income")
    revenue = calculate_revenue_periods(rows)
    revenue_today, revenue_week, revenue_month = revenue["today"], revenue["week"], revenue["month"]
    cash_flow = calculate_cash_flow_periods(cash_entries, now=periods["now"], cash_sales=rows)
    period_revenue = sum(int(row.amount_kopecks or 0) for row in rows) / 100
    period_expenses = sum(int(entry.amount_kopecks or 0) for entry in cash_entries if entry.entry_type == "expense") / 100
    period_margin = period_revenue - period_expenses
    students = (await session.execute(select(Student).where(Student.club_id == club_id))).scalars().all()
    if not students:
        return templates.TemplateResponse("stats.html", {"request": request, "empty": True, "club_id": club_id, "club_name": club_name, "filters": {"date_from": date_from or "", "date_to": date_to or ""}})
    metrics = calculate_student_metrics(students, now=periods["now"])
    total_athletes = metrics["total_athletes"]
    total_parents = metrics["total_parents"]
    active_passes = metrics["active_passes"]
    frozen_passes = metrics["frozen_passes"]
    burning_passes = metrics["burning_passes"]
    inactive_passes = metrics["inactive_passes"]
    total_lessons_left = metrics["total_lessons_left"]
    churned_students = [{"name": s.name, "parent_id": getattr(s, "parent_id", None)} for s in metrics["inactive_students"]]
    discipline_counts = metrics["discipline_counts"]
    names = {"boxing": "🥊 Бокс", "kickboxing": "🤼‍♂️ Кикбоксинг", "bjj": "🥋 Бразильское джиу-джитсу", "yoga": "🧘‍♂️ Йога"}
    disciplines_stats = [{"name": names.get(k, f"🏃‍♂️ {k}"), "active_athletes": v} for k, v in discipline_counts.items()]
    top_cutoff = periods["now"] - timedelta(days=30)
    recent_payments = list((await session.execute(select(PaymentOrder).where(PaymentOrder.club_id == club_id, PaymentOrder.status == "CONFIRMED", PaymentOrder.created_at >= top_cutoff))).scalars().all())
    recent_cart_orders = list((await session.execute(select(CartOrder).where(CartOrder.club_id == club_id, CartOrder.status == "CONFIRMED", CartOrder.created_at >= top_cutoff))).scalars().all())
    recent_cart_items = list((await session.execute(select(CartItem).where(CartItem.cart_order_id.in_([order.id for order in recent_cart_orders])))).scalars().all()) if recent_cart_orders else []
    sales_breakdown = build_sales_breakdown(recent_payments, recent_cart_orders, recent_cart_items, now=periods["now"])
    return templates.TemplateResponse("stats.html", {"request": request, "empty": False, "club_id": club_id, "club_name": club_name, "filters": {"date_from": date_from or "", "date_to": date_to or ""}, "total_athletes": total_athletes, "total_parents": total_parents, "retention_rate": metrics["retention_rate"], "active_passes": active_passes, "frozen_passes": frozen_passes, "burning_passes": burning_passes, "inactive_passes": inactive_passes, "total_lessons_left": total_lessons_left, "disciplines_stats": disciplines_stats, "churned_students": churned_students, "top_products": sales_breakdown["products"], "top_subscriptions": sales_breakdown["subscriptions"], "top_sales_period": "последние 30 дней", "revenue_today": round(revenue_today, 2), "revenue_week": round(revenue_week, 2), "revenue_month": round(revenue_month, 2), "period_revenue": round(period_revenue, 2), "period_expenses": round(period_expenses, 2), "period_margin": round(period_margin, 2), "expenses_today": cash_flow["today_expense"], "expenses_week": cash_flow["week_expense"], "expenses_month": cash_flow["month_expense"], "cash_income_today": cash_flow["today_income"], "cash_income_week": cash_flow["week_income"], "cash_income_month": cash_flow["month_income"], "cash_margin_today": cash_flow["today_margin"], "cash_margin_week": cash_flow["week_margin"], "cash_margin_month": cash_flow["month_margin"], "payment_types": {"FIRST": 0, "RECURRENT": 0}})


@router.get("/forecast", response_class=HTMLResponse)
async def get_forecast_page(request: Request, session: AsyncSession = Depends(get_session), init_data: str | None = Query(default=None), date_from: str | None = Query(default=None), date_to: str | None = Query(default=None), revenue_from: str | None = Query(default=None), revenue_to: str | None = Query(default=None), visits_from: str | None = Query(default=None), visits_to: str | None = Query(default=None)):
    club_id = get_club_id_from_host(request)
    club = (await session.execute(select(Club).where(Club.id == club_id))).scalar_one_or_none()
    if not init_data:
        return webapp_auth_gate(request, club_id)
    await verify_webapp_staff(club, init_data, session, "forecast_view")
    now = reporting_periods()["now"]
    local_today = reporting_periods()["local_now"].date()
    # По умолчанию показываем контекст: 30 дней факта и 30 дней прогноза.
    # Пользователь может выбрать любой период, вплоть до разрешённых 366 дней.
    start, finish, start_date, finish_date = _forecast_date_range(
        date_from, date_to, local_today - timedelta(days=30), local_today + timedelta(days=30)
    )
    # Revenue metrics use a rolling 31-calendar-day window by default:
    # today plus the previous 30 days. The revenue filter controls both the
    # revenue chart and the average revenue card.
    revenue_start, revenue_finish, revenue_start_date, revenue_finish_date = _forecast_date_range(
        revenue_from, revenue_to, local_today - timedelta(days=30), local_today
    )
    visits_start, visits_finish, visits_start_date, visits_finish_date = _forecast_date_range(
        visits_from, visits_to, start_date, finish_date
    )
    students = list((await session.execute(select(Student).where(Student.club_id == club_id))).scalars().all())
    visits = list((await session.execute(select(VisitLog).where(VisitLog.club_id == club_id))).scalars().all())
    payments = list((await session.execute(select(PaymentOrder).where(PaymentOrder.club_id == club_id, PaymentOrder.status == "CONFIRMED"))).scalars().all())
    cart_orders = list((await session.execute(select(CartOrder).where(CartOrder.club_id == club_id, CartOrder.status == "CONFIRMED"))).scalars().all())
    cart_items = list((await session.execute(select(CartItem).join(CartOrder, CartOrder.id == CartItem.cart_order_id).where(CartOrder.club_id == club_id, CartOrder.status == "CONFIRMED", CartItem.item_type == "subscription"))).scalars().all())
    cash_entries = list((await session.execute(select(CashEntry).where(CashEntry.club_id == club_id))).scalars().all())
    # CartItem keeps the catalogue price. Allocate the actually paid order
    # total back to each line so discounts are reflected in the forecast.
    confirmed_cart_orders = {order.id: order for order in cart_orders}
    all_cart_items = list((await session.execute(
        select(CartItem).where(CartItem.cart_order_id.in_(list(confirmed_cart_orders)))
    )).scalars().all()) if confirmed_cart_orders else []
    all_items_by_order = {}
    for item in all_cart_items:
        all_items_by_order.setdefault(item.cart_order_id, []).append(item)
    for order_id, order_items in all_items_by_order.items():
        order = confirmed_cart_orders[order_id]
        raw_total = sum(int(item.unit_price_kopecks or 0) * int(item.quantity or 1) for item in order_items)
        allocated = 0
        for index, item in enumerate(order_items):
            raw_line = int(item.unit_price_kopecks or 0) * int(item.quantity or 1)
            if index == len(order_items) - 1:
                net_line = int(order.amount_kopecks or 0) - allocated
            elif raw_total > 0:
                net_line = int(int(order.amount_kopecks or 0) * raw_line / raw_total)
            else:
                net_line = 0
            allocated += net_line
            if item.item_type == "subscription":
                item.forecast_unit_price_kopecks = net_line / max(1, int(item.quantity or 1))
            # CartItem has no timestamp of its own; period metrics use the
            # parent order's sale timestamp.
            item.forecast_created_at = order.created_at

    revenue_start_boundary = moscow_date_boundary(revenue_start_date)
    revenue_end_boundary = moscow_date_boundary(revenue_finish_date + timedelta(days=1))

    def in_revenue_period(value):
        return value is not None and revenue_start_boundary <= value < revenue_end_boundary

    period_payments = [payment for payment in payments if in_revenue_period(getattr(payment, "created_at", None))]
    period_cart_items = [item for item in cart_items if in_revenue_period(getattr(item, "forecast_created_at", None))]
    forecast = calculate_projected_renewal_revenue(
        students, visits, period_payments, club.club_settings if club else {},
        start, finish, now, cart_items=period_cart_items
    )
    visit_map = {}
    for visit in visits:
        if visit.student_id not in visit_map or visit.visited_at > visit_map[visit.student_id]: visit_map[visit.student_id] = visit.visited_at
    rows = []
    for student in forecast["students"]:
        last = visit_map.get(student.id, student.last_visit)
        expiry = student.expire_date.date() if student.expire_date else None
        days_to_expiry = (expiry - local_today).days if expiry else 9999
        bucket = "Уже закончился" if days_to_expiry < 0 else ("До 7 дней" if days_to_expiry <= 7 else "До 30 дней")
        rows.append({"name": student.name, "parent_id": student.parent_id, "expire_date": student.expire_date, "last_visit": last, "discipline": student.discipline or "—", "priority": "Высокий" if last and (now - last).days <= 7 else "Средний", "bucket": bucket})
    rows.sort(key=lambda row: (row["priority"] != "Высокий", row["expire_date"] or now))
    discipline_counts = {}
    for row in rows:
        discipline_counts[row["discipline"]] = discipline_counts.get(row["discipline"], 0) + 1
    forecast["discipline_counts"] = discipline_counts
    expiry_chart = build_expiry_series(rows, start_date, finish_date)
    forecast["expiry_series"] = expiry_chart["series"]
    forecast["peak_expiry_count"] = expiry_chart["peak_count"]
    forecast["peak_expiry_days"] = expiry_chart["peak_days"]
    revenue_chart = build_revenue_series(payments, cart_orders, cash_entries, revenue_start_date, revenue_finish_date, reporting_periods()["local_now"].date())
    forecast["revenue_series"] = revenue_chart["series"]
    forecast["peak_revenue_amount"] = revenue_chart["peak_amount"]
    forecast["peak_revenue_day"] = revenue_chart["peak_day"]
    visit_chart = build_visit_series(visits, visits_start_date, visits_finish_date)
    forecast["visit_series"] = visit_chart["series"]
    forecast["peak_visit_count"] = visit_chart["peak_count"]
    forecast["peak_visit_days"] = visit_chart["peak_days"]
    today = reporting_periods()["local_now"].date()
    age_counts = {"1–10": 0, "11–15": 0, "16+": 0, "Без даты рождения": 0}
    for student in students:
        if not student.birthday:
            age_counts["Без даты рождения"] += 1
        else:
            age = today.year - student.birthday.year - ((today.month, today.day) < (student.birthday.month, student.birthday.day))
            age_counts["1–10" if age <= 10 else "11–15" if age <= 15 else "16+"] += 1
    registrations = [{"date": moscow_calendar_date(s.created_at).isoformat(), "name": s.name, "discipline": s.discipline or "—"} for s in students if getattr(s, "created_at", None) and start_date <= moscow_calendar_date(s.created_at) <= finish_date]
    registration_forecast = build_registration_series(students, start_date, finish_date, today)
    return templates.TemplateResponse("forecast.html", {"request": request, "club_id": club_id, "club_name": club.name if club else "Клуб", "filters": {"date_from": start, "date_to": finish, "revenue_from": revenue_start, "revenue_to": revenue_finish, "visits_from": visits_start, "visits_to": visits_finish}, "forecast": forecast, "rows": rows, "age_counts": age_counts, "registrations": registrations, "registration_forecast": registration_forecast})


@router.get("/stats/export/excel")
async def export_students_to_excel(request: Request, session: AsyncSession = Depends(get_session), init_data: str | None = Query(default=None)):
    club_id = get_club_id_from_host(request)
    club = (await session.execute(select(Club).where(Club.id == club_id))).scalar_one_or_none()
    await verify_webapp_admin(club, init_data)
    students = list((await session.execute(select(Student).where(Student.club_id == club_id))).scalars().all())
    if not students:
        return StreamingResponse(io.BytesIO(), media_type="application/vnd.ms-excel")
    excel_file = generate_students_excel(students)
    return StreamingResponse(excel_file, headers={"Content-Disposition": f'attachment; filename="report_club_{club_id}.xlsx"'}, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@router.get("/webapp/schedule", response_class=HTMLResponse)
async def webapp_schedule_page(request: Request, club_id: int = None, session: AsyncSession = Depends(get_session), init_data: str | None = Query(default=None)):
    from sqlalchemy.future import select
    if not club_id:
        club_id = get_club_id_from_host(request)
    if not club_id:
        return HTMLResponse(content="<h1>❌ Ошибка: Не удалось определить ID клуба</h1>", status_code=400)
    club = (await session.execute(select(Club).where(Club.id == club_id))).scalar_one_or_none()
    if not club:
        return HTMLResponse(content="<h1>🏰 Клуб не найден в системе SpeedyCRM</h1>", status_code=404)
    if not init_data:
        return HTMLResponse("""<!doctype html><meta charset='utf-8'>
<script src='https://telegram.org/js/telegram-web-app.js'></script><script>
const tg=window.Telegram.WebApp; tg.ready();
if (!tg.initData) document.body.innerText='Откройте приложение из Telegram';
else location.replace(location.pathname+'?club_id=' + encodeURIComponent(new URLSearchParams(location.search).get('club_id') || '') + '&init_data=' + encodeURIComponent(tg.initData));
</script>""", status_code=401)
    if not verify_telegram_data(init_data, club.bot_token):
        raise HTTPException(status_code=403, detail="Недействительные данные Telegram")
    settings = club.club_settings if isinstance(club.club_settings, dict) else {}
    disciplines_data = settings.get("disciplines", {})
    day_names = {"mon": "Понедельник", "tue": "Вторник", "wed": "Среда", "thu": "Четверг", "fri": "Пятница", "sat": "Суббота", "sun": "Воскресенье"}
    parsed_disciplines = []
    if isinstance(disciplines_data, dict):
        for discipline_key, disc_content in disciplines_data.items():
            if not isinstance(disc_content, dict): continue
            if not disc_content.get("active", True): continue
            parsed_days = []
            for day_key, day_title in day_names.items():
                lessons = normalize_schedule_block(disc_content.get("schedule", {})).get(day_key, [])
                if not lessons: continue
                parsed_lessons = []
                for lesson in lessons:
                    if not isinstance(lesson, dict): continue
                    max_slots = int(lesson.get("max_slots") or lesson.get("slots") or lesson.get("limit") or 50)
                    taken_slots = int(lesson.get("taken_slots") or 0)
                    parsed_lessons.append({"time": str(lesson.get("time", "00:00")), "coach": str(lesson.get("coach", "Инструктор")), "duration_minutes": int(lesson.get("duration_minutes", 60)), "max_slots": max_slots, "free_slots": max(0, max_slots - taken_slots)})
                if parsed_lessons: parsed_days.append({"key": day_key, "title": day_title, "lessons": parsed_lessons})
            parsed_disciplines.append({"code": str(discipline_key), "name": str(disc_content.get("name") or discipline_key), "days": parsed_days})
    ui = settings.get("ui", {}) if isinstance(settings.get("ui", {}), dict) else {}
    loading = ui.get("loading", {}) if isinstance(ui.get("loading", {}), dict) else {}
    loading_logo = str(loading.get("logo_url") or ui.get("logo_url") or "").strip()
    if loading_logo and loading.get("logo_rev"):
        loading_logo = f"{loading_logo}?v={loading['logo_rev']}"
    return templates.TemplateResponse("schedule.html", {"request": request, "club_id": club_id, "club_name": club.name or "Без названия", "disciplines": parsed_disciplines, "loading": {"enabled": bool(loading.get("enabled", False)), "duration_ms": max(300, min(10000, int(loading.get("duration_ms", 1200)))), "message": str(loading.get("message", "Загружаем приложение…"))}, "logo_url": loading_logo})


@router.get("/webapp/live_cam", response_class=HTMLResponse)
async def get_cameras_page(request: Request, club_id: int = Query(...), init_data: str | None = Query(default=None), session: AsyncSession = Depends(get_session)):
    club = await session.get(Club, club_id)
    if not init_data:
        return webapp_auth_gate(request, club_id)
    await verify_webapp_admin(club, init_data)
    return templates.TemplateResponse("cameras.html", {"request": request, "club_id": club_id})
