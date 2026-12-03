from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone
from html import escape
from zoneinfo import ZoneInfo

from aiogram import types
from loguru import logger
from sqlalchemy import desc, select

from config import ADMIN_IDS
from database.db import (
    AsyncSessionLocal,
    CartOrder,
    CashEntry,
    Club,
    ClubProduct,
    ClubStaff,
    PaymentOrder,
    Student,
    StudentParent,
    User,
    Discount,
    DiscountAssignment,
    VisitLog,
    create_db_backup,
    get_daily_stats,
    get_expire_students_grouped,
    get_student_parent_ids,
    add_abon,
)
from handlers.buttons import get_profile_keyboard
from admin_module.utils import is_staff_or_owner
from services.order_notifications import notify_stock_reminders
from services.analytics import calculate_admin_dashboard, calculate_daily_business_report, moscow_calendar_date, reporting_periods, is_subscription_active
from services.bot_registry import bots_dict
from services.audit import audit_event
from services.advance_visits import advance_config

MOSCOW_TZ = ZoneInfo("Europe/Moscow")


async def activate_subscription_reserves() -> None:
    """Activate paid subscription reserves in order and notify both sides."""
    today = datetime.now(MOSCOW_TZ).date()
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(PaymentOrder).where(
                PaymentOrder.status.in_(("CONFIRMED", "SUCCEEDED", "PAID")),
                PaymentOrder.activation_status == "RESERVED",
                PaymentOrder.scheduled_start <= datetime.combine(today, datetime.min.time()),
                PaymentOrder.student_id.is_not(None),
            ).order_by(PaymentOrder.scheduled_start.asc(), PaymentOrder.created_at.asc()).with_for_update()
        )
        orders = result.scalars().all()
        for order in orders:
            student = await session.get(Student, order.student_id, with_for_update=True)
            club = await session.get(Club, order.club_id)
            if not student or not club:
                continue
            # A previous reserve may still be active; leave this one queued.
            if student.expire_date and student.expire_date.date() >= today:
                order.scheduled_start = datetime.combine(student.expire_date.date() + timedelta(days=1), datetime.min.time())
                continue
            activated = await add_abon(
                student_id=student.id,
                lessons_count=order.lesson_count,
                session=session,
                club_id=club.id,
                club_settings=club.club_settings or {},
                days_to_add=order.days_to_add,
                discipline=order.discipline,
            )
            if not activated:
                continue
            order.activation_status = "ACTIVE"
            order.scheduled_start = None
            await session.commit()
            bot = bots_dict.get(club.bot_token)
            if not bot:
                continue
            text = (
                f"🎉 <b>Резервный абонемент активирован</b>\n\n"
                f"Атлет: <b>{escape(student.name)}</b>\n"
                f"Тариф: <b>{'Безлимит' if order.lesson_count == 999 else f'{order.lesson_count} занятий'}</b>\n"
                f"Действует до: <b>{activated[0]}</b>"
            )
            for recipient in await get_student_parent_ids(student.id, session):
                try:
                    await bot.send_message(int(recipient), text, parse_mode="HTML")
                except Exception as exc:
                    logger.warning("reserve activation notification failed: %s", exc)
            if club.owner_id:
                try:
                    await bot.send_message(int(club.owner_id), "📢 " + text, parse_mode="HTML")
                except Exception as exc:
                    logger.warning("reserve activation admin notification failed: %s", exc)


def _club_subscription_days_left(expire_at: datetime, now: datetime | None = None) -> int:
    """Return remaining calendar days in Moscow for a club SaaS subscription."""
    current = now or reporting_periods()["local_now"]
    if current.tzinfo is not None:
        current = current.astimezone(MOSCOW_TZ).replace(tzinfo=None)
    expiry_local = expire_at.replace(tzinfo=timezone.utc).astimezone(MOSCOW_TZ).date()
    return (expiry_local - current.date()).days


async def send_club_subscription_expiry_reminders() -> None:
    """Notify club owners 7, 4 and 2 days before SaaS access expires."""
    periods = reporting_periods()
    local_now = periods["local_now"]
    async with AsyncSessionLocal() as session:
        clubs = (await session.execute(
            select(Club).where(Club.subscription_expire_at.is_not(None))
        )).scalars().all()

    for club in clubs:
        if not club.owner_id or not club.bot_token or not club.subscription_expire_at:
            continue
        bot = bots_dict.get(club.bot_token)
        if not bot:
            continue
        expire_at = club.subscription_expire_at.replace(tzinfo=None)
        days_left = _club_subscription_days_left(expire_at, local_now)
        if days_left not in {7, 4, 2}:
            continue
        notification_key = f"notify:club-saas-expiry:{club.id}:{expire_at.isoformat()}:{days_left}"
        if not await _notification_once(notification_key, ttl=10 * 86400):
            continue
        try:
            await bot.send_message(
                chat_id=int(club.owner_id),
                text=(
                    f"⏳ <b>Подписка клуба заканчивается через {days_left} дн.</b>\n\n"
                    f"Клуб: <b>{escape(club.name or 'Клуб')}</b>\n"
                    f"Дата окончания: <b>{expire_at.strftime('%d.%m.%Y')}</b>\n\n"
                    "Продлите подписку заранее, чтобы кабинет и функции клуба не были заблокированы."
                ),
                parse_mode="HTML",
                reply_markup=types.InlineKeyboardMarkup(inline_keyboard=[[
                    types.InlineKeyboardButton(text="💳 Перейти к оплате", callback_data="pay_menu")
                ]]),
            )
        except Exception as reminder_error:
            await _notification_forget(notification_key)
            logger.error(
                "Не удалось отправить напоминание об окончании SaaS-подписки club=%s owner=%s: %s",
                club.id,
                club.owner_id,
                reminder_error,
            )

