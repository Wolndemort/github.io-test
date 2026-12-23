import logging
from datetime import datetime, timedelta, timezone
from html import escape
from sqlalchemy import or_, select
from database.db import Student, Club, VisitLog  # Сверь пути импорта под свой проект

logger = logging.getLogger(__name__)
from services.advance_visits import advance_preview, record_advance_visit
from services.subscription_reserves import activate_reserved_subscription_on_checkin


async def _latest_real_visit(db, student):
    """Read the source-of-truth visit while keeping legacy test doubles safe."""
    scalar = getattr(db, "scalar", None)
    if scalar is None:
        return getattr(student, "last_visit", None)
    return await scalar(
        select(VisitLog.visited_at)
        .where(
            VisitLog.student_id == student.id,
            VisitLog.club_id == student.club_id,
            or_(VisitLog.source.is_(None), VisitLog.source != "repeat"),
        )
        .order_by(VisitLog.visited_at.desc())
        .limit(1)
    ) or getattr(student, "last_visit", None)


async def _first_advance_visit(db, student):
    """Return the first visit in the current debt window.

    Old ``advance`` rows can remain after a manual debt correction. The
    current lesson debt is the authoritative size of the active window, so
    use the oldest of the latest N real advance visits instead of the oldest
    row in the student's entire history.
    """
    scalar = getattr(db, "scalar", None)
    if scalar is None:
        return None
    debt_lessons = max(0, int(getattr(student, "advance_debt_lessons", 0) or 0))
    if not debt_lessons:
        return None
    return await scalar(
        select(VisitLog.visited_at)
        .where(
            VisitLog.student_id == student.id,
            VisitLog.club_id == student.club_id,
            VisitLog.source == "advance",
        )
        .order_by(VisitLog.visited_at.desc())
        .offset(debt_lessons - 1)
        .limit(1)
    )


