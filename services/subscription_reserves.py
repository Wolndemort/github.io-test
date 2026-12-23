"""Rules for paid subscription reserves and unlimited upgrades.

This module deliberately contains the business decision separately from payment
providers and Telegram/WebApp handlers.  A payment is never rejected because a
student already has a subscription: it is either activated now or recorded as
a paid reserve.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta


EARLY_RENEWAL_DAYS = 15
UNLIMITED = 999


@dataclass(frozen=True)
class ReserveDecision:
    status: str  # ACTIVE or RESERVED
    scheduled_start: date | None
    parent_order_id: str | None
    upgrade_available: bool
    reason: str


def _day(value: datetime | date | None) -> date | None:
    if value is None:
        return None
    return value.date() if isinstance(value, datetime) else value


def remaining_days(expire_at: datetime | date | None, today: date | None = None) -> int:
    """Return inclusive calendar days still available, never negative."""
    end = _day(expire_at)
    today = today or date.today()
    return max(0, (end - today).days + 1) if end else 0


def queue_start(
    current_expire: datetime | date | None,
    queued: list[tuple[datetime | date, int]] | None = None,
    today: date | None = None,
) -> date:
    """Find the first free day after the current and all queued entitlements."""
    today = today or date.today()
    start = max(today, (_day(current_expire) + timedelta(days=1)) if current_expire else today)
    for queued_start, days in sorted(queued or [], key=lambda item: _day(item[0]) or today):
        queued_start = _day(queued_start) or today
        end = queued_start + timedelta(days=max(1, int(days or 0)) - 1)
        if end >= start:
            start = end + timedelta(days=1)
    return start


def decide_purchase(
    *,
    current_expire: datetime | date | None,
    current_balance: int,
    new_lessons: int,
    order_id: str,
    queued: list[tuple[datetime | date, int]] | None = None,
    today: date | None = None,
    days_to_add: int = 30,
) -> ReserveDecision:
    """Decide activation without rejecting or delaying payment.

    Finite plans continue to use the existing additive rule.  Unlimited plans
    are paid immediately but become a reserve, preventing the remaining finite
    days from silently turning into unlimited access.  The client/admin may
    explicitly choose the upgrade action to turn the current period unlimited.
    """
    today = today or date.today()
    left = remaining_days(current_expire, today)
    # A pass is finished as soon as either its term or its lesson balance is
    # exhausted.  Do not hide a paid new pass behind the calendar end of an
    # old pass that has no lessons left.
    if left <= 0 or int(current_balance or 0) <= 0:
        return ReserveDecision("ACTIVE", None, None, False, "no_active_subscription")
    if int(new_lessons or 0) != UNLIMITED:
        return ReserveDecision("ACTIVE", None, None, False, "finite_plan_accumulates")

    start = queue_start(current_expire, queued, today)
    return ReserveDecision(
        "RESERVED",
        start,
        order_id,
        True,
        "unlimited_waits_for_current_subscription",
    )


def upgrade_keeps_expiry(current_expire: datetime | date, current_balance: int, new_lessons: int) -> bool:
    """Whether an explicit unlimited upgrade changes lessons only."""
    return bool(_day(current_expire) and int(new_lessons or 0) == UNLIMITED and int(current_balance or 0) != UNLIMITED)


def activate_reserve_start(scheduled_start: datetime | date, today: date | None = None) -> bool:
    """Whether a paid reserve is due for automatic activation."""
    return (_day(scheduled_start) or date.max) <= (today or date.today())


def upgrade_balance(current_balance: int, new_lessons: int) -> int:
    """Apply the explicit upgrade without changing the existing expiry date."""
    if int(new_lessons or 0) != UNLIMITED:
        raise ValueError("Only an unlimited tariff can be used as an upgrade")
    return UNLIMITED


async def activate_reserved_subscription_on_checkin(
    student,
    db,
    club_settings: dict | None,
    *,
    now: datetime | None = None,
):
    """Activate the first paid reserve lazily on the next new check-in.

    A reserve is deliberately not activated by a clock-driven scheduler. It
    starts when the previous entitlement is exhausted by either its date or
    its lesson balance, preserving the full paid term for inactive athletes.
    """
    now = (now or datetime.utcnow()).replace(tzinfo=None)
    expire_at = getattr(student, "expire_date", None)
    if expire_at is not None:
        expire_at = expire_at.replace(tzinfo=None)
    balance = int(getattr(student, "balance_lessons", 0) or 0)
    if expire_at and expire_at > now and balance > 0:
        return None

    from sqlalchemy import select
    from database.db import PaymentOrder, add_abon

    result = await db.execute(
        select(PaymentOrder)
        .where(
            PaymentOrder.student_id == student.id,
            PaymentOrder.club_id == student.club_id,
            PaymentOrder.status.in_(("CONFIRMED", "SUCCEEDED", "PAID")),
            PaymentOrder.activation_status == "RESERVED",
        )
        .order_by(PaymentOrder.scheduled_start.asc(), PaymentOrder.created_at.asc())
        .with_for_update()
    )
    order = result.scalars().first()
    if not order:
        return None

    order.activation_status = "ACTIVE"
    order.scheduled_start = None
    activated = await add_abon(
        student_id=student.id,
        lessons_count=order.lesson_count,
        session=db,
        club_id=student.club_id,
        club_settings=club_settings or {},
        days_to_add=order.days_to_add,
        discipline=order.discipline,
        payment_order=order,
    )
    if not activated:
        await db.rollback()
        return None

    refresh = getattr(db, "refresh", None)
    if refresh is not None:
        await refresh(student)
    return {"order": order, "activated": activated}
