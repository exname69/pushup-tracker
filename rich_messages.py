"""Rich HTML-карточки и методы Bot API для aiogram 3.24."""
from __future__ import annotations

import html
import os
import random
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram.methods.base import TelegramMethod
from aiogram.types import InlineKeyboardMarkup, Message, ReplyParameters
from aiogram.types.base import TelegramObject
from pydantic import Field

from storage import VideoJob
from tracker_core import PersonalStats, shift_month
from progression import Progress, next_rank


class InputRichMessage(TelegramObject):
    html: str
    skip_entity_detection: bool = True


class SendRichMessage(TelegramMethod[Message]):
    """Отправка rich-сообщения через метод sendRichMessage."""

    __api_method__ = "sendRichMessage"
    __returning__ = Message

    chat_id: int
    rich_message: InputRichMessage
    message_thread_id: int | None = None
    reply_parameters: ReplyParameters | None = None


class EditRichMessage(TelegramMethod[Message | bool]):
    """Обновление rich-сообщения с удалением старой inline-клавиатуры."""

    __api_method__ = "editMessageText"
    __returning__ = Message | bool

    chat_id: int
    message_id: int
    rich_message: InputRichMessage
    reply_markup: InlineKeyboardMarkup = Field(
        default_factory=lambda: InlineKeyboardMarkup(inline_keyboard=[])
    )


def processing_bar(frame: int, width: int = 10) -> str:
    """Indeterminate indicator: the model does not expose completion percentages."""
    span = 3
    travel = width - span
    position = frame % (2 * travel)
    start = min(position, 2 * travel - position)
    return "░" * start + "█" * span + "░" * (travel - start)


def load_praise_phrases(path: Path) -> tuple[str, ...]:
    """Load UTF-8 praise lines; a missing or empty file disables praise."""
    try:
        return tuple(line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip())
    except (OSError, UnicodeError):
        return ()


PRAISE_PHRASES = load_praise_phrases(Path(__file__).with_name("praise.txt"))


def video_praise(job: VideoJob, result: tuple[int, bool] | None) -> str:
    """One stable, playful compliment per successful video; opt-in by user ID."""
    if (str(job.user_id) != os.getenv("PRAISE_USER_ID", "").strip()
            or job.state != "done" or result is None or result[0] <= 0 or not PRAISE_PHRASES):
        return ""
    # Deterministic per video, including edits and restarts.
    phrase = random.Random(f"{job.chat_id}:{job.message_id}").choice(PRAISE_PHRASES)
    return f"<p>{html.escape(phrase)}</p>"


