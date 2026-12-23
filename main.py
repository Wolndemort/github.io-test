import asyncio
from html import escape
import os
import uuid
import time as time_module

from starlette.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from services.analytics import calculate_daily_business_report, calculate_admin_dashboard, reporting_periods, is_subscription_active
from datetime import timedelta, time, timezone
from zoneinfo import ZoneInfo
import logging as logging
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from database.db import Subscription, PaymentOrder, User
import sys
try:
    import sentry_sdk
except ImportError:  # optional locally; requirements installs it in production
    sentry_sdk = None
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
from contextlib import asynccontextmanager
from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse
from datetime import datetime
from aiogram import Dispatcher, types
from aiogram.exceptions import TelegramBadRequest
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI
from loguru import logger
from sqlalchemy import select
from admin_module.sqladmin import setup_admin
from config import ADMIN_IDS, BASE_URL
from database.db import init_db, engine, AsyncSessionLocal, Club, Student, CartOrder, VisitLog, get_student_parent_ids
from handlers import start, user_option, buttons, payments, admin_option, super_admin_handlers,official_payment,\
    super_admin_payment
from handlers.surveys import router as surveys_router
from handlers.buttons import get_profile_keyboard
from services.bot_registry import bots_dict, register_existing_bots, close_all_bots
from services.scheduler_jobs import saas_daily_morning_check, check_abon_mailing, send_onboarding_reminders, send_daily_report_to_admins, send_backup_to_admin, send_work_schedule_notice, send_stock_reminder_notice, send_advance_debt_morning_notice, send_advance_debt_reminders, expire_student_freezes, send_discount_reminders
from services.surveys import send_scheduled_surveys
from services.scheduler_jobs import send_club_subscription_expiry_reminders
from admin_module.utils import get_club_id_from_host
from services.saas_billing import process_saas_auto_renewals
from services.motivation_engine import motivation_accrual_job
from middlewares.db_saas_midleware import ClubMiddleware
from middlewares.main_middleware import DbSessionMiddleware
from admin_module.api import router
from admin_module.admin_pages import router as admin_pages_router
from admin_module.webapp_views import router as webapp_views_router
from redis.asyncio import Redis
from aiogram.fsm.storage.redis import RedisStorage

logger.remove()
logger.add(sys.stderr, level='INFO')
logger.add('logs/bot_log.log', rotation='1 MB', retention='10 days', compression="zip", enqueue=True)
logger = logging.getLogger("uvicorn.error")


class _SensitiveAccessLogFilter(logging.Filter):
    """Remove Telegram initData and credentials from uvicorn access logs."""

    _sensitive = {"init_data", "token", "api_key", "x-api-key"}

    def filter(self, record):
        args = getattr(record, "args", ())
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            parts = urlsplit(args[2])
            if parts.query:
                clean_query = urlencode(
                    [(key, "[REDACTED]" if key.casefold() in self._sensitive else value)
                    for key, value in parse_qsl(parts.query, keep_blank_values=True)
                    ]
                )
                updated = list(args)
                updated[2] = urlunsplit((parts.scheme, parts.netloc, parts.path, clean_query, parts.fragment))
                record.args = tuple(updated)
        return True


def _install_sensitive_access_log_filter():
    access_logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(item, _SensitiveAccessLogFilter) for item in access_logger.filters):
        access_logger.addFilter(_SensitiveAccessLogFilter())


_install_sensitive_access_log_filter()


def _scrub_sentry_event(event, hint):
    """Do not send Telegram initData or credentials to Sentry."""
    request = event.get("request")
    if isinstance(request, dict):
        if request.get("url"):
            request["url"] = str(request["url"]).split("?", 1)[0]
        request.pop("query_string", None)
        headers = request.get("headers")
        if isinstance(headers, dict):
            for name in list(headers):
                if str(name).lower() in {"authorization", "cookie", "x-api-key"}:
                    headers[name] = "[Filtered]"
    return event


SENTRY_DSN = os.getenv("SENTRY_DSN")
if SENTRY_DSN and sentry_sdk is not None:
    sentry_sdk.init(
        dsn=SENTRY_DSN,
        environment=os.getenv("SENTRY_ENVIRONMENT", "production"),
        release=os.getenv("SENTRY_RELEASE"),
        traces_sample_rate=float(os.getenv("SENTRY_TRACES_SAMPLE_RATE", "0.0")),
        before_send=_scrub_sentry_event,
    )