async def send_discount_reminders():
    """Notify clients and responsible club staff about discount lifecycle."""
    today = reporting_periods()["local_now"].date()
    async with AsyncSessionLocal() as session:
        global_rows = (await session.execute(
            select(Discount, Club).join(Club, Club.id == Discount.club_id).where(
                Discount.is_global.is_(True), Discount.is_active.is_(True)
            )
        )).all()
        for discount, club in global_rows:
            settings = club.club_settings if isinstance(club.club_settings, dict) else {}
            if not settings.get("features", {}).get("discount_reminders", True) or not club.owner_id:
                continue
            bot = bots_dict.get(club.bot_token)
            if not bot:
                continue
            value = f"{discount.value}%" if discount.kind == "percent" else f"{discount.value / 100:g} ₽"
            if discount.starts_at and discount.starts_at == today:
                key = f"notify:club-discount-start:{club.id}:{discount.id}:{discount.starts_at}"
                if await _notification_once(key, ttl=90 * 86400):
                    try:
                        await bot.send_message(club.owner_id, f"🏷️ <b>Клубная скидка началась</b>\n\n{escape(discount.name)} — <b>{value}</b>. Действует до: <code>{discount.ends_at.strftime('%d.%m.%Y') if discount.ends_at else 'без срока'}</code>.", parse_mode="HTML")
                    except Exception:
                        await _notification_forget(key)
            if discount.ends_at and discount.ends_at < today:
                key = f"notify:club-discount-expired:{club.id}:{discount.id}:{discount.ends_at}"
                if await _notification_once(key, ttl=90 * 86400):
                    try:
                        await bot.send_message(club.owner_id, f"🏷️ <b>Клубная скидка закончилась</b>\n\n{escape(discount.name)} — {value}. Срок истёк: <code>{discount.ends_at.strftime('%d.%m.%Y')}</code>.", parse_mode="HTML")
                    except Exception:
                        await _notification_forget(key)
        rows = (await session.execute(select(Discount, DiscountAssignment, Club, User, Student).join(DiscountAssignment, DiscountAssignment.discount_id == Discount.id).join(Club, Club.id == Discount.club_id).outerjoin(User, User.user_id == DiscountAssignment.user_id).outerjoin(Student, Student.id == DiscountAssignment.student_id).where(Discount.is_active.is_(True)))).all()
        for discount, assignment, club, user, student in rows:
            settings = club.club_settings if isinstance(club.club_settings, dict) else {}
            if not settings.get("features", {}).get("discount_reminders", True):
                continue
            recipient_id = assignment.user_id or getattr(student, "parent_id", None)
            if discount.starts_at and discount.starts_at > today:
                continue
            bot = bots_dict.get(club.bot_token)
            if not bot or not recipient_id:
                continue
            value = f"{discount.value}%" if discount.kind == "percent" else f"{discount.value / 100:g} ₽"
            if discount.ends_at and discount.ends_at < today:
                key = f"notify:discount-expired:{club.id}:{recipient_id}:{discount.id}:{discount.ends_at}"
                if await _notification_once(key, ttl=90 * 86400):
                    text = f"🏷️ <b>Скидка закончилась</b>\n\n{escape(discount.name)} — {value}.\nСрок действия истёк: <code>{discount.ends_at.strftime('%d.%m.%Y')}</code>."
                    try:
                        await bot.send_message(recipient_id, text, parse_mode="HTML")
                        if club.owner_id and int(club.owner_id) != int(recipient_id):
                            await bot.send_message(club.owner_id, f"🏷️ Скидка «{escape(discount.name)}» закончилась у клиента.", parse_mode="HTML")
                    except Exception:
                        await _notification_forget(key)
                continue
            if discount.ends_at and (discount.ends_at - today).days <= 1:
                reminder_kind = "expiry"
                text = f"⏳ <b>Скидка заканчивается</b>\n\n{escape(discount.name)} — {value}.\nДействует до: <code>{discount.ends_at.strftime('%d.%m.%Y')}</code>."
            else:
                reminder_kind = "active"
                text = f"🏷️ <b>Ваша скидка активна</b>\n\n{escape(discount.name)} — <b>{value}</b>.\nДействует до: <code>{discount.ends_at.strftime('%d.%m.%Y') if discount.ends_at else 'без срока'}</code>."
            key = f"notify:discount-{reminder_kind}:{club.id}:{recipient_id}:{discount.id}:{discount.starts_at}:{discount.ends_at}"
            if not await _notification_once(key, ttl=35 * 86400 if reminder_kind == "active" else 3 * 86400):
                continue
            try:
                await bot.send_message(int(recipient_id), text, parse_mode="HTML")
            except Exception:
                await _notification_forget(key)


async def expire_student_freezes():
    """Automatically finish freezes whose paid/free period has elapsed."""
    now = reporting_periods()["now"].replace(tzinfo=None)
    async with AsyncSessionLocal() as session:
        students = (await session.execute(
            # Несколько экземпляров bot могут одновременно выполнять один
            # scheduler job. Блокируем строки на время изменения, чтобы один
            # и тот же freeze не завершился и не отправил уведомления дважды.
            select(Student)
            .where(Student.is_frozen == 1, Student.frozen_at.is_not(None))
            .with_for_update(skip_locked=True)
        )).scalars().all()
        for student in students:
            frozen_at = student.frozen_at.replace(tzinfo=None)
            freeze_days = int(student.frozen_days or 0)
            if not freeze_days or now < frozen_at + timedelta(days=freeze_days):
                continue
            student.is_frozen = 0
            student.frozen_at = None
            student.frozen_days = None
            club = await session.get(Club, student.club_id)
            bot = bots_dict.get(club.bot_token) if club else None
            if bot:
                text = f"❄️ <b>Заморозка завершена</b>\n\nАтлет: <b>{escape(student.name)}</b>\nАбонемент снова активен."
                for parent_id in await get_student_parent_ids(student.id, session):
                    try:
                        await bot.send_message(parent_id, text, parse_mode="HTML")
                    except Exception as exc:
                        logger.warning(f"Не удалось уведомить родителя {parent_id} о завершении заморозки: {exc}")
                if club.owner_id:
                    try:
                        await bot.send_message(club.owner_id, text, parse_mode="HTML")
                    except Exception as exc:
                        logger.warning(f"Не удалось уведомить владельца о завершении заморозки: {exc}")
        await session.commit()


async def send_backup_to_admin():
    """Создает бэкап всей БД и отправляет Супер-админам."""
    path = await create_db_backup()
    if not path or not os.path.exists(path):
        logger.error("❌ Файл бэкапа не был создан!")
        return

    random_bot = next(iter(bots_dict.values()), None)
    if not random_bot:
        logger.error("❌ Нет активных ботов для отправки бэкапа!")
        return

    for admin_id in ADMIN_IDS:
        try:
            await random_bot.send_document(
                chat_id=admin_id,
                document=types.FSInputFile(path),
                caption=f"📦 <b>SaaS Full Backup</b>\n📅 Дата: <code>{datetime.now().strftime('%d.%m.%Y')}</code>",
            )
            logger.info("✅ Бэкап отправлен супер-админу %s", admin_id)
        except Exception as exc:
            logger.error("❌ Ошибка отправки бэкапа админу %s: %s", admin_id, exc)

    if os.path.exists(path):
        os.remove(path)
        logger.debug("🗑️ Временный файл бэкапа удален с диска")


