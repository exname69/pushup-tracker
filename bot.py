"""PushUp Tracker: Telegram-бот, отчёты, безопасный ручной ввод и диагностика."""
from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import sqlite3
import sys
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command
from aiogram.types import BotCommand, CallbackQuery, ChatMemberUpdated, Message
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from dotenv import load_dotenv

from rich_messages import EditRichMessage, SendRichMessage, render_personal_card, render_players_card
from storage import Storage
from progression import Progress
from tracker_core import (
    MANUAL_INPUT_TTL, MAX_MANUAL_COUNT, MANUAL_REVIEW_THRESHOLD,
    MAX_INVALID_MANUAL_ATTEMPTS, MAX_MANUAL_VIDEOS_PER_DAY, daily_report_rows,
    help_text, manual_input_error_message, owner_private, penalty_target, process_manual_reply, report_text,
    daily_report_entries, group_debug_lines, personal_stats, setup_manual_storage, today_text, level_up_text,
)
from vision import MAX_VIDEO_BYTES, MODEL_TIMEOUT_SECONDS, analyze_video
from video_workflow import VideoWorkflow

log = logging.getLogger(__name__)
MAX_DAILY_OVERRIDE = 100_000
DEBUG_GEMINI_MODEL = "gemini-3.5-flash-lite"
PUBLIC_COMMANDS = [
    BotCommand(command="today", description="Отжимания сегодня"),
    BotCommand(command="me", description="Игровой профиль и личная статистика"),
    BotCommand(command="players", description="Рейтинг и профили участников"),
    BotCommand(command="rules", description="Правила"),
]


def parse_id_list(raw: str, label: str) -> set[int]:
    result = set()
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            result.add(int(item))
        except ValueError as exc:
            raise ValueError(f"В {label} указан некорректный ID: {item!r}") from exc
    return result


def parse_target_history(raw: str) -> dict[date, int]:
    history = {}
    for entry in raw.split(","):
        if not entry.strip():
            continue
        try:
            effective, value = entry.strip().split("=")
            day = date.fromisoformat(effective.strip())
            target = int(value)
            if target <= 0 or day in history:
                raise ValueError
        except ValueError as exc:
            raise ValueError("DAILY_TARGET_HISTORY ожидает уникальные даты и положительные нормы в виде YYYY-MM-DD=30") from exc
        history[day] = target
    return history


class AccessControl:
    """Белые списки из .env с постоянными переопределениями в SQLite."""

    def __init__(self, db: Storage, owner_id: int) -> None:
        self.db = db
        self.owner_id = owner_id
        self.env_groups = parse_id_list(os.getenv("ALLOWED_CHAT_IDS", ""), "ALLOWED_CHAT_IDS")
        self.env_users = parse_id_list(os.getenv("ALLOWED_USER_IDS", ""), "ALLOWED_USER_IDS")
        with db.conn:
            db.conn.execute(
                """CREATE TABLE IF NOT EXISTS access_rules (
                    kind TEXT NOT NULL CHECK(kind IN ('group', 'user')),
                    target_id INTEGER NOT NULL,
                    enabled INTEGER NOT NULL CHECK(enabled IN (0, 1)),
                    PRIMARY KEY(kind, target_id)
                )"""
            )

    def allowed(self, kind: str, target_id: int) -> bool:
        if kind == "user" and target_id == self.owner_id:
            return True
        row = self.db.conn.execute(
            "SELECT enabled FROM access_rules WHERE kind=? AND target_id=?",
            (kind, target_id),
        ).fetchone()
        if row is not None:
            return bool(row[0])
        return target_id in (self.env_groups if kind == "group" else self.env_users)

    def set_allowed(self, kind: str, target_id: int, enabled: bool) -> None:
        if kind == "user" and target_id == self.owner_id and not enabled:
            raise ValueError("Нельзя запретить доступ владельцу")
        with self.db.conn:
            self.db.conn.execute(
                """INSERT INTO access_rules(kind,target_id,enabled) VALUES(?,?,?)
                   ON CONFLICT(kind,target_id) DO UPDATE SET enabled=excluded.enabled""",
                (kind, target_id, int(enabled)),
            )

    def list_allowed(self, kind: str) -> list[int]:
        baseline = self.env_groups if kind == "group" else (self.env_users | {self.owner_id})
        ids = set(baseline)
        for target_id, enabled in self.db.conn.execute(
            "SELECT target_id, enabled FROM access_rules WHERE kind=?", (kind,)
        ):
            if enabled:
                ids.add(target_id)
            else:
                ids.discard(target_id)
        return sorted(ids)


class AccessMiddleware(BaseMiddleware):
    def __init__(self, access: AccessControl) -> None:
        self.access = access
        self.leaving: set[int] = set()

    async def __call__(self, handler, event: Message, data: dict):
        chat = event.chat
        if chat.type == "private":
            if not event.from_user or not self.access.allowed("user", event.from_user.id):
                return None
        elif chat.type in ("group", "supergroup"):
            if not self.access.allowed("group", chat.id):
                if chat.id not in self.leaving:
                    self.leaving.add(chat.id)
                    try:
                        log.warning("Выход из неразрешённой группы %s (%s)", chat.id, chat.title)
                        await data["bot"].leave_chat(chat.id)
                    except Exception:
                        log.exception("Не удалось выйти из группы %s", chat.id)
                    finally:
                        self.leaving.discard(chat.id)
                return None
        else:
            return None
        return await handler(event, data)


async def refresh_correction_card(workflow: VideoWorkflow, db: Storage, chat_id: int, video_id: int) -> bool:
    """Only suppress a confirmation when the current result was rendered successfully."""
    if db.get_video_job(chat_id, video_id) is None:
        return False
    await workflow.refresh_widget(chat_id, video_id)
    return db.conn.execute(
        """SELECT 1 FROM video_jobs WHERE chat_id=? AND message_id=?
           AND widget_message_id IS NOT NULL AND widget_dirty=0""",
        (chat_id, video_id),
    ).fetchone() is not None


async def delete_correction_messages(
    bot: Bot, chat_id: int, video_id: int, *message_ids: int | None,
) -> None:
    """Best-effort cleanup; never remove the original video or undo a saved result."""
    for message_id in dict.fromkeys(message_ids):
        if message_id is None or message_id == video_id:
            continue
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
        except TelegramAPIError:
            log.warning("Не удалось удалить служебное сообщение chat=%s msg=%s", chat_id, message_id)


async def delete_applied_command(message: Message) -> None:
    """Best-effort deletion after applying a command, before sending its response."""
    try:
        await message.delete()
    except TelegramAPIError as exc:
        log.warning("Не удалось удалить команду chat=%s msg=%s: %s", message.chat.id, message.message_id, exc)


