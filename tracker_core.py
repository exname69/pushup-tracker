"""Логика отчётов и безопасного ручного ввода без зависимости от Telegram API."""
from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from storage import DUPLICATE_TARGET_MULTIPLIER, VIDEO_ACTION_TTL, DailyTargets
from progression import Progress, calculate_xp, rank_for_level

MAX_MANUAL_COUNT = 96
MANUAL_REVIEW_THRESHOLD = 80
MAX_INVALID_MANUAL_ATTEMPTS = 3
MAX_MANUAL_VIDEOS_PER_DAY = 4
MANUAL_INPUT_TTL = VIDEO_ACTION_TTL
PENALTY_POLICY_START = date(2026, 12, 14)
PENALTY_CASH_FINE = 20_000
XP_PENALTY_TARGET_START = date(2026, 12, 26)


def parse_manual_count(raw: str | None) -> int | None:
    """Принимает только ASCII-цифры 0..96 (не Python-выражения и не SQL)."""
    text = (raw or "").strip()
    if not re.fullmatch(r"[0-9]{1,4}", text):
        return None
    count = int(text)
    return count if count <= MAX_MANUAL_COUNT else None


def manual_input_error_message(attempts_left: int | None) -> str:
    """Одинаковый ответ на некорректное число и превышение скрытого лимита."""
    message = "🔢 Не удалось принять результат. Укажи корректное количество отжиманий целым числом."
    if attempts_left is not None:
        message += f" Осталось попыток: {attempts_left}."
    return message


def manual_expires_at(created: datetime) -> datetime:
    if created.tzinfo is None:
        raise ValueError("created должен содержать timezone")
    return created.astimezone(timezone.utc) + MANUAL_INPUT_TTL


def is_manual_expired(expires_at_utc: str | None, now: datetime | None = None) -> bool:
    """Старые pending-записи без срока действия считаются просроченными."""
    if not expires_at_utc:
        return True
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now должен содержать timezone")
    try:
        until = datetime.fromisoformat(expires_at_utc)
    except ValueError:
        return True
    return until.tzinfo is None or now.astimezone(timezone.utc) >= until.astimezone(timezone.utc)



def setup_manual_storage(db: Any) -> None:
    """Безопасная идемпотентная миграция существующей базы без потери результатов."""
    with db.conn:
        db.conn.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in db.conn.execute("PRAGMA table_info(video_counts)")}
        if "is_manual" not in columns:
            db.conn.execute(
                "ALTER TABLE video_counts ADD COLUMN is_manual INTEGER NOT NULL DEFAULT 0"
            )
        if "was_manual" not in columns:
            db.conn.execute(
                "ALTER TABLE video_counts ADD COLUMN was_manual INTEGER NOT NULL DEFAULT 0"
            )
            db.conn.execute("UPDATE video_counts SET was_manual=1 WHERE is_manual=1")
        db.conn.execute(
            """CREATE TABLE IF NOT EXISTS pending_manual (
                chat_id INTEGER NOT NULL,
                video_message_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                display_name TEXT NOT NULL,
                sent_at_utc TEXT NOT NULL,
                prompt_message_id INTEGER,
                expires_at_utc TEXT,
                PRIMARY KEY(chat_id, video_message_id)
            )"""
        )
        columns = {row[1] for row in db.conn.execute("PRAGMA table_info(pending_manual)")}
        if "expires_at_utc" not in columns:
            db.conn.execute("ALTER TABLE pending_manual ADD COLUMN expires_at_utc TEXT")
        if "invalid_attempts" not in columns:
            db.conn.execute(
                "ALTER TABLE pending_manual ADD COLUMN invalid_attempts INTEGER NOT NULL DEFAULT 0"
            )
        db.conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_pending_manual_expiry "
            "ON pending_manual(expires_at_utc)"
        )
        db.conn.execute(
            """CREATE TABLE IF NOT EXISTS manual_rejections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                video_message_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                rejected_count INTEGER NOT NULL,
                created_at_utc TEXT NOT NULL
            )"""
        )
        db.conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_manual_rejections_created "
            "ON manual_rejections(created_at_utc)"
        )