# Инициализация Redis и FSM
redis_client = Redis(host='redis', port=6379, db=0)
storage = RedisStorage(redis=redis_client)
BASE_URL = "https://speedycrm.ru"


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Uvicorn may install its handlers after module import; install again at
    # startup so init_data can never appear in production access logs.
    _install_sensitive_access_log_filter()
    # --- ЭТО БЫВШИЙ STARTUP ---
    logger.info("🚀 Инициализация системы SaaS Webhooks...")
    await init_db()

    # 1. Загружаем все активные клубы из БД
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(Club).where(Club.bot_token.is_not(None))
        )
        active_clubs = result.scalars().all()

    # 2. Создаем экземпляры ботов
    await register_existing_bots(active_clubs, BASE_URL)

    # 3. Настройка диспетчера aiogram
    dp.message.outer_middleware(DbSessionMiddleware(session_pool=AsyncSessionLocal))
    dp.callback_query.outer_middleware(DbSessionMiddleware(session_pool=AsyncSessionLocal))
    dp.message.outer_middleware(ClubMiddleware(redis=redis_client))
    dp.callback_query.outer_middleware(ClubMiddleware(redis=redis_client))

    # Подключаем роутеры
    dp.include_router(super_admin_handlers.router)
    dp.include_router(start.router)
    dp.include_router(admin_option.router)
    dp.include_router(payments.router)
    dp.include_router(official_payment.router)
    dp.include_router(user_option.router)
    dp.include_router(buttons.router)
    dp.include_router(super_admin_payment.router)
    dp.include_router(surveys_router)

    # 4. Фоновые SaaS-задачи (APScheduler)
    scheduler = AsyncIOScheduler(timezone=ZoneInfo("Europe/Moscow"))

    # Утренний блок (10:00) — Проверка ДР, прогульщиков и рассылка по абонементам
    scheduler.add_job(saas_daily_morning_check, 'cron', hour=10, minute=0, id="daily_morning_notifications", replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=3600)
    scheduler.add_job(send_advance_debt_morning_notice, 'cron', hour=8, minute=30, id="advance_debt_morning_warning", replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=3600)
    scheduler.add_job(send_advance_debt_reminders, 'cron', hour=9, minute=0, id="advance_debt_three_day_reminders", replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=3600)
    # Вторую массовую рассылку запускаем после напоминаний о датах рождения.
    scheduler.add_job(check_abon_mailing, 'cron', hour=10, minute=5, id="expiring_pass_notifications", replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=3600)
    scheduler.add_job(send_onboarding_reminders, 'cron', hour=10, minute=10, id="onboarding_retention_notifications", replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=3600)
    scheduler.add_job(motivation_accrual_job, 'interval', minutes=1, id="motivation_accruals", replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=300)

    # Вечерний блок (22:00) — Отчет по посещениям и абонементам для владельцев клубов
    scheduler.add_job(send_daily_report_to_admins, 'cron', hour=22, minute=0, id="daily_admin_report", replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=3600)
    scheduler.add_job(send_work_schedule_notice, 'cron', day_of_week='sat', hour=11, minute=0, args=['sat'], id="work_schedule_sat", replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=3600)
    scheduler.add_job(send_work_schedule_notice, 'cron', day_of_week='sun', hour=11, minute=0, args=['sun'], id="work_schedule_sun", replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=3600)
    scheduler.add_job(send_work_schedule_notice, 'cron', day_of_week='mon', hour=11, minute=0, args=['mon'], id="work_schedule_mon", replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=3600)
    scheduler.add_job(send_stock_reminder_notice, 'cron', hour=10, minute=0, args=['am'], id="stock_reminder_am", replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=3600)
    scheduler.add_job(send_stock_reminder_notice, 'cron', hour=18, minute=0, args=['pm'], id="stock_reminder_pm", replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=3600)
    scheduler.add_job(send_discount_reminders, 'cron', hour=10, minute=15, id="discount_reminders", replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=3600)
    scheduler.add_job(send_scheduled_surveys, 'cron', hour=10, minute=25, id="survey_scheduler", replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=3600)
    scheduler.add_job(send_club_subscription_expiry_reminders, 'cron', hour=10, minute=20, id="club_saas_expiry_reminders", replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=3600)
    # Ночной блок (01:00) — Автоматические списания по подпискам ЮKassa
    # Пока оставляем закомментированным, как ты и хотел!
    # Как закончишь тесты в ЛК ЮKassa — просто убери решетку (#) в начале строки.
    #scheduler.add_job(saas_recurrent_payments_job, 'cron', hour=3, minute=0, args=[AsyncSessionLocal])
    scheduler.add_job(auto_close_sessions_job, 'interval', minutes=1, id="auto_close_sessions", replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=60)
    scheduler.add_job(expire_student_freezes, 'interval', minutes=5, id="expire_student_freezes", replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=300)
    scheduler.add_job(process_saas_auto_renewals, 'interval', hours=1, id="saas_auto_renewals", replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=300)
    # Ночной блок (23:00) — Полный бэкап всей базы данных тебе в личку
    scheduler.add_job(send_backup_to_admin, 'cron', hour=23, minute=0, id="daily_database_backup", replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=3600)
    scheduler.start()
    logger.info(f"🔥 Все фоновые SaaS-задачи (ДР, Масс-майлинг, Отчеты, Бэкапы) успешно запущены!")
    app.state.bots_dict = bots_dict
    yield # <--- МАГИЧЕСКАЯ СТРОКА: Здесь FastAPI запускается и ждет запросы

    # --- ЭТО БЫВШИЙ SHUTDOWN (сработает при выключении сервера) ---
    scheduler.shutdown(wait=False)
    logger.info("Планировщик фоновых задач остановлен")
    logger.info("🛑 Закрытие сессий ботов...")
    await close_all_bots()