async def process_startup_updates(bot: Bot, dp: Dispatcher, allowed: list[str]) -> None:
    """Finish updates already queued in Telegram before publishing a missed midnight report."""
    remaining = (await bot.get_webhook_info()).pending_update_count
    offset = None
    while remaining > 0:
        updates = await bot.get_updates(offset=offset, limit=min(remaining, 100), timeout=0, allowed_updates=allowed)
        if not updates:
            return
        for update in updates:
            try:
                await dp.feed_update(bot, update)
            except Exception:
                # Match normal polling: a failed handler must not block the following updates.
                log.exception("Ошибка обработки накопленного обновления %s", update.update_id)
        remaining -= len(updates)
        offset = updates[-1].update_id + 1
    if offset is not None:
        # Confirm the processed batch. Any newer update returned here stays unconfirmed for polling.
        await bot.get_updates(offset=offset, limit=1, timeout=0, allowed_updates=allowed)


def debug_text(
    db: Storage, tz: ZoneInfo, daily_target: int, owner_id: int,
    access: AccessControl, scheduler: AsyncIOScheduler,
    started_at: datetime, db_path: str,
) -> str:
    """Диагностика только для владельца. Никаких ключей и токенов."""
    now = datetime.now(timezone.utc)
    deadline = now.isoformat()
    current_target = db.daily_targets(daily_target).on(now.astimezone(tz).date())
    counts = {
        "groups": db.conn.execute("SELECT COUNT(*) FROM chats").fetchone()[0],
        "members": db.conn.execute("SELECT COUNT(*) FROM members").fetchone()[0],
        "videos": db.conn.execute("SELECT COUNT(*) FROM video_counts").fetchone()[0],
        "manual": db.conn.execute("SELECT COUNT(*) FROM video_counts WHERE is_manual=1").fetchone()[0],
        "overrides": db.conn.execute("SELECT COUNT(*) FROM daily_overrides").fetchone()[0],
        "reports": db.conn.execute("SELECT COUNT(*) FROM reports").fetchone()[0],
        "pending_active": db.conn.execute(
            "SELECT COUNT(*) FROM pending_manual WHERE expires_at_utc>?", (deadline,)
        ).fetchone()[0],
        "pending_locked": db.conn.execute(
            "SELECT COUNT(*) FROM pending_manual WHERE invalid_attempts>=? AND expires_at_utc>?",
            (MAX_INVALID_MANUAL_ATTEMPTS, deadline),
        ).fetchone()[0],
        "high_manual_24h": db.conn.execute(
            "SELECT COUNT(*) FROM video_counts WHERE is_manual=1 AND count>=? AND sent_at_utc>=?",
            (MANUAL_REVIEW_THRESHOLD, (now - timedelta(hours=24)).isoformat()),
        ).fetchone()[0],
        "suspicious_24h": db.conn.execute(
            "SELECT COUNT(*) FROM manual_rejections WHERE created_at_utc>=?",
            ((now - timedelta(hours=24)).isoformat(),),
        ).fetchone()[0],
        "pending_expired": db.conn.execute(
            "SELECT COUNT(*) FROM pending_manual WHERE expires_at_utc<=? OR expires_at_utc IS NULL",
            (deadline,),
        ).fetchone()[0],
    }
    try:
        integrity = db.conn.execute("PRAGMA quick_check(1)").fetchone()[0]
    except sqlite3.DatabaseError:
        integrity = "ERROR"
    try:
        db_size = Path(db_path).stat().st_size
    except OSError:
        db_size = 0
    next_report = scheduler.get_job("daily_report")
    next_run = next_report.next_run_time if next_report is not None else None
    uptime = str(timedelta(seconds=int((now - started_at).total_seconds())))
    lines = [
        "🔎 <b>PushUp Tracker: /debug</b>",
        f"🕒 Сейчас: {now.astimezone(tz):%Y-%m-%d %H:%M:%S %Z}",
        f"⏱ Uptime: {uptime}",
        f"🐍 Python: {html.escape(sys.version.split()[0])}",
        f"🗄 SQLite: {sqlite3.sqlite_version} · quick_check: {html.escape(str(integrity))}",
        f"💾 DB: {db_size / 1024 / 1024:.2f} MiB",
        f"🌍 Часовой пояс: {html.escape(tz.key)}",
        f"🎯 Норма: {current_target}; штраф за пропуск сегодня: {penalty_target(current_target)}",
        f"⌛ Ручной ввод: 0–{MAX_MANUAL_COUNT}, "
        f"до {MAX_MANUAL_VIDEOS_PER_DAY} кружочков/сутки, "
        f"{MAX_INVALID_MANUAL_ATTEMPTS} ошибки до блокировки, "
        f"{int(MANUAL_INPUT_TTL.total_seconds() / 60)} минут",
        f"🤖 Gemini (группы): {html.escape(os.getenv('GEMINI_MODEL', DEBUG_GEMINI_MODEL))}",
        f"🧪 Gemini (личка): {html.escape(DEBUG_GEMINI_MODEL)}",
        f"🔑 Gemini API: {'настроен' if os.getenv('GEMINI_API_KEY') else 'не настроен'}",
        f"📅 Следующий отчёт: {next_run.astimezone(tz):%Y-%m-%d %H:%M %Z}" if next_run else "📅 Следующий отчёт: не запланирован",
        "",
        "📊 <b>База данных</b>",
        f"Групп: {counts['groups']}; участников: {counts['members']}",
        f"Обработанных кружочков: {counts['videos']} (вручную: {counts['manual']})",
        f"Корректировок: {counts['overrides']}; отправленных отчётов: {counts['reports']}",
        f"Ожидают ввода: {counts['pending_active']}; блокированы: {counts['pending_locked']}; "
        f"просрочены: {counts['pending_expired']}",
        f"🚩 Попыток ввода числа >{MAX_MANUAL_COUNT} за 24 ч: {counts['suspicious_24h']}",
        f"🔎 Ручных результатов от {MANUAL_REVIEW_THRESHOLD} за 24 ч: {counts['high_manual_24h']}",
        f"Разрешённых групп: {len(access.list_allowed('group'))}",
        f"Пользователей с доступом к личке: {len(access.list_allowed('user'))}",
    ]
    recent_rejections = db.conn.execute(
        """SELECT chat_id, user_id, rejected_count, created_at_utc
           FROM manual_rejections ORDER BY id DESC LIMIT 5"""
    ).fetchall()
    if recent_rejections:
        lines += ["", "🚩 <b>Последние отклонённые ручные числа</b>"]
        lines.extend(
            f"Группа <code>{chat_id}</code>; user <code>{user_id}</code>; "
            f"запрос {rejected}; {html.escape(when[:19])} UTC"
            for chat_id, user_id, rejected, when in recent_rejections
        )
    high_manual = db.conn.execute(
        """SELECT chat_id, user_id, count, sent_at_utc FROM video_counts
           WHERE is_manual=1 AND count>=?
           ORDER BY sent_at_utc DESC LIMIT 5""",
        (MANUAL_REVIEW_THRESHOLD,),
    ).fetchall()
    if high_manual:
        lines += ["", "🔎 <b>Последние высокие ручные результаты</b>"]
        lines.extend(
            f"Группа <code>{chat_id}</code>; user <code>{user_id}</code>; "
            f"{count} повторов; {html.escape(when[:19])} UTC"
            for chat_id, user_id, count, when in high_manual
        )
    last_report = db.conn.execute("SELECT MAX(sent_at_utc) FROM reports").fetchone()[0]
    if last_report:
        lines.append(f"Последний отправленный отчёт: {html.escape(last_report)}")
    details = db.conn.execute(
        """SELECT c.chat_id, c.title, COUNT(DISTINCT m.user_id)
           FROM chats c LEFT JOIN members m ON m.chat_id=c.chat_id
           GROUP BY c.chat_id, c.title ORDER BY c.chat_id LIMIT 10"""
    ).fetchall()
    if details:
        lines += ["", "👥 <b>Группы (первые 10)</b>"]
        lines.extend(
            f"{html.escape(title[:35])} (<code>{chat_id}</code>): {participants} уч."
            for chat_id, title, participants in details
        )
    return "\n".join(lines)