def create_pending_manual(
    db: Any, chat_id: int, video_message_id: int, user_id: int,
    display_name: str, sent_at_utc: datetime, created_at: datetime | None = None,
    *, expires_at: datetime | None = None,
) -> bool:
    now = created_at or datetime.now(timezone.utc)
    deadline = expires_at or manual_expires_at(now)
    if deadline.tzinfo is None:
        raise ValueError("expires_at должен содержать timezone")
    with db.conn:
        cursor = db.conn.execute(
            """INSERT OR IGNORE INTO pending_manual
               (chat_id, video_message_id, user_id, display_name, sent_at_utc, expires_at_utc)
               VALUES(?,?,?,?,?,?)""",
            (chat_id, video_message_id, user_id, display_name,
             sent_at_utc.astimezone(timezone.utc).isoformat(),
             deadline.astimezone(timezone.utc).isoformat()),
        )
    return cursor.rowcount == 1


@dataclass(frozen=True)
class ManualReplyResult:
    status: str  # not_found, forbidden, expired, busy, invalid, too_large, locked, daily_limit, duplicate, accepted
    count: int | None = None
    name: str | None = None
    attempts_left: int | None = None
    notify_owner: bool = False
    video_message_id: int | None = None


def process_manual_reply(
    db: Any, chat_id: int, replied_message_id: int, sender_id: int,
    value: str | None, now: datetime | None = None,
    report_tz: ZoneInfo | timezone = timezone.utc,
) -> ManualReplyResult:
    """Безопасный ручной ввод с ограничениями значения, попыток и видео в сутки.

    Проверки и запись выполняются без await. В рамках одного процесса бота
    операции не прерываются другой корутиной; уникальный ключ video_counts
    предотвращает дублирование. Отклонённый текст не записывается в журнал.
    """
    pending = db.conn.execute(
        """SELECT video_message_id, user_id, display_name, sent_at_utc,
                  expires_at_utc, invalid_attempts
           FROM pending_manual WHERE chat_id=?
             AND (prompt_message_id=? OR video_message_id=?)""",
        (chat_id, replied_message_id, replied_message_id),
    ).fetchone()
    if pending is None:
        return ManualReplyResult("not_found")
    original_id, author_id, name, sent_at_utc, expires_at, invalid_attempts = pending
    if sender_id != author_id:
        return ManualReplyResult("forbidden", video_message_id=original_id)
    job = db.get_video_job(chat_id, original_id)
    if job is not None and not job.actions_closed and job.completed_attempts < 2 and (
        job.action_expires_at_utc is None or not is_manual_expired(job.action_expires_at_utc, now)
    ):
        return ManualReplyResult("busy", video_message_id=original_id)
    if is_manual_expired(expires_at, now) or (
        job is not None and (job.actions_closed or is_manual_expired(job.action_expires_at_utc, now))
    ):
        with db.conn:
            db.conn.execute(
                "DELETE FROM pending_manual WHERE chat_id=? AND video_message_id=?",
                (chat_id, original_id),
            )
        return ManualReplyResult("expired", video_message_id=original_id)
    if job is not None and (
        job.state not in ("done", "failed") or job.completed_attempts < 2
    ):
        return ManualReplyResult("busy", video_message_id=original_id)
    if invalid_attempts >= MAX_INVALID_MANUAL_ATTEMPTS:
        return ManualReplyResult("locked", attempts_left=0, video_message_id=original_id)

    count = parse_manual_count(value)
    if count is None:
        raw = (value or "").strip()
        too_large = bool(re.fullmatch(r"[0-9]{1,18}", raw) and int(raw) > MAX_MANUAL_COUNT)
        attempts_left = MAX_INVALID_MANUAL_ATTEMPTS - invalid_attempts - 1
        notify_owner = False
        with db.conn:
            db.conn.execute(
                """UPDATE pending_manual SET invalid_attempts=invalid_attempts+1
                   WHERE chat_id=? AND video_message_id=?""",
                (chat_id, original_id),
            )
            if too_large:
                prior = db.conn.execute(
                    """SELECT COUNT(*) FROM manual_rejections
                       WHERE chat_id=? AND video_message_id=?""",
                    (chat_id, original_id),
                ).fetchone()[0]
                db.conn.execute(
                    """INSERT INTO manual_rejections
                       (chat_id, video_message_id, user_id, rejected_count, created_at_utc)
                       VALUES(?,?,?,?,?)""",
                    (chat_id, original_id, sender_id, int(raw),
                     (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()),
                )
                notify_owner = (prior == 0)
        if attempts_left == 0:
            return ManualReplyResult("locked", attempts_left=0, notify_owner=notify_owner,
                                     count=int(raw) if too_large else None,
                                     video_message_id=original_id)
        return ManualReplyResult("too_large" if too_large else "invalid",
                                 count=int(raw) if too_large else None,
                                 attempts_left=attempts_left, notify_owner=notify_owner,
                                 video_message_id=original_id)

    video_time = datetime.fromisoformat(sent_at_utc)
    video_day = video_time.astimezone(report_tz).date()
    start_utc = datetime.combine(video_day, datetime.min.time(), tzinfo=report_tz).astimezone(timezone.utc)
    end_utc = datetime.combine(video_day + timedelta(days=1), datetime.min.time(), tzinfo=report_tz).astimezone(timezone.utc)
    manual_today = db.conn.execute(
        """SELECT COUNT(*) FROM video_counts
           WHERE chat_id=? AND user_id=? AND was_manual=1
             AND sent_at_utc>=? AND sent_at_utc<?""",
        (chat_id, sender_id, start_utc.isoformat(), end_utc.isoformat()),
    ).fetchone()[0]
    previous = db.conn.execute(
        "SELECT was_manual FROM video_counts WHERE chat_id=? AND message_id=?",
        (chat_id, original_id),
    ).fetchone()
    already_manual = previous is not None and bool(previous[0])
    if not already_manual and manual_today >= MAX_MANUAL_VIDEOS_PER_DAY:
        with db.conn:
            db.conn.execute(
                "DELETE FROM pending_manual WHERE chat_id=? AND video_message_id=?",
                (chat_id, original_id),
            )
        return ManualReplyResult("daily_limit", video_message_id=original_id)

    if job is not None:
        inserted = db.replace_video_result(chat_id, original_id, count, is_manual=True, finish=True, now=now)
    else:
        inserted = db.save_video(chat_id, original_id, author_id, name, count, video_time, is_manual=True)
    return ManualReplyResult("accepted" if inserted else "duplicate", count, name,
                             notify_owner=bool(inserted and count >= MANUAL_REVIEW_THRESHOLD),
                             video_message_id=original_id)


def penalty_target(daily_target: int, missed_day: date | None = None) -> int:
    """Use the historical formula for missed days before the new policy."""
    if missed_day is not None and missed_day < PENALTY_POLICY_START:
        return daily_target * 2 + 10
    return (daily_target * 5 + 1) // 2


def day_cash_fine(day: date, count: int, goal: int, penalized: bool, duplicate: bool, cash_fine: int) -> int:
    if count >= goal:
        return 0
    if duplicate:
        return cash_fine
    return PENALTY_CASH_FINE if penalized and day >= PENALTY_POLICY_START else 0


def daily_report_entries(
    db: Any, chat_id: int, day: date, tz: ZoneInfo, daily_target: int | DailyTargets = 100,
    *, penalty_flags: dict[int, bool] | None = None,
    only_user_id: int | None = None, goal_history: dict[date, int] | None = None,
    penalty_history: dict[date, tuple[bool, bool]] | None = None,
    progression: dict[int, Progress] | None = None,
) -> list[tuple[int, tuple[str, int, int, int, int, bool, bool]]]:
    """(имя, повторы, видео, ручные видео, цель, override, дубликат).

    Цель на день зависит только от *завершённых* предыдущих дней начиная с
    первой записи участника. Текущий незавершённый день не порождает штраф.
    """
    targets = daily_target if isinstance(daily_target, DailyTargets) else db.daily_targets(daily_target)
    end_utc = datetime.combine(
        day + timedelta(days=1), datetime.min.time(), tzinfo=tz
    ).astimezone(timezone.utc).isoformat()
    video_rows = db.conn.execute(
        """
        SELECT m.user_id, m.display_name, v.count, v.is_manual, v.sent_at_utc
        FROM video_counts v
        JOIN members m ON m.chat_id=v.chat_id AND m.user_id=v.user_id
        WHERE v.chat_id=? AND v.sent_at_utc<?
        ORDER BY m.display_name COLLATE NOCASE, m.user_id, v.sent_at_utc
        """,
        (chat_id, end_utc),
    ).fetchall()
    members: dict[int, dict] = {}
    for user_id, name, count, manual, timestamp in video_rows:
        video_day = datetime.fromisoformat(timestamp).astimezone(tz).date()
        member = members.setdefault(user_id, {"name": name, "first": video_day, "days": {}})
        member["first"] = min(member["first"], video_day)
        member["name"] = name
        totals = member["days"].setdefault(video_day, [0, 0, 0, False])
        totals[0] += count
        totals[1] += 1
        totals[2] += manual
    for user_id, name, override_day, override_count in db.daily_overrides_until(chat_id, day):
        member = members.setdefault(user_id, {"name": name, "first": override_day, "days": {}})
        member["name"] = name
        member["first"] = min(member["first"], override_day)
        totals = member["days"].setdefault(override_day, [0, 0, 0, False])
        totals[0] = override_count
        totals[3] = True
    for user_id, name, duplicate_day in db.duplicate_penalty_days(chat_id, day):
        member = members.setdefault(user_id, {"name": name, "first": duplicate_day, "days": {}})
        member["first"] = min(member["first"], duplicate_day)
        member.setdefault("duplicate_days", set()).add(duplicate_day)
    modes = db.penalty_modes_until(chat_id, day)
    result = []
    for user_id, member in sorted(members.items(), key=lambda item: (item[1]["name"].casefold(), item[0])):
        if only_user_id is not None and user_id != only_user_id:
            continue
        total_xp = 0
        current_day = member["first"]
        goal = targets.on(current_day)
        penalized = False
        duplicate_days = member.get("duplicate_days", set())
        while current_day <= day:
            base = targets.on(current_day)
            mode = modes.get((user_id, current_day), modes.get((0, current_day), "auto"))
            duplicate = current_day in duplicate_days and mode != "off"
            if duplicate:
                goal = base * DUPLICATE_TARGET_MULTIPLIER
                penalized = False
            elif mode == "off":
                goal = base
                penalized = False
            elif mode == "on":
                previous_day = current_day - timedelta(days=1) if current_day > date.min else current_day
                goal = penalty_target(targets.on(previous_day), previous_day)
                penalized = True
            if goal_history is not None and user_id == only_user_id:
                goal_history[current_day] = goal
            if penalty_history is not None and user_id == only_user_id:
                penalty_history[current_day] = (penalized, duplicate)
            reps, videos, manual, overridden = member["days"].get(current_day, [0, 0, 0, False])
            if progression is not None:
                # Preserve XP before the policy change; afterwards use the actual daily goal.
                xp_target = goal if current_day >= XP_PENALTY_TARGET_START else base
                day_xp = calculate_xp(reps, xp_target)
                total_xp += day_xp
                if current_day == day:
                    progression[user_id] = Progress(total_xp, day_xp)
            if current_day == day:
                if penalty_flags is not None:
                    penalty_flags[user_id] = penalized
                result.append((user_id, (member["name"], reps, videos, manual, goal, overridden, duplicate)))
                break
            missed = not duplicate and reps < goal
            # A missed penalty day incurs a cash fine, then resets to the ordinary goal.
            # Older closed days keep the original repeat-penalty behavior.
            next_penalized = missed and (current_day < PENALTY_POLICY_START or not penalized)
            next_goal = penalty_target(base, current_day) if next_penalized else None
            current_day += timedelta(days=1)
            penalized = next_penalized
            goal = next_goal if next_goal is not None else targets.on(current_day)
    return result


def daily_report_rows(
    db: Any, chat_id: int, day: date, tz: ZoneInfo, daily_target: int | DailyTargets = 100
) -> list[tuple[str, int, int, int, int, bool, bool]]:
    return [row for _, row in daily_report_entries(db, chat_id, day, tz, daily_target)]


def group_debug_lines(db: Any, chat_id: int, day: date, tz: ZoneInfo, fallback: int, cash_fine: int) -> list[str]:
    targets = db.daily_targets(fallback)
    base = targets.on(day)
    group_mode = db.penalty_mode(chat_id, 0, day)
    modes = {"auto": "авто", "on": "включён", "off": "выключен"}
    lines = [
        f"🔎 <b>Диагностика группы — {day:%d.%m.%Y}</b>",
        f"🌍 Часовой пояс: {html.escape(tz.key)}",
        f"🎯 Базовая норма: <b>{base}</b>",
        f"🔥 Штраф за пропуск вчера: <b>{penalty_target(targets.on(day - timedelta(days=1)), day - timedelta(days=1))}</b>",
        f"🚫 Дубликат: <b>{base * DUPLICATE_TARGET_MULTIPLIER}</b> или {cash_fine} ₽",
        f"⚙️ Режим группы: {modes[group_mode]}",
        "", "📅 <b>История базовых норм (общая для бота)</b>",
    ]
    for effective, value in list(zip(targets.days, targets.values))[-12:]:
        lines.append(f"{effective:%d.%m.%Y} — {value}")
    lines.extend(["", "🔥 <b>Штрафные нормы на сегодня</b>"])
    flags: dict[int, bool] = {}
    entries = daily_report_entries(db, chat_id, day, tz, targets, penalty_flags=flags)
    penalized = [(uid, row) for uid, row in entries if flags[uid] or row[6]]
    if not penalized:
        lines.append("Ни у кого нет штрафной нормы.")
    for uid, (name, count, _, _, goal, _, duplicate) in penalized:
        reason = "дубликат ×5" if duplicate else "штрафная"
        lines.append(f"{html.escape(name)} — <b>{count}/{goal}</b> · {reason}")
    lines.extend(["", "👥 <b>Все участники</b>"])
    if not entries:
        lines.append("Пока нет участников с результатами.")
    for uid, (name, count, _, _, goal, _, duplicate) in entries:
        mode = db.penalty_mode(chat_id, uid, day)
        status = "✅" if count >= goal else "⏳"
        lines.append(f"{status} {html.escape(name)} — <b>{count}/{goal}</b> · {modes[mode]}")
    return lines


def personal_totals(
    db: Any, chat_id: int, user_id: int, day: date, tz: ZoneInfo,
) -> tuple[int, int]:
    """Current calendar week (Monday) and month, including today and overrides."""
    week_start = day - timedelta(days=day.weekday())
    month_start = day.replace(day=1)
    current = min(week_start, month_start)
    week = month = 0
    while current <= day:
        total = db.daily_user_total(chat_id, user_id, current, tz) or 0
        if current >= week_start:
            week += total
        if current >= month_start:
            month += total
        current += timedelta(days=1)
    return week, month


@dataclass(frozen=True)
class CalendarDay:
    day: date
    count: int
    goal: int
    penalized: bool
    duplicate: bool
    closed: bool
    cash_fine: int


@dataclass(frozen=True)
class PersonalStats:
    today: int
    week: int
    month: int
    total: int
    first_month: date
    months: tuple[tuple[date, int], ...]
    recent: tuple[tuple[date, int], ...]
    current_streak: int
    best_streak: int
    best_day: int
    average_active: float
    active_days: int
    elapsed_days: int
    selected: date
    average_videos_to_goal: float | None = None
    calendar: tuple[CalendarDay, ...] = ()
    penalty_days_month: int = 0
    penalty_days_total: int = 0
    met_days: int = 0
    missed_days: int = 0
    cash_fine_month: int = 0
    progress: Progress = Progress()


def shift_month(day: date, offset: int) -> date:
    year, month = divmod(day.year * 12 + day.month - 1 + offset, 12)
    return date(year, month + 1, 1)


def personal_stats(
    db: Any, chat_id: int, user_id: int, today: date, tz: ZoneInfo,
    selected: date | None = None, *, daily_target: int = 100, cash_fine: int = 500,
) -> PersonalStats:
    """Group-local history. Daily overrides replace video totals; no future days."""
    end = datetime.combine(today + timedelta(days=1), datetime.min.time(), tzinfo=tz).astimezone(timezone.utc)
    days: dict[date, int] = {}
    video_days: dict[date, list[int]] = {}
    overridden_days: set[date] = set()
    for raw, count in db.conn.execute(
        "SELECT sent_at_utc,count FROM video_counts WHERE chat_id=? AND user_id=? AND sent_at_utc<? ORDER BY sent_at_utc, message_id",
        (chat_id, user_id, end.isoformat()),
    ):
        day = datetime.fromisoformat(raw).astimezone(tz).date()
        days[day] = days.get(day, 0) + count
        video_days.setdefault(day, []).append(count)
    for raw, count in db.conn.execute(
        "SELECT day,count FROM daily_overrides WHERE chat_id=? AND user_id=? AND day<=?",
        (chat_id, user_id, today.isoformat()),
    ):
        day = date.fromisoformat(raw)
        days[day] = count
        overridden_days.add(day)

    # Reuse the report engine once for all dates, including duplicate-only users.
    goals: dict[date, int] = {}
    penalties: dict[date, tuple[bool, bool]] = {}
    progression: dict[int, Progress] = {}
    daily_report_entries(db, chat_id, today, tz, daily_target,
                         only_user_id=user_id, goal_history=goals, penalty_history=penalties,
                         progression=progression)
    this_month = today.replace(day=1)
    first_month = min(goals, default=today).replace(day=1)
    selected = min(this_month, max(first_month, (selected or today).replace(day=1)))
    month_totals: dict[date, int] = {}
    for day, count in days.items():
        month = day.replace(day=1)
        month_totals[month] = month_totals.get(month, 0) + count
    months = []
    for offset in range(6):
        month = shift_month(selected, -offset)
        if month < first_month:
            break
        months.append((month, month_totals.get(month, 0)))

    active = sorted(day for day, count in days.items() if count > 0)
    streak = best = 0
    previous = None
    for day in active:
        streak = streak + 1 if previous is not None and day - previous == timedelta(days=1) else 1
        best = max(best, streak)
        previous = day
    # Today is still open: yesterday's active streak remains alive until midnight.
    current = streak if previous in (today, today - timedelta(days=1)) else 0
    selected_end = min(today, shift_month(selected, 1) - timedelta(days=1))
    recent = tuple((selected_end - timedelta(days=offset), days.get(selected_end - timedelta(days=offset), 0))
                   for offset in range(6, -1, -1))
    calendar = tuple(
        CalendarDay(day, days.get(day, 0), goal, *penalties[day], day < today,
                    day_cash_fine(day, days.get(day, 0), goal, *penalties[day], cash_fine) if day < today else 0)
        for day, goal in sorted(goals.items()) if selected <= day <= selected_end
    )
    videos_to_goal = []
    for day, counts in video_days.items():
        goal = goals.get(day)
        if not selected <= day <= selected_end or day in overridden_days or not goal:
            continue
        cumulative = 0
        for index, count in enumerate(counts, 1):
            cumulative += count
            if cumulative >= goal:
                videos_to_goal.append(index)
                break
    average_videos = sum(videos_to_goal) / len(videos_to_goal) if videos_to_goal else None
    week_start = today - timedelta(days=today.weekday())
    total = sum(days.values())
    return PersonalStats(
        days.get(today, 0), sum(count for day, count in days.items() if day >= week_start),
        month_totals.get(selected, 0), total, first_month, tuple(months), recent,
        current, best, max(days.values(), default=0), total / len(active) if active else 0.0,
        sum(selected <= day <= selected_end for day in active), (selected_end - selected).days + 1,
        selected, average_videos, calendar,
        sum(item.penalized or item.duplicate for item in calendar),
        sum(penalized or duplicate for penalized, duplicate in penalties.values()),
        sum(item.closed and item.count >= item.goal for item in calendar),
        sum(item.closed and item.count < item.goal for item in calendar),
        sum(item.cash_fine for item in calendar),
        progression.get(user_id, Progress()),
    )


def personal_text(week: int, month: int) -> str:
    week_text = f"{week:,}".replace(",", " ")
    month_text = f"{month:,}".replace(",", " ")
    return (
        "💪 <b>Моя статистика</b>\n\n"
        f"За неделю: <b>{week_text}</b>\n"
        f"За месяц: <b>{month_text}</b>"
    )


def today_text(day: date, rows: list[tuple[str, int, int, int, int, bool, bool]],
               *, progression: list[Progress] | None = None) -> str:
    """Today's progress against each participant's effective daily goal."""
    lines = [f"🏋️ <b>Отжимания за {day:%d.%m.%Y}</b>", ""]
    if not rows:
        lines.append("Пока нет зарегистрированных участников с результатами.")
    for index, (name, count, _, _, goal, _, _) in enumerate(rows):
        # Floor instead of rounding: a full bar must mean the goal is met.
        filled = min(10, max(0, count * 10 // goal)) if goal > 0 else 10
        bar = "█" * filled + "░" * (10 - filled)
        progress = progression[index] if progression is not None else None
        label = html.escape(name)
        if progress is not None:
            label = f"{html.escape(progress.rank.icon)} {label} · LVL {progress.level}"
        lines.extend([f"{label} — <b>{count}/{goal}</b>", f"<code>{bar}</code>"])
        if progress is not None:
            lines.append(f"⭐ +{progress.today_xp} XP сегодня")
        lines.append("")
    return "\n".join(lines).rstrip()


def level_up_text(entries: list[tuple[int, tuple[str, int, int, int, int, bool, bool]]],
                  progression: dict[int, Progress]) -> str:
    lines = []
    for uid, row in entries:
        progress = progression[uid]
        if progress.level > progress.previous_level:
            rank = progress.rank
            lines.append(f"🎉 <b>{html.escape(row[0])}</b> — LVL {progress.level}!")
            old_rank = rank_for_level(progress.previous_level)
            if old_rank != rank:
                lines.append(f"   {html.escape(old_rank.icon)} {html.escape(old_rank.title)} → "
                             f"<b>{html.escape(rank.icon)} {html.escape(rank.title)}</b>")
                lines.append("   Грудные официально повысили квалификацию.")
            else:
                lines.append(f"   {html.escape(rank.icon)} {html.escape(rank.title)}")
    return "\n".join(["🎮 <b>Повышение уровня!</b>", *lines]) if lines else ""


def report_text(
    day: date, rows: list[tuple[str, int, int, int, int, bool, bool]], target: int = 100,
    cash_fine: int = 500, *, next_goals: list[tuple[int, bool]] | None = None,
    next_base: int | None = None, penalty_flags: list[bool] | None = None,
    progression: list[Progress] | None = None,
) -> str:
    """Итог ЗАКРЫТОГО дня; использовать для /yesterday и cron, не для /stats."""
    lines = [
        f"🏋️ <b>Итоги за {day:%d.%m.%Y}</b>",
        f"🎯 Обычная норма: <b>{target}</b> отжиманий", "",
    ]
    for index, (name, count, videos, manual, goal, overridden, duplicate) in enumerate(rows):
        status = "✅" if count >= goal else "❌"
        suffix = f" · ✍️ {manual} вручную" if manual else ""
        if overridden:
            suffix += " · 🛠️ скорректировано"
        lines.append(
            f"{status} <b>{html.escape(name)}</b> — {count}/{goal} · 🎥 {videos}{suffix}"
        )
        if duplicate:
            lines.append(f"   🚫 Дубликат: норма ×5 — <b>{goal}</b>")
            if count < goal:
                lines.append(f"   💸 Денежный штраф: <b>{day_cash_fine(day, count, goal, False, True, cash_fine)} ₽</b>")
            else:
                lines.append("   ✅ Норма ×5 выполнена, денежного штрафа нет.")
        else:
            penalized = penalty_flags[index] if penalty_flags is not None else goal != target
            if penalized:
                lines.append(f"   🔥 Штрафная норма этого дня: <b>{goal}</b>")
            if count < goal:
                cash_due = penalized and day >= PENALTY_POLICY_START
                if cash_due:
                    lines.append(f"   💸 Денежный штраф: <b>{day_cash_fine(day, count, goal, penalized, False, cash_fine)} ₽</b>")
                fallback_goal = (next_base if next_base is not None else target) if cash_due else penalty_target(target, day)
                tomorrow_goal, tomorrow_duplicate = next_goals[index] if next_goals is not None else (fallback_goal, False)
                if (next_base is not None and tomorrow_goal == next_base or cash_due and next_goals is None) and not tomorrow_duplicate:
                    lines.append(f"   ℹ️ На {day + timedelta(days=1):%d.%m} обычная норма: <b>{tomorrow_goal}</b>")
                else:
                    lines.append(
                        f"   🚨 На {day + timedelta(days=1):%d.%m} назначена норма: "
                        f"<b>{tomorrow_goal}</b>"
                    )
        if progression is not None:
            progress = progression[index]
            cost = progress.next_level_cost
            filled = progress.level_xp * 10 // cost
            bar = "🟦" * filled + "⬜" * (10 - filled)
            tenths = 1000 * progress.level_xp // cost
            percent = f"{tenths // 10},{tenths % 10}%"
            current = f"{progress.level_xp:,}".replace(",", " ")
            required = f"{cost:,}".replace(",", " ")
            remaining = f"{progress.remaining_xp:,}".replace(",", " ")
            lines.extend([
                f"   {html.escape(progress.rank.icon)} <b>LVL {progress.level}</b> · +{progress.today_xp} XP",
                f"   {bar}",
                f"   <b>{current} / {required} XP</b> · {percent}",
                f"   До LVL {progress.level + 1} — {remaining} XP",
                "",
            ])
    if not rows:
        lines.append("Пока нет зарегистрированных участников с результатами.")
    if any(manual for _, _, _, manual, _, _, _ in rows):
        lines += ["", "✍️ Ручные результаты можно перепроверить по видео."]
    if any(overridden for _, _, _, _, _, overridden, _ in rows):
        lines += ["", "🛠️ Итоги некоторых участников изменены владельцем."]
    return "\n".join(lines)


def help_text() -> str:
    return (
        "🏋️ <b>Команды PushUp Tracker</b>\n\n"
        "/start — информация о боте\n"
        "/help — список пользовательских команд\n"
        "/stats, /today — отжимания за сегодня\n"
        "/yesterday — подробные итоги вчера\n"
        "/me — профиль и статистика; ответом на сообщение — профиль участника\n"
        "/players — рейтинг XP и профили участников\n"
        "/rules — правила челленджа\n"
        "/myid — твой Telegram ID (в личке)\n\n"
        "Отправь видеокружочек с отжиманиями. Под ним появится карточка обработки. "
        "После первого успешного анализа или второй завершённой попытки есть 15 минут на изменения. "
        "Если первый анализ не удался, повтори его без ограничения по времени. Ручной ввод доступен после второго анализа. "
        f"Ручной ввод: не более {MAX_MANUAL_VIDEOS_PER_DAY} разных кружочков в сутки."
    )


def owner_private(chat_type: str, sender_id: int | None, owner_id: int) -> bool:
    return chat_type == "private" and sender_id == owner_id