# Инициализация FastAPI
app = FastAPI(title="SpeedyCRM SaaS API", lifespan=lifespan)
app.state.redis_client = redis_client
app.add_middleware(SessionMiddleware, secret_key=os.getenv("SECRET_KEY", ""), https_only=os.getenv("COOKIE_SECURE", "1") == "1")
app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=["*"])
app.mount("/static", StaticFiles(directory="static"), name="static")


@app.get("/", include_in_schema=False)
async def web_root():
    """Browser entry point for the staff/client Web cabinet."""
    return RedirectResponse(url="/staff", status_code=307)


@app.get("/staff", include_in_schema=False)
async def staff_entry(request: Request):
    """Open the Telegram cabinet; the legacy /admin shell is blank in WebView."""
    params = dict(parse_qsl(str(request.url.query), keep_blank_values=True))
    club_id = params.get("club_id") or get_club_id_from_host(request)
    if club_id:
        params["club_id"] = str(club_id)
    query = urlencode(params)
    return RedirectResponse(
        url=f"/webapp/client-cabinet?{query}" if query else "/webapp/client-cabinet",
        status_code=307,
    )


app.include_router(router)
app.include_router(webapp_views_router)
app.include_router(admin_pages_router)
setup_admin(app, engine)

dp = Dispatcher(storage=storage)


@app.middleware("http")
async def request_monitoring_middleware(request: Request, call_next):
    started = time_module.perf_counter()
    try:
        response = await call_next(request)
    except Exception as exc:
        logger.exception(
            "Unhandled error in request path=%s method=%s",
            request.url.path,
            request.method,
        )
        raise
    duration_ms = (time_module.perf_counter() - started) * 1000
    logger.info(
        "HTTP %s %s -> %s (%.1f ms)",
        request.method,
        request.url.path,
        getattr(response, "status_code", 500),
        duration_ms,
    )
    return response


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception(
        "Unhandled exception path=%s method=%s",
        request.url.path,
        request.method,
    )
    return JSONResponse(
    {
        "status": "error",
        "detail": "Internal server error",
    },
        status_code=500,
    )