async def process_athlete_gate_pass(
    student_id: int,
    db,
    club_settings: dict,
    expected_club_id: int | None = None,
    redis=None,
    open_turnstile: bool = True,
    require_birthday: bool = True,
    require_advance_confirmation: bool = False,
    confirm_advance: bool = False,
) -> dict:
    """
    Универсальный сервис контроля СКУД, сессий и разморозки.
    НЕ списывает занятия на входе (работает в тандеме с кроном).
    Возвращает словарь: {'success': bool, 'message': str, 'moscow_time_str': str}
    """
    club_settings = club_settings if isinstance(club_settings, dict) else {}

    # 1. ЗАЩИТА ROW-LEVEL LOCKING от Race Condition
    student_res = await db.execute(
        select(Student).where(Student.id == student_id).with_for_update()
    )
    student = student_res.scalar_one_or_none()
    if not student:
        return {"success": False, "message": "Атлет не найден в базе данных."}
    birthday_warning = bool(hasattr(student, "birthday") and not student.birthday)
    if birthday_warning and require_birthday:
        return {"success": False, "message": "Укажите дату рождения атлета в профиле перед проходом."}

    # QR/WebApp запрос должен работать только внутри клуба, из которого он пришёл.
    if expected_club_id is not None and student.club_id != expected_club_id:
        logger.warning(
            "Попытка прохода атлета из другого клуба: student=%s, club=%s, expected=%s",
            student_id,
            student.club_id,
            expected_club_id,
        )
        return {"success": False, "message": "Атлет не найден в этом клубе."}

    # Ищем клуб
    club_res = await db.execute(select(Club).where(Club.id == student.club_id))
    club = club_res.scalar_one_or_none()
    if not club:
        return {"success": False, "message": "Клуб атлета не найден."}

    # Строго наивное UTC-время сервера для Postgres
    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    student_name = escape(str(student.name))
    last_real_visit = await _latest_real_visit(db, student)

    # 2. АНТИ-СПАМ (Защита от флуда тапов)
    # 2. АНТИ-СПАМ (Защита от флуда тапов)
    # ИСПРАВЛЕНО: Защита от дефолтных пустых значений у новых пользователей
    if last_real_visit is not None:
        last_visit_naive = last_real_visit.replace(tzinfo=None)

        # Если время визита из будущего или равно стартовой эпохе (баг инициализации БД), пропускаем
        if last_visit_naive.year > 2000:
            time_diff = (now_naive - last_visit_naive).total_seconds()

            # Срабатывает, только если реальный визит был в диапазоне от 0 до 10 секунд назад
            if 0 <= time_diff < 10:
                return {"success": False, "message": "⏳ Не спамьте, турникет уже обрабатывает запрос."}

    # 3. ЛОГИКА ДОСРОЧНОЙ РАЗМОРОЗКИ
    is_was_frozen = False
    returned_early_days = 0
    if student.is_frozen and student.frozen_at:
        frozen_at_naive = student.frozen_at.replace(tzinfo=None)
        days_passed = max(0, (now_naive.date() - frozen_at_naive.date()).days)
        # Для платной заморозки берем реально купленный срок; старые записи
        # без frozen_days используют стандартный шаг клуба.
        freeze_step = getattr(student, "frozen_days", None) or club_settings.get("limits", {}).get("freeze_days_step", 7)

        if days_passed < freeze_step:
            diff = freeze_step - days_passed
            if student.expire_date:
                student.expire_date -= timedelta(days=diff)
            returned_early_days = diff
            logger.info(f"❄️ СКУД Досрочный выход: {student_name} недогулял {diff} дн. Срок уменьшен.")

        student.is_frozen = 0
        student.frozen_at = None
        if hasattr(student, "frozen_days"):
            student.frozen_days = None
        is_was_frozen = True
        await db.flush()

    # 4. КОНТРОЛЬ СЕССИИ (Таймаут из JSONB)
    timeout_minutes = club_settings.get("limits", {}).get("session_timeout_minutes", 150)
    is_inside_session = False
    if last_real_visit:
        last_visit_naive = last_real_visit.replace(tzinfo=None)
        if timedelta(0) <= now_naive - last_visit_naive < timedelta(minutes=timeout_minutes):
            is_inside_session = True

    reserve_activation = None
    if not is_inside_session:
        reserve_activation = await activate_reserved_subscription_on_checkin(
            student,
            db,
            club_settings,
            now=now_naive,
        )

    # 5. ПРОВЕРКА СРОКА ДЕЙСТВИЯ И БАЛАНСА
    first_advance_at = await _first_advance_visit(db, student)
    # A manual admin debt reset clears the accounting counters and marks old
    # advance rows as historical. Do not let those rows keep the old debt-age
    # window alive for the next advance visit.
    if not int(getattr(student, "advance_debt_days", 0) or 0) and not int(getattr(student, "advance_debt_lessons", 0) or 0):
        first_advance_at = None
    advance = advance_preview(
        student,
        now_naive,
        club_settings,
        new_session=not is_inside_session,
        first_advance_at=first_advance_at,
    )
    is_advance_visit = False
    expire_naive = student.expire_date.replace(tzinfo=None) if student.expire_date else None
    debt_candidate = bool(
        not is_inside_session
        and expire_naive
        and (expire_naive < now_naive or int(getattr(student, "balance_lessons", 0) or 0) <= 0)
    )
    if debt_candidate:
        if not advance["enabled"]:
            if expire_naive and expire_naive < now_naive:
                message = f"❌ Срок действия абонемента истек (До: {expire_naive.strftime('%d.%m.%Y')})"
            else:
                message = "❌ Занятия на балансе закончились"
            return {"success": False, "message": message}
        if not advance["allowed"] and not advance.get("limit_exceeded"):
            return {
                "success": False,
                "message": (
                    f"Лимит авансовых посещений исчерпан. Долг: {advance['debt_days']} дн. / "
                    f"{advance['debt_lessons']} зан. Сначала погасите долг покупкой абонемента. "
                    "Если нужна корректировка — обратитесь к администратору."
                ),
            }
        if not advance["allowed"]:
            if advance.get("limit_exceeded"):
                current_days = advance.get("current_debt_days", advance["debt_days"])
                current_lessons = advance.get("current_debt_lessons", advance["debt_lessons"])
                return {"success": False, "message": f"Лимит авансовых посещений уменьшен. Текущий долг: {current_days} дн. / {current_lessons} зан., новый лимит: {advance['max_debt_days']} дн. / {advance['max_debt_lessons']} зан. Проход закрыт до покупки абонемента."}
            return {"success": False, "message": f"Лимит авансовых посещений исчерпан. Долг: {advance['debt_days']} дн. / {advance['debt_lessons']} зан."}
        if require_advance_confirmation and not confirm_advance:
            finish_reason = (
                f"Абонемент закончился {expire_naive.strftime('%d.%m.%Y')}"
                if expire_naive and expire_naive < now_naive
                else "Занятия на балансе закончились"
            )
            return {
                "success": False,
                "requires_confirmation": True,
                "message": (
                    f"{finish_reason}. "
                    f"Это будет долговое посещение №{advance['debt_lessons']} "
                    f"из {advance['max_debt_lessons']} по занятиям и "
                    f"{advance['debt_days']} из {advance['max_debt_days']} дней."
                ),
                "advance": advance,
            }
        record_advance_visit(student, now_naive, club_settings)
        is_advance_visit = True
    if expire_naive and expire_naive < now_naive and not is_inside_session and not is_advance_visit:
        return {"success": False,
                "message": f"❌ Срок действия абонемента истек (До: {expire_naive.strftime('%d.%m.%Y')})"}

    balance = student.balance_lessons or 0
    is_unlimited = (balance == 999)
    if not is_advance_visit and not is_unlimited and not is_inside_session and balance <= 0:
        return {"success": False, "message": "❌ На балансе нет доступных занятий."}

    # 6. УПРАВЛЕНИЕ СЕССИЕЙ (Без списания уроков!)
    if is_advance_visit:
        message_text = f"\u0410\u0412\u0410\u041d\u0421\u041e\u0412\u042b\u0419 \u041f\u0420\u041e\u0425\u041e\u0414 \u043f\u043e\u0441\u043b\u0435 \u043e\u043a\u043e\u043d\u0447\u0430\u043d\u0438\u044f \u0430\u0431\u043e\u043d\u0435\u043c\u0435\u043d\u0442\u0430. \u041d\u0430\u043a\u043e\u043f\u043b\u0435\u043d\u043e: {advance['debt_days']} \u0434\u043d. / {advance['debt_lessons']} \u0437\u0430\u043d. \u0414\u043e\u043b\u0433 \u0431\u0443\u0434\u0435\u0442 \u0441\u043f\u0438\u0441\u0430\u043d \u043f\u0440\u0438 \u043f\u043e\u043a\u0443\u043f\u043a\u0435 \u043d\u043e\u0432\u043e\u0433\u043e \u0430\u0431\u043e\u043d\u0435\u043c\u0435\u043d\u0442\u0430."
    elif is_inside_session:
        visit_moscow = last_real_visit.replace(tzinfo=None) + timedelta(hours=3)
        session_end = visit_moscow + timedelta(minutes=timeout_minutes)
        session_end_str = session_end.strftime("%H:%M")
        message_text = f"Повторный проход. Сессия активна до {session_end_str}."
    else:
        balance_text = "Безлимит" if is_unlimited else f"{balance} зан."
        message_text = f"Приятной тренировки! Доступно: {balance_text}"

    # 7. СНАЧАЛА ПОДТВЕРЖДАЕМ ОТКРЫТИЕ ЖЕЛЕЗА, НЕ МЕНЯЯ ЛОГИКУ СЕССИИ.
    # Если реле отказало, откатываем last_visit/VisitLog и позволяем повторить
    # попытку. При успешном открытии ниже будет тот же commit, что и раньше.
    if is_advance_visit:
        message_text = "🔴 " + message_text
    if birthday_warning:
        message_text = "⚠️ Дата рождения не указана — проход отмечен администратором. Клиенту нужно заполнить её в кабинете.\n" + message_text
    relay_config = dict(club_settings.get("turnstile", {}) or {})
    turnstile_status = "ℹ️ СКУД отключен"
    if open_turnstile and relay_config.get("enabled", False):
        lock_key = f"turnstile:opening:{club.id}"
        relay_lock_acquired = True
        if redis is not None:
            try:
                relay_lock_acquired = bool(await redis.set(lock_key, "1", px=1500, nx=True))
            except Exception as lock_err:
                logger.warning("Не удалось поставить лок на турникет %s: %s", lock_key, lock_err)
                relay_lock_acquired = True

        if not relay_lock_acquired:
            turnstile_status = "ℹ️ Турникет уже открывается"
        try:
            if relay_lock_acquired:
                base_url = str(relay_config.get("base_url", ""))
                if base_url and not base_url.startswith("http"):
                    relay_config["base_url"] = f"http://{base_url}"

                # trigger_dingtian_turnstile должен быть импортирован или лежать в утилитах
                from handlers.skud import trigger_dingtian_turnstile  # Сверь путь импорта!
                is_opened = await trigger_dingtian_turnstile(relay_config)
                if not is_opened:
                    if redis is not None:
                        try:
                            await redis.delete(lock_key)
                        except Exception as unlock_err:
                            logger.warning("Не удалось снять лок турникета %s: %s", lock_key, unlock_err)
                    await db.rollback()
                    return {
                        "success": False,
                        "message": "⚠️ Реле турникета отклонило команду. Турникет сейчас недоступен: проход не записан, занятия не списаны. Сообщите администратору или попробуйте ещё раз.",
                    }
                turnstile_status = "✅ Турникет открыт"
        except Exception as sku_err:
            if relay_lock_acquired and redis is not None:
                try:
                    await redis.delete(lock_key)
                except Exception as unlock_err:
                    logger.warning("Не удалось снять лок турникета %s после ошибки: %s", lock_key, unlock_err)
            await db.rollback()
            logger.warning(f"Микросбой сети турникета: {sku_err}. Проход отклонён без записи.")
            return {
                "success": False,
                "message": "⚠️ Ошибка связи с турникетом. Проход не записан, занятия не списаны. Сообщите администратору или попробуйте ещё раз.",
            }

    # 8. После успешного открытия фиксируем ровно те же изменения сессии,
    # что и раньше. При выключенном СКУД commit выполняется сразу.
    try:
        # Фиксируем посещение только после успешного ответа реле. Иначе
        # неуспешный проход не должен попадать ни в историю, ни в статистику.
        if not is_inside_session:
            student.last_visit = now_naive
        db.add(VisitLog(
            student_id=student.id,
            club_id=student.club_id,
            visited_at=now_naive,
            source=("advance" if is_advance_visit else "gate") if not is_inside_session else "repeat"
        ))
        await db.commit()
    except Exception as db_err:
        logger.error(f"Ошибка коммита СКУД сервиса: {db_err}")
        await db.rollback()
        return {"success": False, "message": "Ошибка сохранения данных визита."}

    # Готовим дополнительные флаги для вывода красивых уведомлений в ТГ
    return {
        "success": True,
        "message": message_text,
        "turnstile_status": turnstile_status,
        "student_name": student_name,
        "parent_id": student.parent_id,
        "club_name": club.name,
        "expire_str": student.expire_date.strftime('%d.%m.%Y') if student.expire_date else "Не указано",
        "is_was_frozen": is_was_frozen,
        "returned_early_days": returned_early_days,
        "balance": balance,
        "is_inside_session": is_inside_session,
        "already_marked": is_inside_session,
        "is_advance_visit": is_advance_visit,
        "advance_debt_days": int(getattr(student, "advance_debt_days", 0) or 0),
        "advance_debt_lessons": int(getattr(student, "advance_debt_lessons", 0) or 0),
        "advance_max_debt_days": advance["max_debt_days"],
        "advance_max_debt_lessons": advance["max_debt_lessons"],
        "birthday_warning": birthday_warning,
        "reserve_activated": bool(reserve_activation),
    }