async def _notification_once(key: str, ttl: int = 86400) -> bool:
    """Protect scheduled Telegram notifications from duplicate sends."""
    try:
        from main import redis_client

        return bool(await redis_client.set(key, "1", ex=ttl, nx=True))
    except Exception as error:
        logger.warning("Не удалось проверить idempotency уведомления %s: %s", key, error)
        return True


async def _notification_forget(key: str) -> None:
    """Release an idempotency lock when delivery failed."""
    try:
        from main import redis_client

        await redis_client.delete(key)
    except Exception as error:
        logger.warning("Не удалось снять блокировку уведомления %s: %s", key, error)


def _subscription_reminder_flags(student, now_datetime: datetime) -> list[tuple[str, int]]:
    """Build reminder triggers for active subscriptions."""
    expire_date = getattr(student, "expire_date", None)
    balance = int(getattr(student, "balance_lessons", 0) or 0)
    flags: list[tuple[str, int]] = []

    if expire_date:
        expire_naive = expire_date.replace(tzinfo=None)
        days_left = (expire_naive.date() - now_datetime.date()).days
        if days_left in {3, 2, 1}:
            flags.append(("days", days_left))

    if balance and balance != 999 and balance <= 2:
        flags.append(("lessons", balance))

    return flags


def _format_work_schedule(club_name: str, work_schedule: dict) -> str:
    day_names = {"mon": "Пн", "tue": "Вт", "wed": "Ср", "thu": "Чт", "fri": "Пт", "sat": "Сб", "sun": "Вс"}
    lines = [f"🕒 <b>График работы</b>", f"🏟 <b>{escape(club_name)}</b>", ""]
    for key in ("mon", "tue", "wed", "thu", "fri", "sat", "sun"):
        row = work_schedule.get(key) or {}
        if row:
            open_at = escape(str(row.get("open", "—")))
            close_at = escape(str(row.get("close", "—")))
            note = escape(str(row.get("note", "")).strip())
            suffix = f" · {note}" if note else ""
            lines.append(f"{day_names[key]}: <b>{open_at}–{close_at}</b>{suffix}")
        else:
            lines.append(f"{day_names[key]}: <b>не задан</b>")
    lines.extend(["", "Проверьте график перед визитом."])
    return "\n".join(lines)


async def send_weekend_work_schedule():
    """Weekend reminder with club work hours for parents/clients."""
    now = reporting_periods()["now"]
    async with AsyncSessionLocal() as session:
        clubs = (await session.execute(select(Club).where(Club.subscription_expire_at >= now))).scalars().all()
        for club in clubs:
            settings = club.club_settings if isinstance(club.club_settings, dict) else {}
            work_schedule = settings.get("work_schedule", {})
            if not settings.get("features", {}).get("work_schedule_reminders", True):
                continue
            if not work_schedule or not club.bot_token:
                continue
            bot = bots_dict.get(club.bot_token)
            if not bot:
                continue
            recipients = set()
            parents_res = await session.execute(select(Student.parent_id).where(Student.club_id == club.id, Student.parent_id.isnot(None)))
            recipients.update(int(pid) for pid in parents_res.scalars().all() if pid)
            linked_res = await session.execute(
                select(StudentParent.parent_id).join(Student, StudentParent.student_id == Student.id).where(Student.club_id == club.id)
            )
            recipients.update(int(pid) for pid in linked_res.scalars().all() if pid)
            if club.owner_id:
                recipients.add(int(club.owner_id))
            if not recipients:
                continue
            text = _format_work_schedule(club.name or "Клуб", work_schedule)
            for chat_id in recipients:
                try:
                    await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")
                    await asyncio.sleep(0.03)
                except Exception as exc:
                    logger.warning("Не удалось отправить график работы club=%s chat=%s: %s", club.id, chat_id, exc)


def _format_work_schedule_notice(club_name: str, work_schedule: dict, days: list[str], intro: str) -> str:
    day_names = {"mon": "Пн", "tue": "Вт", "wed": "Ср", "thu": "Чт", "fri": "Пт", "sat": "Сб", "sun": "Вс"}
    lines = [intro, f"🏟 <b>{escape(club_name)}</b>", ""]
    for key in days:
        row = work_schedule.get(key) or {}
        if row:
            open_at = escape(str(row.get("open", "—")))
            close_at = escape(str(row.get("close", "—")))
            note = escape(str(row.get("note", "")).strip())
            suffix = f" · {note}" if note else ""
            lines.append(f"{day_names[key]}: <b>{open_at}–{close_at}</b>{suffix}")
        else:
            lines.append(f"{day_names[key]}: <b>не задан</b>")
    lines.extend(["", "Проверьте график перед визитом."])
    return "\n".join(lines)


def _format_stock_reminder(club_name: str, products: list[tuple[str, int]], *, bucket: str) -> str:
    intro = "Утреннее" if bucket == "am" else "Вечернее"
    lines = [
        f"📦 <b>{intro} напоминание по складу</b>",
        f"🏟 <b>{escape(club_name)}</b>",
        "",
        "Закупите товары, у которых остаток на уровне 3 и ниже:",
    ]
    for name, stock in products:
        lines.append(f"• {escape(name)} — <b>{stock}</b> шт.")
    lines.extend(["", "Проверьте склад и пополните остаток."])
    return "\n".join(lines)


async def send_stock_reminder_notice(bucket: str):
    now = reporting_periods()["now"]
    async with AsyncSessionLocal() as session:
        clubs = (await session.execute(select(Club).where(Club.subscription_expire_at >= now))).scalars().all()
        for club in clubs:
            settings = club.club_settings if isinstance(club.club_settings, dict) else {}
            if not settings.get("features", {}).get("stock_reminders", True):
                continue
            if not club.bot_token:
                continue
            bot = bots_dict.get(club.bot_token)
            if not bot:
                continue
            products = (
                await session.execute(
                    select(ClubProduct.name, ClubProduct.stock).where(
                        ClubProduct.club_id == club.id,
                        ClubProduct.stock <= 3,
                    ).order_by(ClubProduct.stock.asc(), ClubProduct.name.asc())
                )
            ).all()
            if not products:
                continue
            reminder_key = f"notify:stock:{club.id}:{bucket}:{reporting_periods()['local_now'].date().isoformat()}"
            if not await _notification_once(reminder_key, ttl=14 * 86400):
                continue
            text = _format_stock_reminder(club.name or "Клуб", [(str(name), int(stock)) for name, stock in products], bucket=bucket)
            try:
                await notify_stock_reminders(bot, club, session, text)
            except Exception as exc:
                await _notification_forget(reminder_key)
                logger.error("Не удалось отправить напоминание по складу club=%s: %s", club.id, exc)