@app.get("/health")
async def healthcheck():
    return {
        "status": "ok",
        "service": "SpeedyCRM SaaS API",
        "bots_active": len(bots_dict),
        "time_utc": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/ready")
async def readinesscheck():
    try:
        async with AsyncSessionLocal() as session:
            await session.execute(select(Club.id).limit(1))
        db_status = "ok"
    except Exception as exc:
        db_status = f"error: {type(exc).__name__}"

    payload = {
        "status": "ok" if db_status == "ok" else "degraded",
        "db": db_status,
        "bots_active": len(bots_dict),
        "redis": "ok" if redis_client else "unknown",
    }
    if db_status != "ok":
        return JSONResponse(payload, status_code=503)
    return payload


@app.on_event("shutdown")
async def shutdown_event():
    logger.info("🛑 Закрытие сессий ботов...")
    for bot in bots_dict.values():
        await bot.session.close()


# 5. Главный Эндпоинт, куда Nginx будет присылать вебхуки от Telegram
@app.post("/webhook/bot/{token}")
async def handle_telegram_webhook(token: str, request: Request):
    if token not in bots_dict:
        logger.warning(f"⚠️ Попытка вызова вебхука неизвестным токеном: {token[:15]}...")
        return {"status": "unauthorized"}

    bot = bots_dict[token]
    update_data = await request.json()
    update = types.Update(**update_data)

    # Прокидываем апдейт напрямую в диспетчер aiogram
    try:
        await dp.feed_update(bot, update)
    except TelegramBadRequest as exc:
        # Telegram may deliver a click from an old inline message after the
        # callback query's short response window has expired.  This is not a
        # bot outage; acknowledge the webhook instead of returning HTTP 500.
        if "query is too old" in str(exc).lower() or "query id is invalid" in str(exc).lower():
            logger.warning("Ignored expired Telegram callback query for bot=%s", token[:15])
            return {"status": "ok", "ignored": "expired_callback"}
        raise
    return {"status": "ok"}


# --- НОВЫЕ БИЗНЕС-ФИЧИ ИЗ ТВОЕГО ТЗ ---
async def _notification_once(key: str, ttl: int = 86400) -> bool:
    """Protect scheduled Telegram notifications from duplicate sends."""
    try:
        return bool(await redis_client.set(key, "1", ex=ttl, nx=True))
    except Exception as error:
        logger.warning("Не удалось проверить idempotency уведомления %s: %s", key, error)
        return True


async def _notification_forget(key: str) -> None:
    """Release an idempotency lock when delivery failed, without masking the error."""
    try:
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


async def saas_daily_morning_check():
    """Ежедневная фоновая проверка: Дни рождения и Прогульщики (10 дней без посещений)"""
    logger.info("📊 Запуск фонового анализа базы атлетов...")
    async with AsyncSessionLocal() as session:
        # Ищем всех студентов
        result = await session.execute(select(Student))
        students = result.scalars().all()

        periods = reporting_periods()
        now_datetime = periods["now"]
        today = periods["local_now"].date()

        # Ежедневно напоминаем родителям о незаполненной дате рождения студента.
        # Один родитель получает одно сообщение со списком, а не отдельное сообщение на каждого ребёнка.
        missing_birthdays = {}
        missing_subscriptions = {}
        for student in students:
            if student.parent_id and not student.birthday:
                key = (student.club_id, student.parent_id)
                missing_birthdays.setdefault(key, []).append(student.name)
            has_subscription = is_subscription_active(student, now_datetime)
            if student.parent_id and not has_subscription:
                key = (student.club_id, student.parent_id)
                missing_subscriptions.setdefault(key, []).append(student.name)
        missing_club_ids = {club_id for club_id, _ in missing_birthdays} | {club_id for club_id, _ in missing_subscriptions}
        clubs_result = await session.execute(select(Club).where(Club.id.in_(missing_club_ids))) if missing_club_ids else None
        clubs_by_id = {club.id: club for club in clubs_result.scalars().all()} if clubs_result else {}
        for (club_id, parent_id), names in missing_birthdays.items():
            club = clubs_by_id.get(club_id)
            if not club or not club.subscription_expire_at or club.subscription_expire_at < now_datetime or club.bot_token not in bots_dict:
                continue
            notification_key = f"notify:birthday-missing:{club_id}:{parent_id}:{today.isoformat()}"
            try:
                if not await _notification_once(notification_key):
                    continue
                await bots_dict[club.bot_token].send_message(
                    chat_id=parent_id,
                    text=(f"🎂 <b>Заполните даты рождения атлетов</b>\n\n"
                          f"В профиле клуба <b>{escape(club.name)}</b> не указана дата рождения: "
                          f"<b>{escape(', '.join(names))}</b>.\n"
                          "Это нужно для корректного возраста, тарифов и статистики."),
                    reply_markup=types.InlineKeyboardMarkup(inline_keyboard=[[
                        types.InlineKeyboardButton(text="Указать дату рождения", callback_data="edit_birthday")
                    ]]),
                    parse_mode="HTML",
                )
            except Exception as reminder_error:
                await _notification_forget(notification_key)
                logger.error("Не удалось отправить напоминание о ДР родителю %s: %s", parent_id, reminder_error)

        for (club_id, parent_id), names in missing_subscriptions.items():
            club = clubs_by_id.get(club_id)
            if not club or not club.subscription_expire_at or club.subscription_expire_at < now_datetime or club.bot_token not in bots_dict:
                continue
            notification_key = f"notify:no-subscription:{club_id}:{parent_id}:{today.isoformat()}"
            try:
                if not await _notification_once(notification_key):
                    continue
                await bots_dict[club.bot_token].send_message(
                    chat_id=parent_id,
                    text=(f"💳 <b>Нет активного абонемента</b>\n\n"
                          f"У атлета(ов) <b>{escape(', '.join(names))}</b> в клубе "
                          f"<b>{escape(club.name)}</b> нет действующего абонемента.\n"
                          "Выберите тариф в меню, чтобы продолжить тренировки."),
                    reply_markup=types.InlineKeyboardMarkup(inline_keyboard=[[
                        types.InlineKeyboardButton(text="💳 Выбрать абонемент", callback_data="choose_section")
                    ]]),
                    parse_mode="HTML",
                )
            except Exception as subscription_error:
                await _notification_forget(notification_key)
                logger.error("Не удалось отправить напоминание об абонементе родителю %s: %s", parent_id, subscription_error)

        for student in students:
            # Вытаскиваем токен клуба этого студента для отправки сообщения
            club_result = await session.execute(select(Club).where(Club.id == student.club_id))
            club = club_result.scalar_one_or_none()
            if not club or not club.subscription_expire_at or club.subscription_expire_at < now_datetime or club.bot_token not in bots_dict:
                continue
            bot = bots_dict[club.bot_token]

            # Если у студента еще нет привязанного Telegram ID (родитель не зашел в бота), пропускаем
            parent_ids = await get_student_parent_ids(student.id, session)
            if not parent_ids:
                continue

            # 🎂 Фича 1: Поздравление с Днем Рождения (Сверяем типы date == date)
            if hasattr(student, 'birthday') and student.birthday:
                if student.birthday.month == today.month and student.birthday.day == today.day:
                    try:
                        birthday_key = f"notify:birthday:{student.club_id}:{student.id}:{today.year}"
                        if await _notification_once(birthday_key, ttl=370 * 86400):
                            for parent_id in parent_ids:
                                await bot.send_message(
                                chat_id=parent_id,
                                text=f"🎂 Клуб <b>{escape(club.name)}</b> поздравляет атлета <b>{escape(student.name)}</b> с Днём Рождения! 🎉\n"
                                     f"Желаем новых спортивных побед и крепкого здоровья!",
                                parse_mode="HTML"
                            )
                                logger.info(f"🎉 Поздравление с ДР отправлено атлету {student.name} (Родитель: {parent_id})")
                    except Exception as e:
                        await _notification_forget(birthday_key)
                        logger.error(f"Не удалось отправить ДР сообщение родителю {student.parent_id}: {e}")

            # 🏃‍♂️ Фича 2: Контроль прогульщиков (10+ дней, но есть активный абонемент)
            if student.last_visit and student.balance_lessons > 0 and not student.is_frozen:
                last_visit = student.last_visit.replace(tzinfo=None)
                days_absent = max(0, (now_datetime - last_visit).days)
                if days_absent >= 10:
                    try:
                        notice_key = f"notify:absent:{student.club_id}:{student.id}:{last_visit.date().isoformat()}:10"
                        if not await _notification_once(notice_key, ttl=45 * 86400):
                            continue
                        for parent_id in parent_ids:
                            await bot.send_message(
                            chat_id=parent_id,
                            text=f"👋 Здравствуйте! Мы заметили, что атлет <b>{escape(student.name)}</b> не посещал тренировки уже {days_absent} дней. Мы соскучились! Ждём вас на занятиях. 😉",
                            parse_mode="HTML"
                        )
                        logger.info(f"📢 Уведомление о прогуле (10 дней) отправлено атлету {student.name}")
                    except Exception as e:
                        await _notification_forget(notice_key)
                        logger.error(f"Не удалось отправить уведомление прогульщику: {e}")

# замок и двери есть инфа в скринах

# добавить логирования к последним блокам оплата налом и регестрация

# добавить трансляицю всем у кого есть абонемент но не было зафиксированно посещение и отправлять уведомление
# упаковка под саас

# добавить выручку за день и месяц , сделать уведомление тем кто не посещает ,
# добавить колонку через алимбик с днем рождения и поздравлять, др обязательно
# сделал докеригноре , осталось оплатить тайм веб и выложить через гит по идее добавить магин айди в админы
# указывать именно имя и фамилию!!! в регестр
# .env.example , прокинуть сессию через middlewear  paytest, sentry
# Logging (Structlog): Вместо обычных принтов внедри структурированное логирование в JSON.
# Это позволит в будущем легко анализировать логи через ELK-стек или Grafana Loki.
# CI/CD (GitHub Actions): Настрой автоматический запуск твоих новых Pytest при каждом git push.
# Если тесты упали — деплой блокируется. Это сэкономит кучу нервов.
# Prometheus + Grafana: Есл
# Уведомление тем кого не было 10 дней
# добавил овнер айди для админ панели прокинул в мидлвер, я супер админ, добавил индексы,
# добавил колонку ситинг и клуб, перебрал майн, старт,

#Рекурентные автоплатежи
async def saas_recurrent_payments_job(session_factory):
    """
    Ночная задача (APScheduler) для автоматического списания денег по подпискам ЮKassa.
    Защищена от DetachedInstanceError, ошибок таймзон и конфликтов транзакций.
    """
    logger.info("⏳ Запуск проверки рекуррентных платежей ЮKassa...")

    # Работаем в наивном формате UTC (как в базе данных на Аэзе) для защиты от TypeError
    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)

    # Открываем одну сессию на всю крон-задачу
    async with session_factory() as session:
        # 1. Выбираем все активные подписки, у которых наступила дата списания
        result = await session.execute(
            select(Subscription)
            .where(Subscription.is_active == True)
            .where(Subscription.next_charge_at <= now_naive)
            .where(Subscription.rebill_id.is_not(None))
        )
        subscriptions = result.scalars().all()

        if not subscriptions:
            logger.info("✅ Нет подписок ЮKassa для списания на сегодня.")
            return

        for sub in subscriptions:
            # Генерация уникального OrderId для этого месяца продления
            order_id = f"REC_{uuid.uuid4().hex[:12].upper()}"

            # Подтягиваем клуб, чтобы достать его платежные ключи из JSONB
            club_result = await session.execute(select(Club).where(Club.id == sub.club_id))
            club = club_result.scalar_one_or_none()
            if not club:
                logger.error(f"🚨 Клуб с ID {sub.club_id} не найден в базе данных!")
                continue

            pay_settings = (club.club_settings or {}).get("payments", {})
            shop_id = pay_settings.get("yookassa_shop_id")
            secret_key = pay_settings.get("yookassa_secret_key")

            # Проверяем, настроил ли клуб интеграцию и включена ли она
            # ⚡ ИСПРАВЛЕНО:features.get("online_payments") убрали, так как проверяем ключи напрямую
            if not shop_id or not secret_key:
                logger.warning(f"⚠️ У клуба '{club.name}' не заполнены ключи ЮKassa для автосписания.")
                continue

            # Ищем студента, которому будем продлевать абонемент
            student_result = await session.execute(select(Student).where(Student.id == sub.student_id))
            student = student_result.scalar_one_or_none()
            if not student:
                logger.error(f"🚨 Атлет с ID {sub.student_id} подписки {sub.id} не найден!")
                continue

            # В Subscription хранится карта и сумма, но не параметры тарифа.
            # Восстанавливаем их из последнего подтверждённого заказа.
            latest_order_result = await session.execute(
                select(PaymentOrder)
                .where(
                    PaymentOrder.student_id == sub.student_id,
                    PaymentOrder.club_id == sub.club_id,
                    PaymentOrder.status == "CONFIRMED",
                    PaymentOrder.type.notlike("FREEZE%"),
                )
                .order_by(PaymentOrder.created_at.desc())
                .limit(1)
            )
            latest_order = latest_order_result.scalar_one_or_none()
            lesson_count = latest_order.lesson_count if latest_order else 8
            days_to_add = latest_order.days_to_add if latest_order and latest_order.days_to_add else 30
            discipline = latest_order.discipline if latest_order and latest_order.discipline else student.discipline

            # Фиксируем попытку списания в базу данных (внутри текущей транзакции, БЕЗ commit)
            new_order = PaymentOrder(
                id=order_id,
                user_id=sub.user_id,
                student_id=sub.student_id,
                club_id=sub.club_id,
                amount_kopecks=sub.amount_kopecks,
                lesson_count=lesson_count,
                days_to_add=days_to_add,
                discipline=discipline,
                status="NEW",
                type="RECURRENT"
            )
            session.add(new_order)

            # Делаем flush, чтобы SQLAlchemy отправила заказ в базу, но не закрывала транзакцию коммитом
            await session.flush()

            try:
                # 2. Инициализируем клиент ЮKassa ключами этого клуба и прокидываем прокси
                from config import PROXY_URL
                from services.yookassa_client import YooKassaClient

                yookassa_node = YooKassaClient(shop_id=shop_id, secret_key=secret_key, proxy_url=PROXY_URL)

                # Стучимся в ЮKassa за безакцептным автосписанием (rebill_id)
                charge_res = await yookassa_node.charge_payment(
                    order_id=order_id,
                    amount_kopecks=sub.amount_kopecks,
                    payment_method_id=sub.rebill_id,
                    club_name=club.name
                )

                # Вытаскиваем бота (убедись, что bots_dict импортирован или доступен в глобальной области)
                bot = bots_dict.get(club.bot_token) if 'bots_dict' in globals() or 'bots_dict' in locals() else None

                # 3. ЮKassa при успешном рекуррентном платеже возвращает статус 'succeeded' и код 200
                if charge_res.get("Success") and charge_res.get("Status") == "succeeded":
                    new_order.status = "CONFIRMED"

                    # Сдвигаем дату следующего списания на срок тарифа.
                    sub.next_charge_at = now_naive + timedelta(days=days_to_add)

                    # Продлеваем абонемент студенту в Postgres
                    current_expire = student.expire_date.replace(tzinfo=None) if student.expire_date else now_naive
                    base_date = current_expire if current_expire > now_naive else now_naive

                    student.expire_date = (base_date + timedelta(days=days_to_add)).replace(hour=23, minute=59, second=59, microsecond=0)

                    # Зачисляем количество занятий, привязанных к этому тарифу подписки
                    if student.balance_lessons != 999:
                        student.balance_lessons += new_order.lesson_count

                    logger.info(
                        f"💰 Успешное автосписание {sub.amount_kopecks / 100} руб для пользователя {sub.user_id}")

                    if bot:
                        try:
                            await bot.send_message(
                                chat_id=sub.user_id,
                                text=f"✨ <b>Подписка успешно продлена!</b>\n\n"
                                     f"Сумма <b>{sub.amount_kopecks / 100}₽</b> успешно списана с вашей карты.\n"
                                     f"Абонемент атлета <b>{student.name}</b> обновлен на {days_to_add} дней.\n"
                                     f"Зачислено занятий: <b>+{new_order.lesson_count} зан.</b>\n\n"
                                     f"Приятных тренировок! 💪",
                                parse_mode="HTML"
                            )
                            if config.get("owner_id"):
                                await bot.send_message(
                                    chat_id=int(config["owner_id"]),
                                    text=(
                                        "🔄 <b>Автопродление абонемента</b>\n\n"
                                        f"Атлет: <b>{escape(student.name)}</b>\n"
                                        f"Сумма: <b>{sub.amount_kopecks / 100:.2f} ₽</b>\n"
                                        f"Продлено до: <b>{student.expire_date.strftime('%d.%m.%Y')}</b>"
                                    ),
                                    parse_mode="HTML",
                                )
                        except Exception as b_err:
                            logger.error(f"Не удалось отправить уведомление об автопродлении: {b_err}")
                else:
                    # Ошибка списания со стороны ЮKassa (нет денег на карте, карта заблокирована)
                    new_order.status = "REJECTED"
                    sub.is_active = False  # Отключаем подписку, пока родитель не перепривяжет карту новой оплатой

                    logger.warning(f"❌ ЮKassa отклонила автосписание для {sub.user_id}: {charge_res.get('Message')}")

                    if bot:
                        try:
                            await bot.send_message(
                                chat_id=sub.user_id,
                                text="⚠️ <b>Ошибка автопродления подписки</b>\n\n"
                                     f"Не удалось автоматически списать средства за абонемент атлета <b>{student.name}</b>.\n"
                                      "Пожалуйста, проверьте баланс карты или оплатите абонемент заново в меню бота, чтобы привязать актуальную карту."
                            )
                            if config.get("owner_id"):
                                await bot.send_message(
                                    chat_id=int(config["owner_id"]),
                                    text=(
                                        "⚠️ <b>Не удалось автопродлить абонемент</b>\n\n"
                                        f"Атлет: <b>{escape(student.name)}</b>\n"
                                        f"Клиент ID: <code>{sub.user_id}</code>\n"
                                        "Подписка отключена до повторной оплаты."
                                    ),
                                    parse_mode="HTML",
                                )
                        except Exception as b_err:
                            logger.error(f"Не удалось отправить уведомление об отказе рекуррента: {b_err}")

                # Коммитим текущую итерацию цикла в Postgres на Аэзе
                await session.commit()

            except Exception as e:
                await session.rollback()
                logger.error(f"🚨 Ошибка при обработке рекуррента для sub_id {sub.id}: {repr(e)}")

