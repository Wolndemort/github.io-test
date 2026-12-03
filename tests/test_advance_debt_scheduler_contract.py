from pathlib import Path


ROOT = Path(__file__).parents[1]


def test_advance_debt_warning_is_scheduled_at_opening_time():
    main = (ROOT / "main.py").read_text(encoding="utf-8")
    jobs = (ROOT / "services/scheduler_jobs.py").read_text(encoding="utf-8")
    assert "send_advance_debt_morning_notice" in main
    assert "hour=8, minute=30" in main
    assert 'id="advance_debt_morning_warning"' in main
    assert "advance_debt_lessons" in jobs and "advance_debt_days" in jobs


def test_three_day_debt_reminders_are_scheduled_and_parent_facing():
    main = (ROOT / "main.py").read_text(encoding="utf-8")
    jobs = (ROOT / "services/scheduler_jobs.py").read_text(encoding="utf-8")
    assert "send_advance_debt_reminders" in main
    assert 'id="advance_debt_three_day_reminders"' in main
    assert "get_student_parent_ids" in jobs
    assert "notify:advance-debt-reminder" in jobs


def test_three_day_reminder_cycle_starts_after_three_elapsed_days():
    from datetime import date, datetime, timezone

    from services.scheduler_jobs import advance_debt_reminder_cycle

    first = datetime(2026, 12, 1, 10, tzinfo=timezone.utc)
    assert advance_debt_reminder_cycle(first, date(2026, 12, 2)) is None
    assert advance_debt_reminder_cycle(first, date(2026, 12, 4)) == 1
    assert advance_debt_reminder_cycle(first, date(2026, 12, 7)) == 2


def test_advance_debt_warning_targets_owner_manager_and_cashier_only():
    jobs = (ROOT / "services/scheduler_jobs.py").read_text(encoding="utf-8")
    assert 'ClubStaff.role.in_(["manager", "cashier"])' in jobs
    assert "УТРЕННЕЕ ПРЕДУПРЕЖДЕНИЕ: посещения в долг" in jobs
    assert "сначала погасит этот долг" in jobs