def _format_advance_debt_notice(club_name: str, students: list[Student]) -> str:
    lines = [
        "🚨 <b>УТРЕННЕЕ ПРЕДУПРЕЖДЕНИЕ: посещения в долг</b>",
        f"🏟 <b>{escape(club_name)}</b>",
        "",
        "Перед открытием смены проверьте должников:",
    ]
    for student in students:
        expired = student.expire_date.strftime("%d.%m.%Y") if student.expire_date else "дата не указана"
        debt_days = max(0, int(student.advance_debt_days or 0))
        debt_lessons = max(0, int(student.advance_debt_lessons or 0))
        lines.append(
            f"• <b>{escape(student.name)}</b> — <b>{debt_lessons}</b> "
            f"посещ. в долг · долг <b>{debt_days} дн.</b> · абонемент истёк {expired}"
        )
    lines.extend([
        "",
        "⚠️ Новый абонемент сначала погасит этот долг. Учитывайте это при продаже.",
    ])
    return "\n".join(lines)


def advance_debt_reminder_cycle(first_visit_at: datetime | None, today) -> int | None:
    """Return the due three-day reminder cycle, or ``None`` if not due yet."""
    if not first_visit_at:
        return None
    value = first_visit_at
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    first_day = value.astimezone(MOSCOW_TZ).date()
    elapsed_days = (today - first_day).days
    cycle = elapsed_days // 3
    return cycle if cycle >= 1 else None


async def _active_advance_start(session, student) -> datetime | None:
    """Find the start of the active debt window, ignoring stale rows."""
    debt_lessons = max(0, int(student.advance_debt_lessons or 0))
    debt_window_size = max(1, debt_lessons)
    if not debt_lessons and not int(student.advance_debt_days or 0):
        return None
    rows = (await session.execute(
        select(VisitLog.visited_at).where(
            VisitLog.student_id == student.id,
            VisitLog.club_id == student.club_id,
            VisitLog.source == "advance",
        ).order_by(desc(VisitLog.visited_at)).limit(debt_window_size)
    )).scalars().all()
    return min((value for value in rows if value), default=None)


async def send_advance_debt_reminders() -> None:
    """Remind each debtor's parents every three days until settlement."""
    periods = reporting_periods()
    today = periods["local_now"].date()
    async with AsyncSessionLocal() as session:
        clubs = (await session.execute(
            select(Club).where(Club.subscription_expire_at >= periods["now"])
        )).scalars().all()
        for club in clubs:
            settings = club.club_settings if isinstance(club.club_settings, dict) else {}
            if not settings.get("features", {}).get("advance_debt_reminders", True):
                continue
            if not advance_config(settings)["enabled"] or not club.bot_token:
                continue
            bot = bots_dict.get(club.bot_token)
            if not bot:
                continue
            debtors = list((await session.execute(
                select(Student).where(
                    Student.club_id == club.id,
                    (Student.advance_debt_lessons > 0) | (Student.advance_debt_days > 0),
                ).order_by(Student.name.asc())
            )).scalars().all())
            for student in debtors:
                first_visit = await _active_advance_start(session, student)
                cycle = advance_debt_reminder_cycle(first_visit, today)
                if cycle is None:
                    continue
                text = (
                    f"⚠️ <b>Напоминание о долге за авансовые посещения</b>\n\n"
                    f"Атлет: <b>{escape(student.name)}</b>\n"
                    f"Текущий долг: <b>{int(student.advance_debt_lessons or 0)} посещ. / "
                    f"{int(student.advance_debt_days or 0)} дн.</b>\n\n"
                    "Долг будет погашен автоматически при покупке нового абонемента."
                )
                for parent_id in await get_student_parent_ids(student.id, session):
                    notification_key = f"notify:advance-debt-reminder:{club.id}:{student.id}:{cycle}:{parent_id}"
                    if not await _notification_once(notification_key, ttl=14 * 86400):
                        continue
                    try:
                        await bot.send_message(chat_id=int(parent_id), text=text, parse_mode="HTML")
                    except Exception as exc:
                        await _notification_forget(notification_key)
                        logger.warning(
                            "Не удалось отправить напоминание о долге club=%s student=%s chat=%s: %s",
                            club.id, student.id, parent_id, exc,
                        )


async def send_advance_debt_morning_notice() -> None:
    """Send the opening-shift warning to the owner, managers and cashiers."""
    periods = reporting_periods()
    today = periods["local_now"].date().isoformat()
    async with AsyncSessionLocal() as session:
        clubs = (await session.execute(select(Club).where(Club.subscription_expire_at >= periods["now"]))).scalars().all()
        for club in clubs:
            settings = club.club_settings if isinstance(club.club_settings, dict) else {}
            if not settings.get("features", {}).get("advance_debt_reminders", True):
                continue
            if not advance_config(settings)["enabled"] or not club.bot_token:
                continue
            bot = bots_dict.get(club.bot_token)
            if not bot:
                continue
            debtors = list((await session.execute(
                select(Student).where(
                    Student.club_id == club.id,
                    (Student.advance_debt_lessons > 0) | (Student.advance_debt_days > 0),
                ).order_by(Student.advance_debt_lessons.desc(), Student.name.asc())
            )).scalars().all())
            if not debtors:
                continue
            staff_ids = await session.execute(select(ClubStaff.telegram_id).where(
                ClubStaff.club_id == club.id,
                ClubStaff.is_active.is_(True),
                ClubStaff.role.in_(["manager", "cashier"]),
            ))
            recipients = {int(club.owner_id)} if club.owner_id else set()
            recipients.update(int(staff_id) for staff_id in staff_ids.scalars().all() if staff_id)
            text = _format_advance_debt_notice(club.name or "Клуб", debtors)
            for recipient_id in recipients:
                notification_key = f"notify:advance-debt:{club.id}:{today}:{recipient_id}"
                if not await _notification_once(notification_key, ttl=48 * 3600):
                    continue
                try:
                    await bot.send_message(chat_id=recipient_id, text=text, parse_mode="HTML")
                    await asyncio.sleep(0.03)
                except Exception as exc:
                    await _notification_forget(notification_key)
                    logger.warning("Не удалось отправить предупреждение о долгах club=%s chat=%s: %s", club.id, recipient_id, exc)


