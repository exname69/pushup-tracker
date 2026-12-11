"""Rich HTML-карточки и методы Bot API для aiogram 3.24."""
from __future__ import annotations

import html
import os
import random
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from aiogram.methods.base import TelegramMethod
from aiogram.types import InlineKeyboardMarkup, Message, ReplyParameters
from aiogram.types.base import TelegramObject
from pydantic import Field

from storage import VideoJob
from tracker_core import PersonalStats, shift_month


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


PRAISE_PHRASES = (
    "Ой, Матвей, какой же ты невероятный молодец, даже сама Земля гордится, что ты сегодня от неё отжимался!",
    "Матвей, солнышко наше спортивное, каждое твоё отжимание — настоящий подарок человечеству!",
    "Матвей, ну что за чудо богатырское, даже гравитация сегодня восхищённо аплодирует тебе!",
    "Ой, Матвей, золотые ручки, как же нам всем повезло наблюдать такое великолепие!",
    "Матвей, дорогой наш атлет, после твоих отжиманий даже олимпийские чемпионы нервно записывают конспекты!",
    "Матвей, сокровище нашего чата, ты сегодня снова осчастливил нас своим бесценным спортивным подвигом!",
    "Ах, Матвей, какой ты у нас умничка, каждое твоё отжимание заслуживает отдельной церемонии награждения!",
    "Матвей, наш драгоценный чемпиончик, от твоих отжиманий у самой Вселенной слезятся глаза от гордости!",
    "Ой, Матвей, ты так чудесно отжался, что хочется немедленно объявить этот день национальным праздником!",
    "Матвей, жемчужина фитнеса, даже пол сегодня благодарен за возможность прикоснуться к твоим ладошкам!",
    "Матвей, свет очей нашего челленджа, твои отжимания — это чистейшее воплощение спортивного совершенства!",
    "Матвей, наш ненаглядный герой, мы бесконечно благодарны судьбе за каждый твой спортивный шедевр!",
)


def video_praise(job: VideoJob, result: tuple[int, bool] | None) -> str:
    """One stable, playful compliment per successful video; opt-in by user ID."""
    if (str(job.user_id) != os.getenv("PRAISE_USER_ID", "").strip()
            or job.state != "done" or result is None or result[0] <= 0):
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


def render_personal_card(stats: PersonalStats, user_id: int, name: str, today: date) -> InputRichMessage:
    """Compact native Rich HTML; monospace bars work across Telegram themes."""
    def number(value: int) -> str:
        return f"{value:,}".replace(",", " ")

    def month_name(day: date) -> str:
        return f"{MONTH_NAMES[day.month - 1]} {day.year}"

    def bar(value: int, maximum: int, width: int = 10) -> str:
        filled = max(1, round(value / maximum * width)) if value and maximum else 0
        return "█" * filled + "░" * (width - filled)

    def button(day: date, label: str) -> str:
        return (f'<tg-button type="callback_data" data="me:{user_id}:{day:%Y-%m}">'
                f'{html.escape(label)}</tg-button>')

    lines = [
        "<h3>🏋️ Личная статистика</h3>",
        f"<p><strong>{html.escape(name)}</strong> · {today:%d.%m.%Y}</p>",
        f"<p>Сегодня: <strong>{number(stats.today)}</strong> · Неделя: <strong>{number(stats.week)}</strong></p>",
        f"<p>{month_name(stats.selected)}: <strong>{number(stats.month)}</strong><br>"
        f"За всё время: <strong>{number(stats.total)}</strong></p>",
        "<h3>📊 История по месяцам</h3>",
    ]
    peak = max((count for _, count in stats.months), default=0)
    for month, count in stats.months:
        lines.append(f"<p>{month_name(month)} — <strong>{number(count)}</strong><br>"
                     f"<code>{bar(count, peak)}</code></p>")
    lines.append("<h3>📅 Последние 7 дней периода</h3>")
    peak = max((count for _, count in stats.recent), default=0)
    for day, count in stats.recent:
        lines.append(f"<p>{day:%d.%m} <code>{bar(count, peak, 8)}</code> <strong>{number(count)}</strong></p>")
    lines.extend([
        "<h3>🏆 Личные рекорды</h3>",
        f"<p>🔥 Текущая серия: <strong>{stats.current_streak}</strong> дн.<br>"
        f"⚡ Лучшая серия: <strong>{stats.best_streak}</strong> дн.<br>"
        f"🥇 Рекорд за день: <strong>{number(stats.best_day)}</strong><br>"
        f"📈 Среднее за активный день: <strong>{stats.average_active:.1f}</strong><br>"
        f"📆 Активных дней в месяце: <strong>{stats.active_days} из {stats.elapsed_days}</strong></p>",
        '<tg-button-row align="left">',
    ])
    if stats.selected > stats.first_month:
        previous = shift_month(stats.selected, -1)
        lines.append(button(previous, "◀ " + MONTH_NAMES[previous.month - 1]))
    if stats.selected < today.replace(day=1):
        following = shift_month(stats.selected, 1)
        lines.append(button(following, MONTH_NAMES[following.month - 1] + " ▶"))
    lines.append("</tg-button-row>" if len(lines) and lines[-1] != '<tg-button-row align="left">' else "")
    if lines[-1] == "":
        del lines[-2:]
    lines.extend(['<tg-button-row align="left">', button(stats.selected, "🔄 Обновить")])
    if stats.selected != today.replace(day=1):
        lines.append(button(today.replace(day=1), "Текущий месяц"))
    lines.append("</tg-button-row>")
    lines.append("<footer>Карточка удалится через 2 минуты без действий.</footer>")
    return InputRichMessage(html="\n".join(lines))