def render_video_card(
    job: VideoJob,
    result: tuple[int, bool] | None,
    tz: ZoneInfo,
    note: str = "",
    now: datetime | None = None,
    *, progress_frame: int = 0, duplicate_waived: bool = False,
) -> tuple[InputRichMessage, bool]:
    """Вернуть компактную карточку и признак доступности действий."""
    
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now должен содержать timezone")

    if job.state == "duplicate":
        if duplicate_waived:
            return InputRichMessage(html="<p>🚫 Этот кружок уже был прислан. Не засчитано. Штраф на этот день отключён владельцем.</p>"), False
        return InputRichMessage(html=(
            "<p>Этот кружок ты уже присылал, ты хотел всех наебать а наебали тебя, "
            "за такое у тебя х5 норма за сегодня, либо штраф, нехуй наебывать 😘😘😘</p>"
        )), False

    statuses = {
        "queued": "⏳ В очереди",
        "downloading": "📥 Скачиваю видео…",
        "analyzing": "🔍 Считаю отжимания…",
        "done": "✅ Готово",
        "failed": "⚠️ Ошибка обработки",
    }
    status = statuses[job.state]
    terminal = job.state in ("done", "failed")

    # После ручной правки показываем актуальный статус.
    if job.state == "done" and result is not None and result[1]:
        status = "✍️ Результат изменён"

    deadline = (
        datetime.fromisoformat(job.action_expires_at_utc)
        if job.action_expires_at_utc
        else None
    )
    if deadline is not None and deadline.tzinfo is None:
        # В storage поле имеет суффикс _utc: считаем naive-значение временем UTC.
        deadline = deadline.replace(tzinfo=timezone.utc)

    expired = bool(job.actions_closed or (deadline is not None and now >= deadline))
    if expired:
        summary = f"💪 Отжимания: <strong>{result[0]}</strong>" if result is not None else "💪 Отжимания: не засчитано"
        return InputRichMessage(html=f"<p>{summary}</p>" + video_praise(job, result)), False
    actions_open = terminal
    manual_open = actions_open and job.completed_attempts >= 2 and deadline is not None

    # Компактная карточка с индикатором активности, без фиктивных процентов.
    lines = [
        "<h3>💪 Отжимания</h3>",
        f"<p><strong>{html.escape(job.display_name)}</strong></p>",
        f"<p>{status}</p>",
    ]

    if not terminal:
        bar = "░" * 10 if job.state == "queued" else processing_bar(progress_frame)
        lines.append(f"<p><code>{bar}</code></p>")

    if result is not None:
        count, manual = result
        label = "Результат" if job.state == "done" else "Предыдущий результат"
        lines.append(f"<h3>{label}: {count}</h3>")
        if manual and job.state != "done":
            lines.append("<footer>Указан вручную</footer>")

    praise = video_praise(job, result)
    if praise:
        lines.append(praise)

    if job.state == "failed":
        error = job.error or "Не удалось распознать отжимания."
        lines.append(f"<footer>{html.escape(error)}</footer>")
        if job.completed_attempts < 2:
            lines.append("<footer>Повтори анализ, чтобы открыть ручной ввод.</footer>")

    if note:
        lines.append(f"<footer>{html.escape(note)}</footer>")

    if actions_open:
        lines.append('<tg-button-row align="left">')
        if manual_open:
            label = "Ввести вручную" if result is None else "Изменить"
            lines.append(
                '<tg-button type="callback_data" style="primary" '
                f'data="video:manual:{job.message_id}">✏️ {label}</tg-button>'
            )
        lines.extend([
            '<tg-button type="callback_data" '
            f'data="video:retry:{job.message_id}">🔄 Повторить</tg-button>',
            "</tg-button-row>",
        ])
        if deadline is not None:
            lines.append(f"<footer>Доступно до {deadline.astimezone(tz):%d.%m %H:%M}</footer>")

    return InputRichMessage(html="\n".join(lines)), actions_open


MONTH_NAMES = ("Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
               "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь")


PLAYERS_PAGE_SIZE = 8