async def send_work_schedule_notice(mode: str):
    now = reporting_periods()["now"]
    async with AsyncSessionLocal() as session:
        clubs = (await session.execute(select(Club).where(Club.subscription_expire_at >= now))).scalars().all()
        for club in clubs:
            settings = club.club_settings if isinstance(club.club_settings, dict) else {}
            work_schedule = settings.get("work_schedule", {})
            if not settings.get("features", {}).get("work_schedule_reminders", True):
                continue
            if not work_schedule or not club.bot_token:
                continue
            bot = bots_dict.get(club.bot_token)
            if not bot:
                continue
            recipients = set()
            parents_res = await session.execute(select(Student.parent_id).where(Student.club_id == club.id, Student.parent_id.isnot(None)))
            recipients.update(int(pid) for pid in parents_res.scalars().all() if pid)
            linked_res = await session.execute(
                select(StudentParent.parent_id).join(Student, StudentParent.student_id == Student.id).where(Student.club_id == club.id)
            )
            recipients.update(int(pid) for pid in linked_res.scalars().all() if pid)
            if club.owner_id:
                recipients.add(int(club.owner_id))
            if not recipients:
                continue

            if mode == "sat":
                intro = "Наш клуб работает в субботу по следующему графику:"
                days = ["sat"]
            elif mode == "sun":
                intro = "Наш клуб работает в воскресенье по следующему графику:"
                days = ["sun"]
            else:
                intro = "Наш клуб работает по будням по следующему графику:"
                days = ["mon", "tue", "wed", "thu", "fri"]

            text = _format_work_schedule_notice(
                club.name or "Клуб",
                work_schedule,
                days,
                f"{intro}\n\nГрафик занятий можете посмотреть во вкладке «Расписание».",
            )
            for chat_id in recipients:
                notification_key = f"notify:work-schedule:{club.id}:{mode}:{now.date().isoformat()}:{chat_id}"
                if not await _notification_once(notification_key, ttl=8 * 86400):
                    continue
                try:
                    await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")
                    await asyncio.sleep(0.03)
                except Exception as exc:
                    await _notification_forget(notification_key)
                    logger.warning("Не удалось отправить график работы club=%s chat=%s: %s", club.id, chat_id, exc)


async def check_abon_mailing():
    """Рассылка уведомлений об истекающих абонементах."""
    async with AsyncSessionLocal() as session:
        data = await get_expire_students_grouped(session)

        logger.info("🚀 SaaS Рассылка: Найдено %s атлетов с истекающими абонементами.", len(data))

        for student, token in data:
            notification_key = None
            try:
                current_bot = bots_dict.get(token)
                if not current_bot:
                    logger.warning("⚠️ Бот с токеном ...%s не найден в bots_dict", token[-8:])
                    continue

                club_res = await session.execute(select(Club).where(Club.bot_token == token))
                club = club_res.scalar_one_or_none()
                club_settings = club.club_settings if club else {}

                parent_ids = await get_student_parent_ids(student.id, session)
                if not parent_ids:
                    logger.error(f"❌ Родители для Student ID {student.id} не найдены в базе данных.")
                    continue

                reminder_flags = _subscription_reminder_flags(student, reporting_periods()["now"])
                if not reminder_flags:
                    continue

                now = reporting_periods()["now"]
                today = reporting_periods()["local_now"].date()
                expire_str = student.expire_date.strftime("%d.%m.%Y") if student.expire_date else None
                reminder_codes = "-".join(f"{kind}{value}" for kind, value in reminder_flags)
                notification_key = f"notify:expire:{student.club_id}:{student.id}:{today.isoformat()}:{reminder_codes}"
                lines = [
                    "⚠️ <b>Внимание!</b>",
                    "",
                    f"У атлета <b>{escape(student.name)}</b> скоро закончится абонемент.",
                ]
                if expire_str:
                    lines.append(f"Дата окончания: <code>{expire_str}</code>")
                days_left = [value for kind, value in reminder_flags if kind == "days"]
                if days_left:
                    lines.append(f"Осталось по дате: <b>{min(days_left)} дн.</b>")
                lessons_left = [value for kind, value in reminder_flags if kind == "lessons"]
                if lessons_left:
                    lines.append(f"Осталось занятий: <b>{min(lessons_left)}</b>")
                lines.extend(["", "Не забудьте продлить его в меню! 🥊"])
                text = "\n".join(lines)

                if not await _notification_once(notification_key, ttl=7 * 86400):
                    continue
                for parent_id in parent_ids:
                    parent_user = await session.scalar(select(User).where(User.user_id == parent_id))
                    if not parent_user:
                        logger.warning(f"⚠️ Родитель {parent_id} для Student ID {student.id} отсутствует в users")
                        continue
                    reply_markup = get_profile_keyboard(
                        user=parent_user,
                        club_id=student.club_id,
                        club_settings=club_settings,
                        is_authorized=True,
                        profile_mode="staff" if await is_staff_or_owner(session, club, parent_user.user_id) else "client",
                    )
                    await current_bot.send_message(chat_id=parent_id, text=text, parse_mode="HTML", reply_markup=reply_markup)
                    logger.info(f"✅ [Клуб {student.club_id}] Отправлено родителю {parent_id}")
                    await asyncio.sleep(0.05)

            except Exception as exc:
                if notification_key:
                    await _notification_forget(notification_key)
                logger.error(f"❌ Ошибка отправки (Student ID {student.id}): {exc}")


