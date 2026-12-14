import ast
import asyncio
import json
import os
import sqlite3
import unittest
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import DeleteMessage
from bot import delete_applied_command, main, parse_target_history, process_startup_updates
from scripts.migrate_legacy_db import import_database, migrate
from storage import Storage
from tracker_core import create_pending_manual, daily_report_rows, process_manual_reply, report_text, setup_manual_storage


class CommandCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_delete_applied_command(self):
        message = SimpleNamespace(chat=SimpleNamespace(id=-100), message_id=42, delete=AsyncMock())
        await delete_applied_command(message)
        message.delete.assert_awaited_once_with()

    async def test_delete_failure_does_not_break_successful_command(self):
        message = SimpleNamespace(chat=SimpleNamespace(id=-100), message_id=42, delete=AsyncMock(
            side_effect=TelegramBadRequest(method=DeleteMessage(chat_id=-100, message_id=42),
                                           message="not enough rights")))
        with self.assertLogs("bot", level="WARNING"):
            await delete_applied_command(message)
        message.delete.assert_awaited_once_with()


class CommandResponseOrderTests(unittest.IsolatedAsyncioTestCase):
    def handler(self, name, **bindings):
        # Exercise the actual nested handler without polling Telegram.
        tree = ast.parse((Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8"))
        node = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == name)
        node.decorator_list = []
        ns = {"Message": object, "CallbackQuery": object, "delete_applied_command": delete_applied_command,
              "datetime": datetime, "tz": ZoneInfo("UTC"), "daily_target": 40, **bindings}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "<command-handler>", "exec"), ns)
        return ns[name]

    async def test_today_deletes_before_answer_even_if_delete_fails(self):
        for fail in (False, True):
            calls = []
            async def delete():
                calls.append("delete")
                if fail:
                    raise TelegramBadRequest(method=DeleteMessage(chat_id=-100, message_id=42),
                                             message="not enough rights")
            async def answer(*args, **kwargs):
                calls.append("answer")
            message = SimpleNamespace(chat=SimpleNamespace(id=-100), message_id=42,
                                      delete=delete, answer=answer)
            handler = self.handler("on_today", db=object(), daily_report_entries=lambda *args, **kwargs: [],
                                   today_text=lambda *args, **kwargs: "result")
            await handler(message)
            self.assertEqual(calls, ["delete", "answer"])

    async def test_me_deletes_before_rich_card(self):
        calls = []
        async def delete():
            calls.append("delete")
        async def send(card):
            calls.append("send")
            return SimpleNamespace(message_id=55)
        db = SimpleNamespace(register_personal_card=lambda *args: calls.append("register"))
        handler = self.handler("on_me", db=db, cash_fine=20000, bot=send,
                               personal_stats=lambda *args, **kwargs: object(),
                               render_personal_card=lambda *args, **kwargs: object(),
                               SendRichMessage=lambda **kwargs: kwargs, timezone=timezone)
        message = SimpleNamespace(chat=SimpleNamespace(id=-100, type="supergroup"),
                                  from_user=SimpleNamespace(id=7, is_bot=False, full_name="Test"),
                                  message_id=42, message_thread_id=None, reply_to_message=None, delete=delete)
        await handler(message)
        self.assertEqual(calls, ["delete", "send", "register"])

    async def test_me_reply_registers_viewer_not_profile_subject(self):
        calls = []
        viewer = SimpleNamespace(id=7, is_bot=False, full_name="Viewer")
        subject = SimpleNamespace(id=8, is_bot=False, full_name="Other")
        db = SimpleNamespace(member_name=lambda chat, uid: "Other",
                             register_personal_card=lambda *args: calls.append(("register", args[2])))
        async def send(card):
            calls.append(("send", card["rich_message"]))
            return SimpleNamespace(message_id=55)
        async def delete():
            calls.append(("delete",))
        handler = self.handler("on_me", db=db, cash_fine=20000, bot=send,
                               personal_stats=lambda db, chat, uid, *args, **kwargs: uid,
                               render_personal_card=lambda stats, uid, *args, **kwargs: (stats, uid),
                               SendRichMessage=lambda **kwargs: kwargs, timezone=timezone)
        message = SimpleNamespace(chat=SimpleNamespace(id=-100, type="supergroup"),
                                  from_user=viewer, reply_to_message=SimpleNamespace(from_user=subject),
                                  message_id=42, message_thread_id=None, delete=delete)
        await handler(message)
        self.assertEqual(calls, [("delete",), ("send", (8, 8)), ("register", 7)])

    async def test_players_deletes_before_sending_card(self):
        calls = []
        async def delete():
            calls.append("delete")
        async def send(card):
            calls.append("send")
            return SimpleNamespace(message_id=55)
        db = SimpleNamespace(register_personal_card=lambda *args: calls.append(args[2]))
        handler = self.handler("on_players", db=db, bot=send,
                               players_content=lambda *args: object(),
                               SendRichMessage=lambda **kwargs: kwargs, timezone=timezone)
        message = SimpleNamespace(chat=SimpleNamespace(id=-100, type="supergroup"),
                                  from_user=SimpleNamespace(id=7, is_bot=False),
                                  message_id=42, message_thread_id=None, delete=delete)
        await handler(message)
        self.assertEqual(calls, ["delete", "send", 7])

    async def test_browsing_card_is_owned_by_viewer_not_subject(self):
        import re
        viewer = SimpleNamespace(id=7, full_name="Viewer")
        message = SimpleNamespace(chat=SimpleNamespace(id=-100, type="supergroup"), message_id=55)
        db = SimpleNamespace(touch_personal_card=lambda chat, mid, uid, now: uid == 7,
                             member_name=lambda chat, uid: "Other" if uid == 8 else None)
        send = AsyncMock()
        handler = self.handler("on_me_callback", db=db, cash_fine=20000, bot=send,
                               access=SimpleNamespace(allowed=lambda *args: True),
                               re=re, date=date, timezone=timezone,
                               personal_stats=lambda db, chat, uid, *args, **kwargs: uid,
                               render_personal_card=lambda stats, uid, name, *args, **kwargs:
                                   (stats, uid, name, kwargs["page"], kwargs["players_page"]),
                               EditRichMessage=lambda **kwargs: kwargs,
                               players_content=lambda chat, today, page: ("list", page))
        query = SimpleNamespace(message=message, from_user=viewer,
                                data="me:8:2026-12-15:p:l0", answer=AsyncMock())
        await handler(query)
        self.assertEqual(send.await_args.args[0]["rich_message"], (8, 8, "Other", "profile", 0))
        query.data = "me:8:2026-12-15:l0"
        await handler(query)
        self.assertEqual(send.await_args.args[0]["rich_message"], (8, 8, "Other", "stats", 0))
        query.data = "players:0"
        await handler(query)
        self.assertEqual(send.await_args.args[0]["rich_message"], ("list", 0))
        send.reset_mock()
        query.from_user = SimpleNamespace(id=8, full_name="Other")
        query.data = "me:8:2026-12-15:p:l0"
        await handler(query)
        send.assert_not_awaited()
        self.assertTrue(query.answer.await_args.kwargs["show_alert"])
        query.from_user = viewer
        query.data = "me:999:2026-12-15:p:l0"
        await handler(query)
        send.assert_not_awaited()
        self.assertIn("не найден", query.answer.await_args.args[0])

    async def test_me_wrong_chat_keeps_command(self):
        handler = self.handler("on_me")
        message = SimpleNamespace(chat=SimpleNamespace(type="private"),
                                  from_user=SimpleNamespace(is_bot=False),
                                  answer=AsyncMock(), delete=AsyncMock())
        await handler(message)
        message.answer.assert_awaited_once()
        message.delete.assert_not_awaited()