def render_players_card(players: list[tuple[int, str, Progress]], today: date,
                        page: int = 0) -> InputRichMessage:
    """Ranked group-local catalog; stable ordering for tied experience."""
    players = sorted(players, key=lambda p: (-p[2].total_xp, p[1].casefold(), p[0]))
    last_page = max(0, (len(players) - 1) // PLAYERS_PAGE_SIZE)
    page = max(0, min(page, last_page))
    start = page * PLAYERS_PAGE_SIZE
    lines = ["<h2>🏆 Спортики</h2>", f"<p>Участников: {len(players)} · Рейтинг по XP</p>"]
    if not players:
        lines.append("<p>Пока нет участников с результатами.</p>")
    for index, (uid, name, progress) in enumerate(players[start:start + PLAYERS_PAGE_SIZE], start + 1):
        rank = progress.rank
        label = f"{index}. {rank.icon} {name} · LVL {progress.level}"
        total = f"{progress.total_xp:,}".replace(",", " ")
        lines.extend([
            '<tg-button-row align="left">',
            f'<tg-button type="callback_data" data="me:{uid}:{today.isoformat()}:p:l{page}">{html.escape(label)}</tg-button>',
            "</tg-button-row>",
            f"<p>{html.escape(rank.title)} · <strong>{total} XP</strong></p>",
        ])
    if last_page:
        lines.append('<tg-button-row align="center">')
        if page:
            lines.append(f'<tg-button type="callback_data" data="players:{page - 1}">◀</tg-button>')
        if page < last_page:
            lines.append(f'<tg-button type="callback_data" data="players:{page + 1}">▶</tg-button>')
        lines.extend(["</tg-button-row>", f"<p>Страница {page + 1} / {last_page + 1}</p>"])
    lines.append("<footer>Карточка удалится через 2 минуты без действий.</footer>")
    return InputRichMessage(html="\n".join(lines))


def render_personal_card(
    stats: PersonalStats, user_id: int, name: str, today: date, selected_day: date | None = None,
    *, page: str = "stats", players_page: int | None = None,
) -> InputRichMessage:
    """Native Rich HTML calendar with date callbacks and personal records."""
    def number(value: int) -> str:
        return f"{value:,}".replace(",", " ")

    def month_name(day: date) -> str:
        return f"{MONTH_NAMES[day.month - 1]} {day.year}"

    catalog_suffix = f":l{players_page}" if players_page is not None else ""

    def button(day: date, label: str, style: str = "", *, exact: bool = False) -> str:
        value = day.isoformat() if exact else f"{day:%Y-%m}"
        attr = f' style="{style}"' if style else ""
        return (f'<tg-button type="callback_data"{attr} data="me:{user_id}:{value}{catalog_suffix}">'
                f'{html.escape(label)}</tg-button>')

    last_day = shift_month(stats.selected, 1) - timedelta(days=1)
    if selected_day is None or selected_day.replace(day=1) != stats.selected:
        selected_day = min(today, last_day)
    selected_day = min(selected_day, today, last_day)
    calendar = {item.day: item for item in stats.calendar}

    def tabs() -> list[str]:
        prefix = f"me:{user_id}:{selected_day.isoformat()}"
        profile_style = ' style="primary"' if page == "profile" else ""
        stats_style = ' style="primary"' if page == "stats" else ""
        rows = [
            '<tg-button-row align="center">',
            f'<tg-button type="callback_data"{profile_style} data="{prefix}:p{catalog_suffix}">🎮 Профиль</tg-button>',
            f'<tg-button type="callback_data"{stats_style} data="{prefix}{catalog_suffix}">📊 Статистика</tg-button>',
            "</tg-button-row>",
        ]
        if players_page is not None:
            rows.extend(['<tg-button-row align="center">',
                         f'<tg-button type="callback_data" data="players:{players_page}">◀ Все участники</tg-button>',
                         "</tg-button-row>"])
        return rows

    if page == "profile":
        progress = stats.progress
        rank = progress.rank
        following = next_rank(progress.level)
        width = 10
        filled = progress.level_xp * width // progress.next_level_cost
        bar = "🟦" * filled + "⬜" * (width - filled)
        tenths = 1000 * progress.level_xp // progress.next_level_cost
        percent = f"{tenths // 10},{tenths % 10}%"
        profile = [
            f"<h1>{html.escape(rank.icon)} LVL {progress.level}</h1>",
            f"<h3>{html.escape(rank.title)}</h3>",
            f"<p>{html.escape(name)}</p>",
            "<hr/>",
            f"<p>Прогресс уровня · <strong>{percent}</strong><br>"
            f"{bar}<br>"
            f"<strong>{number(progress.level_xp)} / {number(progress.next_level_cost)} XP</strong></p>",
            "<table bordered compact>"
            '<tr><td align="center">⭐ Всего XP</td><td align="center">⚡ Сегодня</td></tr>'
            f'<tr><td align="center"><strong>{number(progress.total_xp)} XP</strong></td>'
            f'<td align="center"><strong>+{number(progress.today_xp)} XP</strong></td></tr>'
            "</table>",
            f"<p>До LVL {progress.level + 1}: <strong>{number(progress.remaining_xp)} XP</strong></p>",
        ]
        if following is not None:
            profile.extend([
                "<hr/>",
                f"<p>Следующее звание · LVL {following.level}<br>"
                f"<strong>{html.escape(following.icon)} {html.escape(following.title)}</strong></p>",
            ])
        profile.extend([*tabs(), "<footer>Карточка удалится через 2 минуты без действий.</footer>"])
        return InputRichMessage(html="\n".join(profile))

    lines = [
        "<h3>🏋️ Личная статистика</h3>",
        f"<p><strong>{html.escape(name)}</strong> · {today:%d.%m.%Y}</p>",
        f"<p>Сегодня: <strong>{number(stats.today)}</strong> · Неделя: <strong>{number(stats.week)}</strong></p>",
        f"<p>{month_name(stats.selected)}: <strong>{number(stats.month)}</strong><br>"
        f"За всё время: <strong>{number(stats.total)}</strong></p>",
        f"<h3>📅 {month_name(stats.selected)}</h3>",
    ]
    navigation = []
    if stats.selected > stats.first_month:
        previous = shift_month(stats.selected, -1)
        navigation.append(button(previous, "◀ " + MONTH_NAMES[previous.month - 1]))
    if stats.selected < today.replace(day=1):
        following = shift_month(stats.selected, 1)
        navigation.append(button(following, MONTH_NAMES[following.month - 1] + " ▶"))
    if navigation:
        lines.extend(['<tg-button-row align="center">', *navigation, "</tg-button-row>"])
    lines.append("<table compact><tr>" + "".join(f"<th>{label}</th>" for label in ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")) + "</tr>")
    start = stats.selected - timedelta(days=stats.selected.weekday())
    for offset in range(0, (last_day - start).days + 1, 7):
        cells = []
        for column in range(7):
            day = start + timedelta(days=offset + column)
            if day.month != stats.selected.month:
                cells.append("<td></td>")
                continue
            item = calendar.get(day)
            if item is None:
                cells.append(f'<td align="center">{day.day}</td>')
                continue
            penalty = item.penalized or item.duplicate
            marker = "🔥" if penalty else ""
            if day == selected_day:
                marker += "▸"
            style = "" if penalty or not item.closed else ("success" if item.count >= item.goal else "danger")
            if day == selected_day:
                style = "primary"
            cells.append(f'<td align="center">{button(day, marker + str(day.day), style, exact=True)}<br>{number(item.count)}</td>')
        lines.append("<tr>" + "".join(cells) + "</tr>")
    lines.append("</table>")
    lines.append("<p>🟢 Выполнено · 🔴 Не выполнено · 🔥 Штрафной день · ▸ Выбранный день</p>")
    item = calendar.get(selected_day)
    if item is None:
        lines.append(f"<p><strong>{selected_day:%d.%m.%Y}</strong> — нет данных</p>")
    else:
        status = "⏳ День ещё не завершён" if not item.closed else ("✅ Норма выполнена" if item.count >= item.goal else "❌ Норма не выполнена")
        kind = " · Дубликат ×5" if item.duplicate else (" · Штрафная норма" if item.penalized else "")
        lines.append(f"<p><strong>{item.day:%d.%m.%Y} — {number(item.count)}/{number(item.goal)}</strong><br>{status}{kind}</p>")
        if item.cash_fine:
            lines.append(f"<p>💸 Денежный штраф: <strong>{number(item.cash_fine)} ₽</strong></p>")
    average_videos = (f"{stats.average_videos_to_goal:.1f}".replace(".", ",")
                      if stats.average_videos_to_goal is not None else "—")
    lines.extend([
        "<h3>📊 Статистика месяца</h3>",
        f"<p>✅ Норма выполнена: <strong>{stats.met_days}</strong> дн.<br>"
        f"❌ Норма не выполнена: <strong>{stats.missed_days}</strong> дн.<br>"
        f"🔥 Штрафных дней: <strong>{stats.penalty_days_month}</strong><br>"
        f"💸 Денежные штрафы: <strong>{number(stats.cash_fine_month)} ₽</strong><br>"
        f"📆 Активных дней: <strong>{stats.active_days} из {stats.elapsed_days}</strong></p>",
        "<h3>🏆 Личные рекорды</h3>",
        f"<p>🥇 Рекорд за день: <strong>{number(stats.best_day)}</strong><br>"
        f"🔥 Текущая серия: <strong>{stats.current_streak}</strong> дн.<br>"
        f"⚡ Лучшая серия: <strong>{stats.best_streak}</strong> дн.<br>"
        f"📈 Среднее за активный день: <strong>{stats.average_active:.1f}</strong><br>"
        f"🎥 Среднее кружочков до нормы за месяц: <strong>{average_videos}</strong><br>"
        f"⚠️ Штрафных дней за всё время: <strong>{stats.penalty_days_total}</strong></p>",
        '<tg-button-row align="left">',
        button(selected_day, "🔄 Обновить", exact=True),
    ])
    if stats.selected != today.replace(day=1):
        lines.append(button(today, "📅 Текущий месяц", exact=True))
    lines.extend(["</tg-button-row>", *tabs(), "<footer>Карточка удалится через 2 минуты без действий.</footer>"])
    return InputRichMessage(html="\n".join(lines))