async def send_onboarding_reminders():
    """Поддерживает клиента после покупки абонемента: день покупки, 3-й и 7-й день."""
    periods = reporting_periods()
    now = periods["now"]
    today = periods["local_now"].date()
    async with AsyncSessionLocal() as session:
        payments = (await session.execute(
            select(PaymentOrder).where(
                PaymentOrder.status == "CONFIRMED",
                PaymentOrder.created_at >= now - timedelta(days=8),
                PaymentOrder.created_at <= now,
            )
        )).scalars().all()
        for payment in payments:
            student = await session.get(Student, payment.student_id)
            if not student or not student.club_id:
                continue
            club = await session.get(Club, student.club_id)
            bot = bots_dict.get(club.bot_token) if club else None
            if not club or not bot or not club.subscription_expire_at:
                continue
            if not (club.club_settings or {}).get("features", {}).get("onboarding_reminders", True):
                continue
            parent_ids = await get_student_parent_ids(student.id, session)
            if not parent_ids:
                continue
            paid_at = payment.created_at.replace(tzinfo=None)
            days_since = max(0, (now - paid_at).days)
            milestone = 0 if days_since < 1 else (3 if days_since < 7 else 7)
            key = f"notify:onboarding:{club.id}:{student.id}:{payment.id}:{milestone}"
            if not await _notification_once(key, ttl=14 * 86400):
                continue
            if milestone == 0:
                text = (
                    f"✅ <b>Абонемент активирован</b>\n\n"
                    f"Атлет: <b>{escape(student.name)}</b>\n"
                    "Первое посещение лучше запланировать заранее — так проще войти в ритм."
                )
            elif milestone == 3:
                text = (
                    f"🥊 <b>Как проходит первая неделя?</b>\n\n"
                    f"Мы ждём <b>{escape(student.name)}</b> на тренировке. Если не получается подобрать время, "
                    "откройте расписание или напишите администратору."
                )
            else:
                text = (
                    f"💪 <b>Пора закрепить ритм тренировок</b>\n\n"
                    f"Уже прошла неделя с покупки абонемента для <b>{escape(student.name)}</b>. "
                    "Выберите ближайшее удобное занятие и продолжайте без длинных перерывов."
                )
            markup = types.InlineKeyboardMarkup(inline_keyboard=[[
                types.InlineKeyboardButton(text="📅 Выбрать тренировку", callback_data="choose_section"),
            ]])
            try:
                for parent_id in parent_ids:
                    await bot.send_message(parent_id, text, reply_markup=markup, parse_mode="HTML")
                audit_event(
                    "retention_notification_sent",
                    club_id=club.id,
                    action="send",
                    object_type="student",
                    object_id=student.id,
                    location="scheduler/onboarding",
                    method=f"day_{milestone}",
                    recipient_count=len(parent_ids),
                )
            except Exception as exc:
                await _notification_forget(key)
                logger.warning("Не удалось отправить onboarding club=%s student=%s: %s", club.id, student.id, exc)


async def send_daily_report_to_admins():
    """Рассылка вечерних бизнес-отчетов владельцам клубов."""
    periods = reporting_periods()
    now = periods["now"]
    start_of_today = periods["today"]
    start_of_yesterday = periods["yesterday"]

    async with AsyncSessionLocal() as session:
        result = await session.execute(select(Club).where(Club.subscription_expire_at >= now))
        clubs = result.scalars().all()

    for club in clubs:
        notification_key = None
        try:
            settings = club.club_settings if isinstance(club.club_settings, dict) else {}
            if not settings.get("features", {}).get("daily_reports", True):
                continue
            bot = bots_dict.get(club.bot_token)
            if not bot or not club.owner_id:
                continue
            notification_key = f"notify:daily-report:{club.id}:{periods['local_now'].date().isoformat()}"
            if not await _notification_once(notification_key, ttl=48 * 3600):
                continue

            async with AsyncSessionLocal() as session:
                visits, active_passes = await get_daily_stats(club_id=club.id, session=session)
                student_res = await session.execute(select(Student).where(Student.club_id == club.id))
                students = list(student_res.scalars().all())
                new_registrations = sum(
                    1 for student in students
                    if moscow_calendar_date(getattr(student, "created_at", None)) == periods["local_now"].date()
                )
                visit_log_res = await session.execute(
                    select(VisitLog).where(
                        VisitLog.club_id == club.id,
                        VisitLog.visited_at >= start_of_today,
                    )
                )
                visit_logs = list(visit_log_res.scalars().all())
                all_visit_log_res = await session.execute(
                    select(VisitLog).where(VisitLog.club_id == club.id)
                )
                all_visit_logs = list(all_visit_log_res.scalars().all())
                today_pay_res = await session.execute(
                    select(PaymentOrder).where(
                        PaymentOrder.club_id == club.id,
                        PaymentOrder.status == "CONFIRMED",
                        PaymentOrder.created_at >= start_of_today,
                    )
                )
                today_cart_res = await session.execute(
                    select(CartOrder).where(
                        CartOrder.club_id == club.id,
                        CartOrder.status == "CONFIRMED",
                        CartOrder.created_at >= start_of_today,
                    )
                )
                today_cash_res = await session.execute(
                    select(CashEntry).where(
                        CashEntry.club_id == club.id,
                        CashEntry.entry_type == "income",
                        CashEntry.created_at >= start_of_today,
                    )
                )
                today_payments = list(today_pay_res.scalars().all()) + list(today_cart_res.scalars().all()) + list(today_cash_res.scalars().all())
                yesterday_pay_res = await session.execute(
                    select(PaymentOrder).where(
                        PaymentOrder.club_id == club.id,
                        PaymentOrder.status == "CONFIRMED",
                        PaymentOrder.created_at >= start_of_yesterday,
                        PaymentOrder.created_at < start_of_today,
                    )
                )
                yesterday_cart_res = await session.execute(
                    select(CartOrder).where(
                        CartOrder.club_id == club.id,
                        CartOrder.status == "CONFIRMED",
                        CartOrder.created_at >= start_of_yesterday,
                        CartOrder.created_at < start_of_today,
                    )
                )
                yesterday_cash_res = await session.execute(
                    select(CashEntry).where(
                        CashEntry.club_id == club.id,
                        CashEntry.entry_type == "income",
                        CashEntry.created_at >= start_of_yesterday,
                        CashEntry.created_at < start_of_today,
                    )
                )
                yesterday_payments = list(yesterday_pay_res.scalars().all()) + list(yesterday_cart_res.scalars().all()) + list(yesterday_cash_res.scalars().all())
                cash_entries_res = await session.execute(select(CashEntry).where(CashEntry.club_id == club.id, CashEntry.entry_type == "expense", CashEntry.created_at >= start_of_today))
                today_cash_expenses = list(cash_entries_res.scalars().all())
                staff_res = await session.execute(
                    select(ClubStaff.telegram_id).where(
                        ClubStaff.club_id == club.id,
                        ClubStaff.is_active.is_(True),
                        ClubStaff.role.in_(["manager", "cashier"]),
                    )
                )
                report_recipients = {int(club.owner_id)} | {
                    int(staff_id) for staff_id in staff_res.scalars().all() if staff_id
                }

            biz_metrics = calculate_daily_business_report(students, today_payments, yesterday_payments, visit_logs=visit_logs)
            # В статистике потеряшки считаются по всей истории VisitLog,
            # поэтому автоматический отчёт должен использовать тот же источник.
            admin_metrics = calculate_admin_dashboard(students, visit_logs=all_visit_logs)

            expired_count = len(admin_metrics.get("expired_students", [])) if not admin_metrics.get("empty") else 0
            sleeping_count = len(admin_metrics.get("sleeping_students", [])) if not admin_metrics.get("empty") else 0
            config_disciplines = (club.club_settings or {}).get("disciplines", {})
            top_disc_key = biz_metrics["top_discipline"].lower()
            human_discipline_name = config_disciplines.get(top_disc_key, {}).get("name", biz_metrics["top_discipline"])

            report_text = (
                f"📊 <b>ГЛУБОКИЙ БИЗНЕС-ОТЧЕТ: {club.name}</b>\n"
                f"📅 Дата: <code>{now.strftime('%d.%m.%Y')}</code>\n\n"
                f"💰 <b>Касса сегодня:</b> <code>{biz_metrics['revenue_today']} ₽</code>\n"
                f"📉 <b>Расходы кассы:</b> <code>{sum((e.amount_kopecks or 0) for e in today_cash_expenses) / 100:.2f} ₽</code>\n"
                f"⚖️ <b>Динамика ко вчера:</b> <code>{biz_metrics['revenue_diff_text']}</code>\n"
                f"🥋 <b>Всего атлетов в базе:</b> <code>{biz_metrics['total_athletes']}</code>\n"
                f"🆕 <b>Новые регистрации сегодня:</b> <code>{new_registrations}</code>\n"
                f"👥 <b>Родителей с привязкой:</b> <code>{biz_metrics['total_parents']}</code>\n\n"
                f"📈 <b>ОПЕРАТИВНЫЙ АНАЛИЗ ЗА ДЕНЬ:</b>\n"
                f"🚶‍♂️ Посещений зала: <code>{visits}</code>\n"
                f"⚡️ Пиковые часы сегодня: <code>{biz_metrics['peak_hours']}</code>\n"
                f"🥋 Главное направление: <code>{human_discipline_name}</code>\n"
                f"💎 Действующих абонементов: <code>{active_passes}</code>\n\n"
                f"🚨 <b>МЕНЕДЖМЕНТ (Проверить админа):</b>\n"
                f"❌ Закончился баланс: <code>{expired_count} чел.</code> (ждут звонка)\n"
                f"💤 Потеряшки (нет визитов более 14 дней): <code>{sleeping_count} чел.</code>\n"
            )

            for recipient_id in report_recipients:
                await bot.send_message(recipient_id, report_text, parse_mode="HTML")
                await asyncio.sleep(0.05)
            logger.info("🔥 Комплексный ИИ-отчет для клуба %s отправлен владельцу и сотрудникам: %s", club.id, report_recipients)

        except Exception as exc:
            if notification_key:
                await _notification_forget(notification_key)
            logger.error("❌ Ошибка отправки вечернего отчета клубу %s: %s", club.id, exc)