class TargetHistoryTests(unittest.TestCase):
    def test_startup_publishes_yesterday_once_using_yesterdays_target(self):
        now = datetime(2026, 11, 25, 5, tzinfo=timezone.utc)
        with TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "old.sqlite3")
            with closing(Storage(path)) as db:
                db.register_chat(-1, "Test")
                with db.conn:
                    db.conn.execute("UPDATE chats SET first_seen_utc='2026-11-23T00:00:00+00:00'")
                db.save_video(-1, 1, 7, "Test", 30, now.replace(day=23))
            async def accept_yesterdays_video(dispatcher, bot, update):
                with closing(Storage(path)) as db:
                    db.save_video(-1, update.update_id, 7, "Test", 31, now.replace(day=24))
            settings = {
                "DB_PATH": path, "DAILY_TARGET": "40", "DAILY_TARGET_HISTORY": "2026-11-24=30",
                "REPORT_TIMEZONE": "Europe/Moscow", "BOT_TOKEN": "test", "OWNER_ID": "1",
                "ALLOWED_CHAT_IDS": "-1",
            }
            with patch.dict(os.environ, settings, clear=True), patch("bot.load_dotenv"), \
                 patch("bot.datetime", wraps=datetime) as clock, patch("bot.Bot") as client, \
                 patch("bot.Dispatcher.feed_update", new=accept_yesterdays_video), \
                 patch("bot.Dispatcher.start_polling", new_callable=AsyncMock):
                clock.now.side_effect = lambda tz: now.astimezone(tz)
                telegram = client.return_value.__aenter__.return_value
                telegram.get_webhook_info.side_effect = [SimpleNamespace(pending_update_count=n) for n in (1, 0)]
                telegram.get_updates.side_effect = [[SimpleNamespace(update_id=2)], []]
                sent = telegram.send_message
                asyncio.run(main())
                asyncio.run(main())
                sent.assert_awaited_once()
                self.assertIn("Обычная норма: <b>30</b>", sent.await_args.args[1])
                self.assertIn("✅ <b>Test</b> — 31/30", sent.await_args.args[1])

    def test_backlog_larger_than_telegram_batch_hands_new_arrivals_to_polling(self):
        bot, dispatcher = AsyncMock(), AsyncMock()
        bot.get_webhook_info.return_value.pending_update_count = 102
        updates = [SimpleNamespace(update_id=n) for n in range(1, 104)]
        bot.get_updates.side_effect = [updates[:100], updates[100:102], updates[102:]]
        asyncio.run(process_startup_updates(bot, dispatcher, ["message"]))
        self.assertEqual([call.args[1].update_id for call in dispatcher.feed_update.await_args_list],
                         list(range(1, 103)))
        self.assertEqual([(c.kwargs["offset"], c.kwargs["limit"]) for c in bot.get_updates.await_args_list],
                         [(None, 100), (101, 2), (103, 1)])

    def test_reports_survive_change_and_restart(self):
        day24, day25, day26 = (date(2026, 11, n) for n in (24, 25, 26))
        tz = ZoneInfo("Europe/Moscow")
        with TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "bot.sqlite3")
            with closing(Storage(path)) as db:
                setup_manual_storage(db)
                people = [("Fedor", 42, 53), ("Ts Pavel", 32, 54), ("Андрей", 31, 42),
                          ("Марк", 70, 50), ("Матвей Чигирин", 39, 25)]
                db.save_video(-1, 100, 1, "Fedor", 35, datetime(2026, 11, 23, 12, tzinfo=tz))
                for uid, (name, before, after) in enumerate(people, 1):
                    for day, value in ((day24, before), (day25, after)):
                        db.set_daily_override(-1, uid, name, day, value, 10)
                    if name in ("Ts Pavel", "Марк"):
                        for msg in (uid * 10, uid * 10 + 1):
                            db.create_video_job(-1, msg, uid, name, name, 5, 10,
                                                datetime(2026, 11, 24, 12, tzinfo=tz))
                            db.check_video_fingerprints(-1, msg, {"file_id": name}, tz)
                db.mark_report_sent(-1, day24)

            history = parse_target_history("2026-11-24=30,2026-11-25=40")
            for seed in (history, {}):
                with closing(Storage(path)) as db:
                    targets = db.record_daily_target(day26, 40, seed)
                    self.assertTrue(db.report_sent(-1, day24))
                    def goals(day):
                        return {r[0]: r[4] for r in daily_report_rows(db, -1, day, tz, targets)}
                    self.assertEqual(goals(day24), {"Fedor": 30, "Ts Pavel": 150, "Андрей": 30,
                                                    "Марк": 150, "Матвей Чигирин": 30})
                    self.assertEqual(set(goals(day25).values()), {40})
                    self.assertEqual(goals(day26), {name: 90 if after < 40 else 40 for name, _, after in people})
                    rows = daily_report_rows(db, -1, day24, tz)
                    report = report_text(day24, rows, targets.on(day24), 20000)
                    self.assertIn("Обычная норма: <b>30</b>", report)
                    self.assertEqual(report.count("20000 ₽"), 2)
                    self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM daily_targets").fetchone()[0], 2)

    def test_promised_penalty_is_preserved_across_target_change(self):
        tz = ZoneInfo("UTC")
        before, after = date(2026, 11, 24), date(2026, 11, 25)
        with closing(Storage(":memory:")) as db:
            setup_manual_storage(db)
            db.record_daily_target(before, 30, {})
            db.set_daily_override(-1, 1, "Test", before, 29, 10)
            targets = db.record_daily_target(after, 40, {})
            previous = report_text(before, daily_report_rows(db, -1, before, tz), targets.on(before))
            self.assertIn("На 25.11 назначена норма: <b>70</b>", previous)
            self.assertEqual(daily_report_rows(db, -1, after, tz)[0][4], 70)
            targets = db.record_daily_target(after, 100, {})
            self.assertEqual(targets.on(before), 30)
            self.assertEqual(targets.on(after), 100)
            today = report_text(after, daily_report_rows(db, -1, after, tz), targets.on(after))
            self.assertIn("Штрафная норма этого дня: <b>70</b>", today)
            self.assertIn("На 26.11 назначена норма: <b>210</b>", today)

    def test_first_day_reconfiguration_preserves_legacy_baseline(self):
        day = date(2026, 11, 25)
        with closing(Storage(":memory:")) as db:
            db.record_daily_target(day, 30, {})
            targets = db.record_daily_target(day, 40, {})
            self.assertEqual(targets.on(date(2026, 10, 1)), 30)
            self.assertEqual(targets.on(day), 40)