async def main() -> None:
    load_dotenv()
    token = os.getenv("BOT_TOKEN")
    if not token:
        raise RuntimeError("Укажите BOT_TOKEN в .env")
    tz = ZoneInfo(os.getenv("REPORT_TIMEZONE", "Europe/Zurich"))
    try:
        daily_target = int(os.getenv("DAILY_TARGET", "100"))
        cash_fine = int(os.getenv("CASH_FINE", "500"))
    except ValueError as exc:
        raise ValueError("DAILY_TARGET и CASH_FINE должны быть целыми числами") from exc
    if daily_target <= 0:
        raise ValueError("DAILY_TARGET должен быть больше нуля")
    try:
        owner_id = int(os.getenv("OWNER_ID", "0"))
    except ValueError as exc:
        raise ValueError("OWNER_ID должен быть числовым Telegram User ID") from exc
    if owner_id <= 0:
        raise RuntimeError("Укажите OWNER_ID в .env")
    db_path = os.getenv("DB_PATH", "./data/pushups.sqlite3")
    db = Storage(db_path)
    setup_manual_storage(db)
    db.record_daily_target(
        datetime.now(tz).date(), daily_target, parse_target_history(os.getenv("DAILY_TARGET_HISTORY", "")),
        from_env=True,
    )
    access = AccessControl(db, owner_id)
    dp = Dispatcher()
    dp.message.outer_middleware(AccessMiddleware(access))
    semaphore = asyncio.Semaphore(2)
    report_lock = asyncio.Lock()
    started_at = datetime.now(timezone.utc)
    rules_path = Path(os.getenv("RULES_PATH", str(Path(__file__).with_name("rules.txt"))))
    scheduler = AsyncIOScheduler(timezone=tz)

    def get_report(chat_id: int, day: date) -> str:
        targets = db.daily_targets(daily_target)
        penalty_flags: dict[int, bool] = {}
        progression: dict[int, Progress] = {}
        entries = daily_report_entries(db, chat_id, day, tz, targets, penalty_flags=penalty_flags,
                                       progression=progression)
        tomorrow = day + timedelta(days=1)
        next_rows = dict(daily_report_entries(db, chat_id, tomorrow, tz, targets))
        report = report_text(
            day, [row for _, row in entries], targets.on(day), cash_fine,
            next_goals=[(next_rows[uid][4], next_rows[uid][6]) for uid, _ in entries],
            next_base=targets.on(tomorrow),
            penalty_flags=[penalty_flags[uid] for uid, _ in entries],
            progression=[progression[uid] for uid, _ in entries],
        )
        celebration = level_up_text(entries, progression)
        return report + ("\n\n" + celebration if celebration else "")

    async with Bot(token=token) as bot:
        fallback_model = os.getenv("GEMINI_FALLBACK_MODEL", DEBUG_GEMINI_MODEL).strip() or DEBUG_GEMINI_MODEL
        workflow = VideoWorkflow(bot, db, access, tz, semaphore, fallback_model)
        dp.callback_query.register(workflow.on_callback, F.data.startswith("video:"))

        async def publish_yesterday() -> None:
            async with report_lock:
                yesterday = datetime.now(tz).date() - timedelta(days=1)
                for chat_id in db.chat_ids():
                    if not access.allowed("group", chat_id):
                        continue
                    first_seen = db.chat_first_seen(chat_id)
                    if first_seen is None or first_seen.astimezone(tz).date() > yesterday:
                        continue
                    if db.report_sent(chat_id, yesterday):
                        continue
                    try:
                        await bot.send_message(chat_id, get_report(chat_id, yesterday), parse_mode="HTML")
                    except Exception:
                        log.exception("Не удалось отправить отчёт в чат %s", chat_id)
                    else:
                        db.mark_report_sent(chat_id, yesterday)

        def purge_old_pending() -> None:
            """Очищать просроченные запросы и 90-дневные записи об отклонениях."""
            now = datetime.now(timezone.utc)
            threshold = (now - timedelta(days=1)).isoformat()
            history_threshold = (now - timedelta(days=90)).isoformat()
            with db.conn:
                db.conn.execute(
                    "DELETE FROM pending_manual WHERE expires_at_utc<? OR expires_at_utc IS NULL",
                    (threshold,),
                )
                db.conn.execute(
                    "DELETE FROM manual_rejections WHERE created_at_utc<?",
                    (history_threshold,),
                )

        @dp.my_chat_member()
        async def on_bot_membership(event: ChatMemberUpdated) -> None:
            if event.chat.type not in ("group", "supergroup"):
                return
            if event.new_chat_member.status not in ("member", "administrator"):
                return
            if not access.allowed("group", event.chat.id):
                log.warning("Бот добавлен в неразрешённую группу %s", event.chat.id)
                try:
                    await bot.leave_chat(event.chat.id)
                except Exception:
                    log.exception("Не удалось выйти из группы %s", event.chat.id)

        @dp.message(Command("myid"))
        async def on_myid(message: Message) -> None:
            if message.chat.type == "private" and message.from_user:
                await delete_applied_command(message)
                await message.answer(
                    f"Твой Telegram ID: <code>{message.from_user.id}</code>", parse_mode="HTML"
                )

        @dp.message(Command("allowgroup", "denygroup", "allowuser", "denyuser", "access"))
        async def on_access_command(message: Message) -> None:
            if not owner_private(message.chat.type, message.from_user.id if message.from_user else None, owner_id):
                return
            command, *args = (message.text or "").split()
            command = command.split("@")[0].lstrip("/")
            if command == "access":
                groups = ", ".join(map(str, access.list_allowed("group"))) or "нет"
                users = ", ".join(map(str, access.list_allowed("user"))) or "нет"
                await delete_applied_command(message)
                await message.answer(f"🔐 Разрешённые группы:\n{groups}\n\n👤 Личный доступ:\n{users}")
                return
            if len(args) != 1:
                await message.answer(f"Использование: /{command} ID")
                return
            try:
                target_id = int(args[0])
            except ValueError:
                await message.answer("ID должен быть целым числом")
                return
            kind = "group" if command.endswith("group") else "user"
            if kind == "user" and target_id <= 0:
                await message.answer("User ID должен быть положительным")
                return
            if kind == "group" and target_id >= 0:
                await message.answer("ID группы должен быть отрицательным")
                return
            enabled = command.startswith("allow")
            try:
                access.set_allowed(kind, target_id, enabled)
            except ValueError as exc:
                await message.answer(str(exc))
                return
            label = "группа" if kind == "group" else "пользователь"
            if kind == "group" and not enabled:
                try:
                    await bot.leave_chat(target_id)
                except Exception:
                    log.info("Бот не смог выйти из группы %s (возможно, уже вышел)", target_id)
            await delete_applied_command(message)
            await message.answer(
                f"{'✅ Разрешено' if enabled else '⛔ Запрещено'}: {label} {target_id}"
            )

        @dp.message(Command("start"))
        async def on_start(message: Message) -> None:
            if message.chat.type in ("group", "supergroup"):
                db.register_chat(message.chat.id, message.chat.title or "Группа")
            await delete_applied_command(message)
            await message.answer(
                "🏋️ Пришлите видеокружочек с отжиманиями. Я посчитаю повторы.\n"
                "После первого успешного анализа или второй завершённой попытки есть 15 минут на изменения.\n"
                "Если первый анализ не удался, повтори его без ограничения по времени. Ручной ввод доступен после повторного анализа.\n"
                f"Ручной ввод: до {MAX_MANUAL_VIDEOS_PER_DAY} разных кружочков в сутки.\n"
                "Под кружочком появятся статус обработки и кнопки изменения результата и повторного анализа.\n"
                f"Дневная норма: {db.daily_targets(daily_target).on(datetime.now(tz).date())}. "
                f"Отчёт — в 00:00 ({tz.key}).\n"
                "Список команд: /help"
            )

        @dp.message(Command("help"))
        async def on_help(message: Message) -> None:
            if message.chat.type in ("group", "supergroup"):
                db.register_chat(message.chat.id, message.chat.title or "Группа")
            text = help_text()
            await delete_applied_command(message)
            await message.answer(text, parse_mode="HTML")

        @dp.message(Command("rules"))
        async def on_rules(message: Message) -> None:
            try:
                rules = rules_path.read_text(encoding="utf-8").strip()
            except OSError:
                log.exception("Не удалось прочитать файл правил: %s", rules_path)
                await message.answer("⚠️ Файл правил недоступен. Сообщите администратору.")
                return
            if not rules:
                await message.answer("⚠️ Правила пока не заполнены.")
                return
            current_target = db.daily_targets(daily_target).on(datetime.now(tz).date())
            variables = {
                "DAILY_TARGET": str(current_target),
                "REPORT_TIMEZONE": tz.key,
                "PENALTY_TARGET": str(penalty_target(current_target)),
                "CASH_FINE": str(cash_fine),
            }
            rules = re.sub(
                r"\{(DAILY_TARGET|REPORT_TIMEZONE|PENALTY_TARGET|CASH_FINE)\}",
                lambda match: variables[match.group(1)], rules,
            )
            await delete_applied_command(message)
            for offset in range(0, len(rules), 4000):
                await message.answer(rules[offset:offset + 4000], parse_mode=None)

        @dp.message(Command("stats", "today"))
        async def on_today(message: Message) -> None:
            day = datetime.now(tz).date()
            progression: dict[int, Progress] = {}
            entries = daily_report_entries(db, message.chat.id, day, tz, daily_target, progression=progression)
            text = today_text(day, [row for _, row in entries],
                              progression=[progression[uid] for uid, _ in entries])
            await delete_applied_command(message)
            await message.answer(text, parse_mode="HTML")

        async def expire_personal_cards() -> None:
            for chat_id, message_id in db.expired_personal_cards(datetime.now(timezone.utc)):
                try:
                    await bot.delete_message(chat_id=chat_id, message_id=message_id)
                except (TelegramBadRequest, TelegramForbiddenError) as exc:
                    # Already removed, too old, or missing permissions: no endless retries.
                    log.warning("Не удалось удалить /me chat=%s msg=%s: %s", chat_id, message_id, exc)
                except TelegramAPIError:
                    log.warning("Временная ошибка удаления /me chat=%s msg=%s", chat_id, message_id)
                    continue
                db.forget_personal_card(chat_id, message_id)

        def players_content(chat_id: int, today: date, page: int = 0):
            progression: dict[int, Progress] = {}
            entries = daily_report_entries(db, chat_id, today, tz, daily_target, progression=progression)
            return render_players_card(
                [(uid, row[0], progression[uid]) for uid, row in entries], today, page,
            )

        @dp.message(Command("players"))
        async def on_players(message: Message) -> None:
            if not message.from_user or message.from_user.is_bot:
                return
            if message.chat.type not in ("group", "supergroup"):
                await message.answer("Используй /players в группе челленджа.")
                return
            today = datetime.now(tz).date()
            content = players_content(message.chat.id, today)
            await delete_applied_command(message)
            card = await bot(SendRichMessage(
                chat_id=message.chat.id, message_thread_id=message.message_thread_id,
                rich_message=content,
            ))
            db.register_personal_card(message.chat.id, card.message_id, message.from_user.id, datetime.now(timezone.utc))

        @dp.message(Command("me"))
        async def on_me(message: Message) -> None:
            if not message.from_user or message.from_user.is_bot:
                return
            if message.chat.type not in ("group", "supergroup"):
                await message.answer("Используй /me в группе челленджа.")
                return
            today = datetime.now(tz).date()
            viewer = message.from_user
            reply = message.reply_to_message
            user = reply.from_user if reply else viewer
            if user is None or user.is_bot:
                await message.answer("Ответь командой /me на сообщение участника.")
                return
            if user.id != viewer.id and db.member_name(message.chat.id, user.id) is None:
                await message.answer("У этого участника пока нет статистики в данной группе.")
                return
            stats = personal_stats(db, message.chat.id, user.id, today, tz, daily_target=daily_target, cash_fine=cash_fine)
            content = render_personal_card(stats, user.id, user.full_name, today, page="profile")
            await delete_applied_command(message)
            card = await bot(SendRichMessage(
                chat_id=message.chat.id, message_thread_id=message.message_thread_id,
                rich_message=content,
            ))
            db.register_personal_card(message.chat.id, card.message_id, viewer.id, datetime.now(timezone.utc))

        @dp.callback_query(F.data.startswith("me:") | F.data.startswith("players:"))
        async def on_me_callback(query: CallbackQuery) -> None:
            message = query.message
            data = query.data or ""
            match = re.fullmatch(r"me:([0-9]{1,20}):([0-9]{4}-[0-9]{2})(?:-([0-9]{2}))?(:p)?(?::l([0-9]{1,9}))?", data)
            catalog = re.fullmatch(r"players:([0-9]{1,9})", data)
            if not isinstance(message, Message) or (match is None and catalog is None):
                await query.answer("Карточка недоступна.", show_alert=True)
                return
            if message.chat.type not in ("group", "supergroup") or not access.allowed("group", message.chat.id):
                await query.answer("Карточка недоступна.", show_alert=True)
                return
            # The database stores the viewer who owns the message, not the profile being viewed.
            if not db.touch_personal_card(message.chat.id, message.message_id, query.from_user.id, datetime.now(timezone.utc)):
                await query.answer("Карточка чужая или устарела. Вызови /me или /players заново.", show_alert=True)
                return
            today = datetime.now(tz).date()
            if catalog is not None:
                content = players_content(message.chat.id, today, int(catalog.group(1)))
            else:
                user_id = int(match.group(1))
                if not 0 < user_id <= 2**63 - 1:
                    await query.answer("Карточка недоступна.", show_alert=True)
                    return
                name = db.member_name(message.chat.id, user_id)
                if name is None and user_id == query.from_user.id:
                    name = query.from_user.full_name
                if name is None:
                    await query.answer("Участник не найден в этой группе.", show_alert=True)
                    return
                try:
                    month = date.fromisoformat(match.group(2) + "-01")
                    selected_day = date.fromisoformat(match.group(2) + "-" + match.group(3)) if match.group(3) else None
                except ValueError:
                    await query.answer("Некорректная дата.", show_alert=True)
                    return
                stats = personal_stats(db, message.chat.id, user_id, today, tz, month,
                                       daily_target=daily_target, cash_fine=cash_fine)
                content = render_personal_card(
                    stats, user_id, name, today, selected_day,
                    page="profile" if match.group(4) else "stats",
                    players_page=int(match.group(5)) if match.group(5) is not None else None,
                )
            try:
                await bot(EditRichMessage(
                    chat_id=message.chat.id, message_id=message.message_id,
                    rich_message=content,
                ))
            except TelegramAPIError as exc:
                if "message is not modified" not in str(exc).lower():
                    log.warning("Не удалось обновить /me или /players chat=%s msg=%s: %s",
                                message.chat.id, message.message_id, exc)
                    await query.answer("Не удалось обновить карточку.", show_alert=True)
                    return
            await query.answer()

        @dp.message(Command("yesterday"))
        async def on_yesterday(message: Message) -> None:
            day = datetime.now(tz).date() - timedelta(days=1)
            text = get_report(message.chat.id, day)
            await delete_applied_command(message)
            await message.answer(text, parse_mode="HTML")

        @dp.message(Command("debug"))
        async def on_debug(message: Message) -> None:
            if message.chat.type in ("group", "supergroup"):
                day = datetime.now(tz).date()
                lines = group_debug_lines(db, message.chat.id, day, tz, daily_target, cash_fine)
                await delete_applied_command(message)
                chunk = ""
                for line in lines:
                    if chunk and len(chunk) + len(line) > 3800:
                        await message.answer(chunk, parse_mode="HTML")
                        chunk = ""
                    chunk += line + "\n"
                if chunk:
                    await message.answer(chunk, parse_mode="HTML")
                return
            if not owner_private(message.chat.type, message.from_user.id if message.from_user else None, owner_id):
                return
            text = debug_text(db, tz, daily_target, owner_id, access, scheduler, started_at, db_path)
            await delete_applied_command(message)
            await message.answer(text, parse_mode="HTML")

        @dp.message(Command("penalty", "settarget"))
        async def on_penalty_admin(message: Message) -> None:
            if not message.from_user or message.from_user.id != owner_id:
                await message.reply("🔒 Команда доступна только владельцу бота.")
                return
            if message.chat.type not in ("group", "supergroup"):
                await message.reply("Используй команду в нужной группе.")
                return
            command, *args = (message.text or "").split()
            command = command.split("@")[0].lstrip("/")
            today = datetime.now(tz).date()
            day = today
            try:
                if args and re.fullmatch(r"\d{4}-\d{2}-\d{2}", args[-1]):
                    day = date.fromisoformat(args.pop())
                if day > today:
                    raise ValueError("Дата не может быть в будущем")
                if command == "settarget":
                    if len(args) != 1:
                        raise ValueError("Укажи норму и, при необходимости, дату")
                    target = int(args[0])
                    if day == today:
                        previous_target = db.daily_targets(daily_target).on(today)
                        db.set_current_target(today, target)
                        log.info("Изменение текущей нормы: day=%s old=%s new=%s owner=%s",
                                 today, previous_target, target, owner_id)
                        await delete_applied_command(message)
                        await message.answer(
                            f"✅ Базовая норма с {today:%d.%m.%Y}: <b>{previous_target} → {target}</b>. "
                            "Изменение действует во всех группах и сохраняется после перезапуска. "
                            "Нормы за предыдущие дни сохранены. /today — актуальный результат.",
                            parse_mode="HTML",
                        )
                        return
                    db.set_historical_target(day, target, today, daily_target)
                    log.info("Коррекция исторической нормы: day=%s target=%s owner=%s", day, target, owner_id)
                    await delete_applied_command(message)
                    await message.answer(
                        f"✅ Историческая норма с {day:%d.%m.%Y}: <b>{target}</b>. "
                        "Действует до следующей даты изменения, текущая норма сохранена. "
                        "История общая для всех групп. /debug и /yesterday покажут пересчёт.",
                        parse_mode="HTML",
                    )
                    return
                if not args or args[0] not in ("on", "off", "auto"):
                    raise ValueError("Укажи on, off или auto")
                mode = args.pop(0)
                if len(args) == 1:
                    uid = 0 if args[0] == "all" else int(args[0])
                    if uid == 0 and args[0] != "all":
                        raise ValueError("Для всей группы используй all")
                elif not args and message.reply_to_message and message.reply_to_message.from_user:
                    user = message.reply_to_message.from_user
                    if user.is_bot:
                        raise ValueError("Ответь на сообщение участника, не бота")
                    uid = user.id
                else:
                    raise ValueError("Укажи all, USER_ID или ответь на сообщение участника")
                if not 0 <= uid < 2**63:
                    raise ValueError("Некорректный USER_ID")
                if uid and db.member_name(message.chat.id, uid) is None:
                    raise ValueError("Участник пока не зарегистрирован в статистике")
                db.set_penalty_mode(message.chat.id, uid, day, mode, owner_id)
            except ValueError as exc:
                await message.reply(
                    f"❌ {html.escape(str(exc))}\n\n"
                    "<code>/penalty off all [YYYY-MM-DD]</code>\n"
                    "<code>/penalty on USER_ID [YYYY-MM-DD]</code>\n"
                    "<code>/penalty auto</code> — ответом на сообщение\n"
                    "<code>/settarget 50</code> — базовая норма с сегодняшнего дня\n"
                    "<code>/settarget 30 2026-11-24</code> — историческая базовая норма",
                    parse_mode="HTML",
                )
                return
            name = "Все участники" if uid == 0 else db.member_name(message.chat.id, uid)
            descriptions = {
                "off": "Штрафы на этот день отключены, действует базовая норма. Дубликаты не засчитываются.",
                "on": "Штрафная норма принудительно назначена; дубликаты сохраняют приоритет ×5.",
                "auto": "Возвращён автоматический расчёт штрафов.",
            }
            log.info("Режим штрафов: chat=%s user=%s day=%s mode=%s owner=%s", message.chat.id, uid, day, mode, owner_id)
            await delete_applied_command(message)
            await message.answer(
                f"✅ <b>{html.escape(name or str(uid))}</b> · {day:%d.%m.%Y}\n"
                f"{descriptions[mode]}\n/debug — актуальные нормы.",
                parse_mode="HTML",
            )

        @dp.message(Command("setpushups", "clearpushups"))
        async def on_override_pushups(message: Message) -> None:
            """Владелец задаёт/удаляет дневную корректировку (как и раньше)."""
            if not message.from_user or message.from_user.id != owner_id:
                await message.reply("🔒 Команда доступна только владельцу бота.")
                return
            if message.chat.type not in ("private", "group", "supergroup"):
                return
            command, *args = (message.text or "").split()
            command = command.split("@")[0].lstrip("/")
            setting = command == "setpushups"
            chosen_day = datetime.now(tz).date()
            if args and re.fullmatch(r"\d{4}-\d{2}-\d{2}", args[-1]):
                try:
                    chosen_day = date.fromisoformat(args.pop())
                except ValueError:
                    await message.reply("❌ Неверная дата, нужен формат YYYY-MM-DD.")
                    return
            is_private = message.chat.type == "private"
            reply_user = (
                message.reply_to_message.from_user
                if not is_private and message.reply_to_message else None
            )
            if reply_user and getattr(reply_user, "is_bot", False):
                await message.reply("❌ Ответь на сообщение участника, а не бота.")
                return
            try:
                if is_private:
                    expected = 3 if setting else 2
                    if len(args) != expected:
                        raise ValueError("Неверное число аргументов")
                    chat_id, user_id = int(args[0]), int(args[1])
                    raw_count = args[2] if setting else None
                elif reply_user:
                    expected = 1 if setting else 0
                    if len(args) != expected:
                        raise ValueError("Неверное число аргументов")
                    chat_id, user_id = message.chat.id, reply_user.id
                    raw_count = args[0] if setting else None
                else:
                    expected = 2 if setting else 1
                    if len(args) != expected:
                        raise ValueError("Неверное число аргументов")
                    chat_id, user_id = message.chat.id, int(args[0])
                    raw_count = args[1] if setting else None
                if chat_id >= 0 or user_id <= 0:
                    raise ValueError("ID группы должен быть отрицательным, ID участника — положительным")
                count = None
                if setting:
                    if raw_count is None or not re.fullmatch(r"[0-9]{1,6}", raw_count):
                        raise ValueError("Количество должно быть целым неотрицательным числом")
                    count = int(raw_count)
                    if count > MAX_DAILY_OVERRIDE:
                        raise ValueError(f"Максимум — {MAX_DAILY_OVERRIDE}")
            except ValueError as exc:
                await message.reply(
                    f"❌ {html.escape(str(exc))}\n\n"
                    "<b>В ответ на сообщение в группе:</b>\n"
                    "<code>/setpushups 120 [YYYY-MM-DD]</code>\n"
                    "<code>/clearpushups [YYYY-MM-DD]</code>\n\n"
                    "<b>В группе по ID:</b>\n"
                    "<code>/setpushups USER_ID 120 [YYYY-MM-DD]</code>\n"
                    "<code>/clearpushups USER_ID [YYYY-MM-DD]</code>\n\n"
                    "<b>В личке:</b>\n"
                    "<code>/setpushups CHAT_ID USER_ID 120 [YYYY-MM-DD]</code>\n"
                    "<code>/clearpushups CHAT_ID USER_ID [YYYY-MM-DD]</code>",
                    parse_mode="HTML",
                )
                return
            if not is_private:
                db.register_chat(chat_id, message.chat.title or "Группа")
            elif chat_id not in db.chat_ids():
                await message.reply("❌ Группа не зарегистрирована в базе бота.")
                return
            display_name = reply_user.full_name if reply_user else db.member_name(chat_id, user_id)
            if display_name is None:
                try:
                    member = await bot.get_chat_member(chat_id, user_id)
                    if getattr(member.status, "value", member.status) in ("left", "kicked"):
                        raise ValueError("Пользователь не состоит в группе")
                    display_name = member.user.full_name
                except Exception:
                    await message.reply(
                        "❌ Не могу определить пользователя по ID. "
                        "Ответь командой на его сообщение в группе или укажи известный ID участника."
                    )
                    return
            if setting:
                db.set_daily_override(chat_id, user_id, display_name, chosen_day, count, message.from_user.id)
                action_text = f"🛠️ Установлено <b>{count}</b> отжиманий"
            else:
                deleted = db.clear_daily_override(chat_id, user_id, chosen_day)
                if not deleted:
                    await message.reply("ℹ️ На указанную дату корректировка отсутствует.")
                    return
                action_text = "✅ Корректировка удалена, снова учитываются видео"
            current = db.daily_user_total(chat_id, user_id, chosen_day, tz)
            detail = f"\n📊 Сейчас за день: <b>{current}</b>" if current is not None else ""
            log.info(
                "Дневная корректировка: command=%s chat=%s user=%s day=%s count=%s admin=%s",
                command, chat_id, user_id, chosen_day, count, message.from_user.id,
            )
            await delete_applied_command(message)
            await message.answer(
                f"{action_text}\n👤 {html.escape(display_name)}\n"
                f"📅 {chosen_day:%d.%m.%Y}{detail}\n"
                "ℹ️ Изменение учтётся в /stats и /yesterday.",
                parse_mode="HTML",
            )

        @dp.message(Command("force"))
        async def on_force(message: Message) -> None:
            if not message.from_user or message.from_user.id != owner_id:
                await message.reply("🔒 Команда доступна только владельцу бота.")
                return
            original = message.reply_to_message
            args = (message.text or "").split()[1:]
            if message.chat.type not in ("group", "supergroup") or not original or not original.video_note or not original.from_user or original.from_user.is_bot:
                await message.reply("Ответь командой /force 15 на исходный видеокружочек участника в группе.")
                return
            if len(args) != 1 or not re.fullmatch(r"[0-9]{1,6}", args[0]) or int(args[0]) > MAX_DAILY_OVERRIDE:
                await message.reply("❌ Укажи целое число от 0 до 100000: /force 15")
                return
            count = int(args[0])
            key = (message.chat.id, original.message_id)
            pending = db.conn.execute(
                "SELECT prompt_message_id FROM pending_manual WHERE chat_id=? AND video_message_id=?", key,
            ).fetchone()
            status, previous, sent_at = db.force_video_result(*key, original.from_user.id, count, owner_id)
            if status != "accepted":
                errors = {
                    "duplicate": "❌ Кружочек признан дубликатом. /force не засчитывает подтверждённые дубликаты.",
                    "not_found": "❌ Кружочек отсутствует в базе бота.",
                    "wrong_author": "❌ Автор кружочка не совпадает с записью в базе.",
                }
                await message.reply(errors[status])
                return
            day = sent_at.astimezone(tz).date()
            override_exists = db.conn.execute(
                "SELECT 1 FROM daily_overrides WHERE chat_id=? AND user_id=? AND day=?",
                (key[0], original.from_user.id, day.isoformat()),
            ).fetchone() is not None
            log.info("Принудительный результат: chat=%s message=%s user=%s previous=%s count=%s owner=%s",
                     *key, original.from_user.id, previous, count, owner_id)
            previous_text = str(previous) if previous is not None else "не засчитано"
            warning = ("\n⚠️ За этот день установлен итог через /setpushups. "
                       "Он имеет приоритет; /clearpushups вернёт подсчёт по видео.") if override_exists else ""
            await delete_correction_messages(
                bot, key[0], key[1], pending[0] if pending else None,
            )
            await delete_applied_command(message)
            card_updated = await refresh_correction_card(workflow, db, *key)
            if card_updated and not override_exists:
                return
            await message.answer(
                f"✅ <b>Результат кружочка исправлен</b>\n"
                f"👤 {html.escape(original.from_user.full_name)}\n"
                f"📅 {day:%d.%m.%Y}\n"
                f"💪 {previous_text} → <b>{count}</b>{warning}",
                parse_mode="HTML",
            )

        @dp.message(F.text, F.reply_to_message)
        async def on_manual_reply(message: Message) -> None:
            if not message.from_user or message.from_user.is_bot or not message.reply_to_message:
                return
            # Capture the ForceReply ID before the successful save deletes the pending row.
            pending = db.conn.execute(
                """SELECT video_message_id, prompt_message_id FROM pending_manual
                   WHERE chat_id=? AND (prompt_message_id=? OR video_message_id=?)""",
                (message.chat.id, message.reply_to_message.message_id, message.reply_to_message.message_id),
            ).fetchone()
            result = process_manual_reply(
                db, message.chat.id, message.reply_to_message.message_id,
                message.from_user.id, message.text, report_tz=tz,
            )
            if result.notify_owner:
                if result.status == "accepted":
                    owner_notice = (
                        f"🔎 Высокий ручной результат: user {message.from_user.id}, "
                        f"чат {message.chat.id}, ответ на сообщение {message.reply_to_message.message_id}: "
                        f"{result.count} повторов. Результат засчитан, но рекомендуется "
                        "проверить исходное видео (/debug показывает последние такие записи)."
                    )
                else:
                    owner_notice = (
                        f"🚩 Превышение лимита ручного ввода: user {message.from_user.id}, "
                        f"чат {message.chat.id}, запрос {message.reply_to_message.message_id}: "
                        f"{result.count} повторов. Максимум — {MAX_MANUAL_COUNT}. "
                        "Результат не засчитан. Случай записан в /debug."
                    )
                try:
                    await bot.send_message(owner_id, owner_notice)
                except Exception:
                    log.warning("Не удалось уведомить владельца о ручном вводе chat=%s user=%s",
                                message.chat.id, message.from_user.id)
            if result.status == "not_found":
                return
            if result.status == "forbidden":
                await message.reply("🔒 Количество может указать только автор кружочка.")
            elif result.status == "expired":
                await message.reply("⌛ Время ручного изменения истекло. Обратись к владельцу.")
            elif result.status == "busy":
                await message.reply("⏳ Ручной ввод доступен после завершения повторного анализа и только когда анализ не выполняется.")
            elif result.status in ("invalid", "too_large"):
                # Не сообщаем участнику порог и не различаем ошибки формата и превышение.
                # Внутренняя причина и подозрительное значение остаются в журнале владельца.
                await message.reply(manual_input_error_message(result.attempts_left))
            elif result.status == "locked":
                await message.reply(
                    f"🔒 После {MAX_INVALID_MANUAL_ATTEMPTS} ошибочных попыток ручной ввод "
                    "для этого кружочка заблокирован. Пришли новый кружочек или обратись к владельцу."
                )
            elif result.status == "daily_limit":
                await message.reply(
                    f"🛑 На сегодня исчерпан лимит: {MAX_MANUAL_VIDEOS_PER_DAY} "
                    "кружочка с ручным вводом. Отправь видео для распознавания "
                    "или обратись к владельцу."
                )
            elif result.status == "accepted":
                video_id = result.video_message_id
                if video_id is not None and await refresh_correction_card(workflow, db, message.chat.id, video_id):
                    prompt_id = pending[1] if pending and pending[0] == video_id else None
                    await delete_correction_messages(bot, message.chat.id, video_id, message.message_id, prompt_id)
                    return
                # Legacy results or Telegram edit failures still need visible confirmation.
                await message.reply(
                    f"✍️ <b>{html.escape(result.name)}</b>: <b>{result.count}</b> отжиманий — "
                    "указано вручную, можно перепроверить по видео.",
                    parse_mode="HTML",
                )

        @dp.message(F.video_note)
        async def on_video_note(message: Message) -> None:
            if message.chat.type == "private":
                # Диагностика видео в личке: не сохраняет статистику и не просит ручной ввод.
                note = message.video_note
                details = [
                    "🔎 <b>Gemini: диагностика видео</b>",
                    f"⏱ Таймаут модели: {MODEL_TIMEOUT_SECONDS} с",
                    f"🧠 Модель отладки: <code>{DEBUG_GEMINI_MODEL}</code>",
                    f"🎬 Длительность видео: {note.duration} с",
                    (f"💾 Размер: {note.file_size / (1024 * 1024):.2f} МБ"
                     if note.file_size is not None else "💾 Размер: неизвестен"),
                    f"📦 Локальный лимит файла: {MAX_VIDEO_BYTES / (1024 * 1024):.0f} МБ",
                    "🌐 Таймаут скачивания: 90 с",
                    "🧵 Одновременно анализируется до 2 видео",
                ]
                if note.file_size and note.file_size > MAX_VIDEO_BYTES:
                    details += ["❌ Файл превышает локальный лимит — анализ не выполнялся.",
                                "🧪 Результат не записан в статистику."]
                    await message.answer("\n".join(details), parse_mode="HTML")
                    return
                started = time.perf_counter()
                queue_seconds = download_seconds = analysis_seconds = None
                phase = "ожидание свободного слота"
                analysis = error = None
                try:
                    async with semaphore:
                        queue_seconds = time.perf_counter() - started
                        with tempfile.TemporaryDirectory(prefix="pushup-debug-") as tempdir:
                            target = Path(tempdir) / "note.mp4"
                            phase = "скачивание из Telegram"
                            download_started = time.perf_counter()
                            try:
                                await bot.download(note.file_id, destination=target, timeout=90)
                            finally:
                                download_seconds = time.perf_counter() - download_started
                            phase = "анализ Gemini"
                            analysis_started = time.perf_counter()
                            try:
                                analysis = await analyze_video(
                                    target, duration_seconds=note.duration, model_override=DEBUG_GEMINI_MODEL,
                                )
                            finally:
                                analysis_seconds = time.perf_counter() - analysis_started
                except Exception as exc:
                    error = exc
                    log.exception("Ошибка debug-анализа кружочка user=%s phase=%s",
                                  message.from_user.id if message.from_user else "unknown", phase)
                details.append("\n⏱ <b>Замеры времени</b>")
                if queue_seconds is not None:
                    details.append(f"⏳ Ожидание слота: {queue_seconds:.2f} с")
                if download_seconds is not None:
                    details.append(f"📥 Скачивание: {download_seconds:.2f} с")
                if analysis_seconds is not None:
                    details.append(f"🤖 Анализ Gemini: {analysis_seconds:.2f} с")
                details.append(f"🕒 Всего: {time.perf_counter() - started:.2f} с")
                if error is not None:
                    details.append(f"❌ Ошибка на этапе «{phase}» ({type(error).__name__}). Подробности — в логах.")
                elif analysis is None:
                    details.append("⚠️ Анализатор не вернул надёжный результат.")
                else:
                    details.append("\n💪 <b>Результат</b>")
                    details.append(f"Отжиманий: <b>{analysis.repetitions}</b>")
                    details.append(f"Неопределённость: {'⚠️ да' if analysis.uncertain else '✅ нет'}")
                    timestamps = analysis.completed_at_seconds
                    details.append(
                        "Моменты завершения: " + (
                            ", ".join(f"{timestamp:g} с" for timestamp in timestamps[:100])
                            + (f" …и ещё {len(timestamps) - 100}" if len(timestamps) > 100 else "")
                            if timestamps else "нет"
                        )
                    )
                    if analysis.requested_fps is not None:
                        details.append(f"🎞 Заданная частота выборки видео: {analysis.requested_fps} FPS")
                    if analysis.api_seconds is not None:
                        details.append(f"⚙️ Вызов Gemini API: {analysis.api_seconds:.2f} с")
                    details.append(
                        "⚠️ Gemini сообщил о неопределённости: результат не подтверждён."
                        if analysis.uncertain else "✅ Ответ анализатора получен."
                    )
                    details.append("\n🔢 <b>Использование токенов</b>")
                    usage = analysis.usage_metadata
                    token_fields = (
                        ("Вход", "prompt_token_count"),
                        ("Выход", "candidates_token_count"),
                        ("Thinking", "thoughts_token_count"),
                        ("Из кеша", "cached_content_token_count"),
                        ("Всего", "total_token_count"),
                    )
                    if usage:
                        for label, key in token_fields:
                            value = usage.get(key)
                            if value is not None:
                                details.append(f"{label}: {value:,}".replace(",", " "))
                    else:
                        details.append("Метаданные токенов не предоставлены Gemini API.")
                    if analysis.model:
                        details.append(f"🧠 Модель: {html.escape(analysis.model)}")
                    if analysis.finish_reason:
                        details.append(f"🛑 Причина завершения: {html.escape(analysis.finish_reason)}")
                details.append("🧪 Тестовый режим: результат не записан в статистику.")
                await message.answer("\n".join(details), parse_mode="HTML")
                return
            if message.chat.type not in ("group", "supergroup"):
                return
            await workflow.on_video(message)

        scheduler.add_job(
            publish_yesterday, "cron", hour=0, minute=0,
            id="daily_report", max_instances=1, coalesce=True,
        )
        scheduler.add_job(purge_old_pending, "interval", hours=1,
                          id="clean_manual_pending", max_instances=1, coalesce=True)
        scheduler.add_job(workflow.expire_actions, "interval", seconds=10,
                          id="close_video_actions", max_instances=1, coalesce=True)
        scheduler.add_job(expire_personal_cards, "interval", seconds=1,
                          id="expire_personal_cards", max_instances=1, coalesce=True)
        allowed_updates = dp.resolve_used_update_types()
        scheduler.start(paused=True)
        try:
            try:
                await bot.set_my_commands(PUBLIC_COMMANDS)
            except Exception:
                log.exception("Не удалось обновить список команд Telegram")
            await bot.delete_webhook(drop_pending_updates=False)
            await workflow.recover()
            await expire_personal_cards()
            await process_startup_updates(bot, dp, allowed_updates)
            await publish_yesterday()
            scheduler.resume()
            await dp.start_polling(bot, allowed_updates=allowed_updates)
        finally:
            scheduler.shutdown(wait=False)
            db.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(main())