async def saas_daily_morning_check():
    """Ежедневная фоновая проверка: Дни рождения и Прогульщики (10 дней без посещений)."""
    logger.info("📊 Запуск фонового анализа базы атлетов...")
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(Student))
        students = result.scalars().all()
        visit_result = await session.execute(select(VisitLog).where(VisitLog.club_id.in_({student.club_id for student in students}))) if students else None
        latest_visits = {}
        if visit_result:
            for visit in visit_result.scalars().all():
                # Повторный проход внутри уже открытой сессии не является
                # новым посещением и не должен сдвигать retention-таймер.
                if str(getattr(visit, "source", "") or "").strip().lower() == "repeat":
                    continue
                if visit.visited_at and (visit.student_id not in latest_visits or visit.visited_at > latest_visits[visit.student_id]):
                    latest_visits[visit.student_id] = visit.visited_at

        periods = reporting_periods()
        now_datetime = periods["now"]
        today = periods["local_now"].date()

        missing_birthdays = {}
        missing_subscriptions = {}
        for student in students:
            parent_ids = await get_student_parent_ids(student.id, session)
            if not parent_ids:
                continue
            if not student.birthday:
                for parent_id in parent_ids:
                    key = (student.club_id, parent_id)
                    missing_birthdays.setdefault(key, []).append(student.name)
            has_subscription = is_subscription_active(student, now_datetime)
            if not has_subscription:
                for parent_id in parent_ids:
                    key = (student.club_id, parent_id)
                    missing_subscriptions.setdefault(key, []).append(student.name)

        missing_club_ids = {club_id for club_id, _ in missing_birthdays} | {club_id for club_id, _ in missing_subscriptions}
        clubs_result = await session.execute(select(Club).where(Club.id.in_(missing_club_ids))) if missing_club_ids else None
        clubs_by_id = {club.id: club for club in clubs_result.scalars().all()} if clubs_result else {}

        for (club_id, parent_id), names in missing_birthdays.items():
            club = clubs_by_id.get(club_id)
            if not club or not club.subscription_expire_at or club.subscription_expire_at < now_datetime or club.bot_token not in bots_dict:
                continue
            settings = club.club_settings if isinstance(club.club_settings, dict) else {}
            notification_key = f"notify:birthday-missing:{club_id}:{parent_id}:{today.isoformat()}"
            try:
                if not settings.get("features", {}).get("birthday_missing_reminders", True):
                    continue
                if not await _notification_once(notification_key):
                    continue
                await bots_dict[club.bot_token].send_message(
                    chat_id=parent_id,
                    text=(
                        f"🎂 <b>Заполните даты рождения атлетов</b>\n\n"
                        f"В профиле клуба <b>{escape(club.name)}</b> не указана дата рождения: "
                        f"<b>{escape(', '.join(names))}</b>.\n"
                        "Это нужно для корректного возраста, тарифов и статистики."
                    ),
                    reply_markup=types.InlineKeyboardMarkup(inline_keyboard=[[
                        types.InlineKeyboardButton(text="Указать дату рождения", callback_data="edit_birthday")
                    ]]),
                    parse_mode="HTML",
                )
            except Exception as reminder_error:
                await _notification_forget(notification_key)
                logger.error("Не удалось отправить напоминание о ДР родителю %s: %s", parent_id, reminder_error)

        missing_by_club = {}
        for (club_id, _parent_id), names in missing_birthdays.items():
            missing_by_club.setdefault(club_id, set()).update(names)
        for club_id, names in missing_by_club.items():
            club = clubs_by_id.get(club_id)
            bot = bots_dict.get(club.bot_token) if club else None
            if not club or not club.owner_id or not bot:
                continue
            settings = club.club_settings if isinstance(club.club_settings, dict) else {}
            if not settings.get("features", {}).get("birthday_missing_reminders", True):
                continue
            notification_key = f"notify:birthday-missing-admin:{club_id}:{today.isoformat()}"
            if not await _notification_once(notification_key):
                continue
            try:
                await bot.send_message(
                    club.owner_id,
                    f"🎂 <b>Не указана дата рождения</b>\n\nУ {len(names)} атлетов клуба «{escape(club.name)}» не заполнена дата рождения:\n<b>{escape(', '.join(sorted(names)))}</b>.",
                    parse_mode="HTML",
                )
                audit_event(
                    "retention_notification_sent",
                    club_id=club.id,
                    action="send",
                    object_type="student_group",
                    location="scheduler/missing-birthday-admin",
                    method="daily",
                    recipient_count=1,
                )
            except Exception:
                await _notification_forget(notification_key)

        for (club_id, parent_id), names in missing_subscriptions.items():
            club = clubs_by_id.get(club_id)
            if not club or not club.subscription_expire_at or club.subscription_expire_at < now_datetime or club.bot_token not in bots_dict:
                continue
            settings = club.club_settings if isinstance(club.club_settings, dict) else {}
            week_key = (today - timedelta(days=today.weekday())).isoformat()
            notification_key = f"notify:no-subscription:{club_id}:{parent_id}:{week_key}"
            try:
                if not settings.get("features", {}).get("subscription_expiry_reminders", True):
                    continue
                if not await _notification_once(notification_key):
                    continue
                await bots_dict[club.bot_token].send_message(
                    chat_id=parent_id,
                    text=(
                        f"💳 <b>Пора возвращаться на тренировку</b>\n\n"
                        f"У атлета(ов) <b>{escape(', '.join(names))}</b> в клубе "
                        f"<b>{escape(club.name)}</b> сейчас нет активного абонемента.\n"
                        "Мы скучаем и будем рады видеть вас снова. Выберите новый тариф, чтобы продолжить тренировки."
                    ),
                    reply_markup=types.InlineKeyboardMarkup(inline_keyboard=[[
                        types.InlineKeyboardButton(text="💳 Выбрать абонемент", callback_data="choose_section")
                    ]]),
                    parse_mode="HTML",
                )
            except Exception as subscription_error:
                await _notification_forget(notification_key)
                logger.error("Не удалось отправить напоминание об абонементе родителю %s: %s", parent_id, subscription_error)

        for student in students:
            club_result = await session.execute(select(Club).where(Club.id == student.club_id))
            club = club_result.scalar_one_or_none()
            if not club or not club.subscription_expire_at or club.subscription_expire_at < now_datetime or club.bot_token not in bots_dict:
                continue
            bot = bots_dict[club.bot_token]
            settings = club.club_settings if isinstance(club.club_settings, dict) else {}

            parent_ids = await get_student_parent_ids(student.id, session)
            if not parent_ids:
                continue

            if hasattr(student, "birthday") and student.birthday:
                if student.birthday.month == today.month and student.birthday.day == today.day:
                    try:
                        birthday_key = f"notify:birthday:{student.club_id}:{student.id}:{today.year}"
                        if settings.get("features", {}).get("birthday_greetings", True) and await _notification_once(birthday_key, ttl=370 * 86400):
                            for parent_id in parent_ids:
                                await bot.send_message(
                                chat_id=parent_id,
                                text=(
                                    f"🎂 Клуб <b>{escape(club.name)}</b> поздравляет атлета <b>{escape(student.name)}</b> "
                                    f"с Днём Рождения! 🎉\n"
                                    f"Желаем новых спортивных побед и крепкого здоровья!"
                                ),
                                parse_mode="HTML",
                            )
                                logger.info(f"🎉 Поздравление с ДР отправлено атлету {student.name} (Родитель: {parent_id})")
                    except Exception as e:
                        await _notification_forget(birthday_key)
                        logger.error(f"Не удалось отправить ДР сообщение атлету {student.id}: {e}")

            last_visit_value = latest_visits.get(student.id, student.last_visit)
            if last_visit_value and not student.is_frozen:
                last_visit = last_visit_value.replace(tzinfo=None)
                days_absent = max(0, (now_datetime - last_visit).days)
                absence_threshold = max((value for value in (5, 10, 15, 20) if days_absent >= value), default=0)
                # Совместимость с историческим контрактом: прежний порог был days_absent >= 10.
                if absence_threshold:
                    try:
                        # Первые напоминания идут на 5/10/15-й день, затем
                        # повторяются раз в неделю, пока клиент не вернулся.
                        absence_cycle = absence_threshold
                        if absence_threshold >= 20:
                            absence_cycle = 20 + ((days_absent - 20) // 7) * 7
                        notice_key = f"notify:absent:{student.club_id}:{student.id}:{last_visit.date().isoformat()}:{absence_cycle}"
                        notice_days = absence_cycle
                        if not settings.get("features", {}).get("absence_reminders", True):
                            continue
                        if not await _notification_once(notice_key, ttl=45 * 86400):
                            continue
                        for parent_id in parent_ids:
                            await bot.send_message(
                            chat_id=parent_id,
                            text=(
                                f"👋 <b>Мы скучаем по вам</b>\n\n"
                                f"Атлет <b>{escape(student.name)}</b> не был на тренировке уже "
                                f"<b>{notice_days} дней</b>. Уверены, вы просто заняты — возвращайтесь, "
                                "мы поможем подобрать удобное занятие. 💪"
                            ),
                            parse_mode="HTML",
                        )
                            audit_event("retention_notification_sent", club_id=student.club_id, action="send", object_type="student", object_id=student.id, location="scheduler/absence", method=f"day_{notice_days}", recipient_count=1)
                            logger.info(f"📢 Напоминание «Мы скучаем» ({notice_days} дней) отправлено для {student.name} родителю {parent_id}")
                    except Exception as e:
                        await _notification_forget(notice_key)
                        logger.error("Не удалось отправить уведомление прогульщику: %s", e)