class MigrationTests(unittest.TestCase):
    def test_check_of_already_mounted_database_leaves_the_bot_running(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            data = root / "data"
            data.mkdir()
            with closing(Storage(str(data / "pushups.sqlite3"))) as db:
                db.save_video(-1, 1, 7, "A", 42, datetime.now(timezone.utc))
                container = {
                    "Config": {"WorkingDir": "/app", "Env": ["DB_PATH=./data/pushups.sqlite3"]},
                    "State": {"Status": "running", "Running": True},
                    "Mounts": [{"Type": "bind", "Source": str(data), "Destination": "/app/data"}],
                }
                with patch("scripts.migrate_legacy_db.subprocess.check_output",
                           side_effect=["bot-id", json.dumps([container])]), \
                     patch("scripts.migrate_legacy_db.subprocess.run") as command:
                    migrate(root)
                    command.assert_not_called()
                self.assertEqual(db.conn.execute("SELECT count FROM video_counts").fetchone(), (42,))

    def test_interrupted_legacy_manual_reply_can_be_retried(self):
        now = datetime.now(timezone.utc)
        with closing(Storage(":memory:")) as db:
            setup_manual_storage(db)
            create_pending_manual(db, -1, 1, 7, "A", now, created_at=now)
            db.conn.execute("""CREATE TRIGGER interrupt_close BEFORE DELETE ON pending_manual
                               BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
            with self.assertRaises(sqlite3.IntegrityError):
                process_manual_reply(db, -1, 1, 7, "42", now)
            self.assertIsNone(db.get_video_result(-1, 1))
            db.conn.execute("DROP TRIGGER interrupt_close")
            self.assertEqual(process_manual_reply(db, -1, 1, 7, "42", now).status, "accepted")
            self.assertEqual(db.conn.execute("SELECT count, is_manual, was_manual FROM video_counts").fetchall(),
                             [(42, 1, 1)])
            self.assertEqual(process_manual_reply(db, -1, 1, 7, "42", now).status, "not_found")

    def test_snapshot_includes_wal_and_cannot_overwrite_a_different_database(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "legacy.sqlite3"
            live = root / "pushups.sqlite3"
            with closing(Storage(str(source))) as db:
                db.conn.execute("PRAGMA wal_autocheckpoint=0")
                db.save_video(-1, 1, 7, "A", 42, datetime.now(timezone.utc))
                self.assertGreater(Path(str(source) + "-wal").stat().st_size, 0)
                for _ in range(2):
                    with TemporaryDirectory(dir=root) as stage:
                        import_database(source, live, Path(stage))
                with closing(sqlite3.connect(live)) as current, current:
                    self.assertEqual(current.execute("SELECT count FROM video_counts").fetchone(), (42,))
                    current.execute("UPDATE video_counts SET count=53")
                with TemporaryDirectory(dir=root) as stage, self.assertRaisesRegex(ValueError, "другая база"):
                    import_database(source, live, Path(stage))
                with closing(sqlite3.connect(live)) as current:
                    self.assertEqual(current.execute("SELECT count FROM video_counts").fetchone(), (53,))
                rescued, = root.glob("legacy-*.sqlite3")
                with closing(sqlite3.connect(rescued)) as copy:
                    self.assertEqual(copy.execute("SELECT count FROM video_counts").fetchone(), (42,))

    def test_failed_job_update_rolls_back_video_result(self):
        with closing(Storage(":memory:")) as db:
            setup_manual_storage(db)
            db.create_video_job(-1, 1, 1, "A", "file", 5, None, datetime.now(timezone.utc))
            db.conn.execute("""CREATE TRIGGER interrupt_finish BEFORE UPDATE OF state ON video_jobs
                               BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
            with self.assertRaises(sqlite3.IntegrityError):
                db.replace_video_result(-1, 1, 42, finish=True)
            self.assertIsNone(db.get_video_result(-1, 1))
            self.assertEqual(db.get_video_job(-1, 1).completed_attempts, 0)
            db.conn.execute("DROP TRIGGER interrupt_finish")
            db.replace_video_result(-1, 1, 42, finish=True)
            self.assertEqual(db.get_video_result(-1, 1), (42, False))
            self.assertEqual(db.get_video_job(-1, 1).state, "done")
            self.assertEqual(db.get_video_job(-1, 1).completed_attempts, 1)