#Авто закрытие сесии
async def auto_close_sessions_job():
    """
    Фоновая задача для APScheduler. Запускается каждую минуту.
    Сравнивает UTC время базы с UTC сервера. Смещение +3 делает только для ТГ-сообщений.
    """
    global bots_dict

    async with AsyncSessionLocal() as db:
        try:
            clubs_res = await db.execute(select(Club))
            clubs = clubs_res.scalars().all()

            club_configs = {}
            for club in clubs:
                club_settings = club.club_settings or {}
                timeout = club_settings.get("limits", {}).get("session_timeout_minutes", 150)
                club_configs[club.id] = {
                    "timeout": timeout,
                    "bot_token": club.bot_token,
                    "owner_id": club.owner_id,
                    "club_name": club.name
                }

            # СЕРВЕРНОЕ ВРЕМЯ: Берем чистый наивный UTC (как и хендлеры прохода в базу)
            now_server_utc = datetime.now(timezone.utc).replace(tzinfo=None)

            query = select(Student).where(Student.last_visit != None).with_for_update()
            res = await db.execute(query)
            students_in_gym = res.scalars().all()

            for student in students_in_gym:
                config = club_configs.get(student.club_id)
                if not config:
                    continue

                timeout_minutes = config["timeout"]

                # Читаем UTC из базы и сравниваем с UTC сервера. Разница будет идеальной!
                last_visit_naive = student.last_visit.replace(tzinfo=None) if student.last_visit else now_server_utc
                time_passed = now_server_utc - last_visit_naive

                # ЕСЛИ ВРЕМЯ СЕССИИ ИСТЕКЛО:
                if time_passed >= timedelta(minutes=timeout_minutes):
                    logger.info(f"⏱ Время сессии истекло ({timeout_minutes} мин) для атлета {student.name}")

                    is_unlimited = (student.balance_lessons == 999)
                    if not is_unlimited:
                        student.balance_lessons = max(0, (student.balance_lessons or 0) - 1)

                    current_balance = student.balance_lessons
                    student_name = student.name
                    parent_ids = await get_student_parent_ids(student.id, db)

                    # Закрываем сессию визита в базе
                    student.last_visit = None

                    # КРАСИВОЕ ВРЕМЯ ДЛЯ ТГ: Прибавляем +3 часа к UTC базы только для вывода текста людям!
                    visit_moscow = last_visit_naive + timedelta(hours=3)
                    visit_str = visit_moscow.strftime("%H:%M")

                    bot = bots_dict.get(config["bot_token"])
                    if bot:
                        balance_text = "♾ Безлимит" if is_unlimited else f"{current_balance} зан."

                        # А) Уведомление родителю
                        if parent_ids:
                            try:
                                for parent_id in parent_ids:
                                    await bot.send_message(
                                    chat_id=int(parent_id),
                                    text=f"🏁 <b>Тренировка завершена!</b>\n\n"
                                         f"Атлет <b>{student_name}</b> покинул зал.\n"
                                         f"⏱ Вход был в: {visit_str} (МСК)\n"
                                         f"⏱ Длительность сессии: {timeout_minutes} мин.\n"
                                         f"📉 Списано: 1 занятие.\n"
                                         f"🔢 Остаток на балансе: <b>{balance_text}</b>",
                                    parse_mode="HTML"
                                    )
                            except Exception as e_msg:
                                logger.warning(f"Не удалось отправить ТГ-уведомление родителю {parent_id}: {e_msg}")

                        # Б) Уведомление владельцу клуба
                        if config["owner_id"]:
                            try:
                                await bot.send_message(
                                    chat_id=int(config["owner_id"]),
                                    text=f"📝 <b>Автозакрытие сессии визита</b>\n\n"
                                         f"Клуб: <b>{config['club_name']}</b>\n"
                                         f"Атлет: <b>{student_name}</b>\n"
                                         f"Вход зафиксирован в: {visit_str}\n"
                                         f"Сессия закрыта автоматически через {timeout_minutes} мин.\n"
                                         f"Баланс в базе успешно обновлен: <b>{balance_text}</b>",
                                    parse_mode="HTML"
                                )
                            except Exception as e_adm:
                                logger.warning(f"Не удалось отправить ТГ-алерт админу {config['owner_id']}: {e_adm}")

            await db.commit()

        except Exception as cron_err:
            logger.error(f"❌ Ошибка в кроне автосписаний: {cron_err}", exc_info=True)
            await db.rollback()
