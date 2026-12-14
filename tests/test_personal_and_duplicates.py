"""Personal totals and exact duplicate penalties (no live Telegram/Gemini)."""
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from rich_messages import render_personal_card
from storage import Storage
from tracker_core import daily_report_rows, personal_totals, personal_text, personal_stats, report_text, setup_manual_storage, today_text


class PersonalAndDuplicateTests(unittest.TestCase):
    def setUp(self):
        self.db = Storage(":memory:")
        setup_manual_storage(self.db)
        self.tz = ZoneInfo("Europe/Zurich")
        self.now = datetime(2026, 11, 24, 12, tzinfo=timezone.utc)
        self.chat = -100

    def tearDown(self):
        self.db.close()

    def job(self, message_id, user=7, chat=None, when=None):
        chat = self.chat if chat is None else chat
        self.db.create_video_job(chat, message_id, user, str(user), f"file-{message_id}", 20, 100, when or self.now)
        return chat, message_id

    def check(self, key, **fingerprints):
        return self.db.check_video_fingerprints(*key, fingerprints, self.tz)

    def test_personal_card_inactivity_and_owner(self):
        self.db.register_personal_card(self.chat, 42, 7, self.now)
        self.assertEqual(self.db.expired_personal_cards(self.now + timedelta(seconds=119)), [])
        self.assertFalse(self.db.touch_personal_card(self.chat, 42, 8, self.now + timedelta(seconds=119)))
        self.assertTrue(self.db.touch_personal_card(self.chat, 42, 7, self.now + timedelta(seconds=119)))
        self.assertEqual(self.db.expired_personal_cards(self.now + timedelta(seconds=120)), [])
        deadline = self.now + timedelta(seconds=239)
        self.assertEqual(self.db.expired_personal_cards(deadline), [(self.chat, 42)])
        self.assertFalse(self.db.touch_personal_card(self.chat, 42, 7, deadline))
        self.db.forget_personal_card(self.chat, 42)
        self.assertEqual(self.db.expired_personal_cards(deadline), [])

    def test_today_progress_bars_use_effective_goal_and_cap_at_full(self):
        rows = [
            ("A & B", 0, 0, 0, 40, False, False),
            ("Half", 20, 1, 0, 40, False, False),
            ("Almost", 39, 1, 0, 40, False, False),
            ("Exact", 40, 1, 0, 40, False, False),
            ("Over", 60, 1, 0, 40, False, False),
            ("Penalty", 40, 1, 0, 90, False, False),
        ]
        result = today_text(self.now.date(), rows)
        for name, ratio, bar in [
            ("A &amp; B", "0/40", "░░░░░░░░░░"),
            ("Half", "20/40", "█████░░░░░"),
            ("Almost", "39/40", "█████████░"),
            ("Exact", "40/40", "██████████"),
            ("Over", "60/40", "██████████"),
            ("Penalty", "40/90", "████░░░░░░"),
        ]:
            self.assertIn(f"{name} — <b>{ratio}</b>\n<code>{bar}</code>", result)
        self.assertIn("Пока нет", today_text(self.now.date(), []))

    def test_personal_totals_use_calendar_periods_and_overrides(self):
        for i, d, count in [(1, 1, 10), (2, 22, 20), (3, 23, 30), (4, 24, 40), (5, 25, 90)]:
            key = self.job(i, when=self.now.replace(day=d))
            self.db.replace_video_result(*key, count)
        self.db.set_daily_override(self.chat, 7, "7", date(2026, 11, 24), 50, 1)
        self.db.replace_video_result(*self.job(6, user=8), 100)
        self.assertEqual(personal_totals(self.db, self.chat, 7, self.now.date(), self.tz), (80, 110))
        self.assertEqual(personal_totals(self.db, self.chat, 99, self.now.date(), self.tz), (0, 0))
        self.assertIn("За неделю: <b>80</b>", personal_text(80, 110))

    def test_personal_history_streaks_and_zero_override(self):
        today = date(2026, 12, 7)
        for i, day, count in [
            (1, date(2026, 10, 31), 30),
            (2, date(2026, 12, 4), 20),
            (3, date(2026, 12, 5), 40),
            (4, date(2026, 12, 6), 50),
            (5, date(2026, 12, 8), 100),
        ]:
            when = datetime.combine(day, datetime.min.time(), tzinfo=self.tz)
            self.db.replace_video_result(*self.job(i, when=when), count)
        self.db.set_daily_override(self.chat, 7, "7", date(2026, 12, 4), 0, 1)
        self.db.replace_video_result(*self.job(6, user=8), 100)
        stats = personal_stats(self.db, self.chat, 7, today, self.tz)
        self.assertEqual((stats.today, stats.week, stats.month, stats.total), (0, 0, 90, 120))
        self.assertEqual([count for _, count in stats.months], [90, 0, 30])
        self.assertEqual((stats.current_streak, stats.best_streak, stats.best_day), (2, 2, 50))
        self.assertEqual((stats.active_days, stats.elapsed_days), (2, 7))
        self.assertEqual(stats.average_active, 40)
        self.assertEqual(stats.recent[-2], (date(2026, 12, 6), 50))
        older = personal_stats(self.db, self.chat, 7, today, self.tz, date(2026, 11, 1))
        self.assertEqual(older.month, 0)
        self.assertEqual(older.recent[-1], (date(2026, 11, 30), 0))
        self.assertEqual(older.total, 120)

    def test_average_videos_to_goal_excludes_extra_videos_and_overrides(self):
        today = date(2026, 12, 17)
        self.db.record_daily_target(date(2026, 12, 14), 40, {})
        days = [
            (14, [20, 20, 10]),  # reached ordinary goal in 2 videos
            (15, [10]),          # missed ordinary goal
            (16, [40, 30, 30, 5]),  # reached penalty goal 100 in 3 videos
            (17, [40]),          # reached ordinary goal in 1 video
        ]
        message_id = 100
        for day, counts in days:
            for index, count in enumerate(counts):
                message_id += 1
                when = datetime(2026, 12, day, 12, index, tzinfo=self.tz)
                self.db.replace_video_result(*self.job(message_id, when=when), count)
        stats = personal_stats(self.db, self.chat, 7, today, self.tz, daily_target=40)
        self.assertEqual(stats.average_videos_to_goal, 2.0)
        self.db.set_daily_override(self.chat, 7, "7", today, 40, 1)
        stats = personal_stats(self.db, self.chat, 7, today, self.tz, daily_target=40)
        self.assertEqual(stats.average_videos_to_goal, 2.5)
        self.assertIsNone(personal_stats(self.db, self.chat, 99, today, self.tz).average_videos_to_goal)

    def test_calendar_penalties_and_closed_day_cash(self):
        today = date(2026, 12, 19)
        self.db.record_daily_target(date(2026, 12, 14), 40, {})
        for d, count in [(14, 20), (15, 99), (16, 40), (17, 0), (18, 100), (19, 0)]:
            self.db.set_daily_override(self.chat, 7, "7", date(2026, 12, d), count, 1)
        stats = personal_stats(self.db, self.chat, 7, today, self.tz, daily_target=40)
        by_day = {item.day.day: item for item in stats.calendar}
        self.assertEqual([(i.day.day, i.goal) for i in stats.calendar],
                         [(14, 40), (15, 100), (16, 40), (17, 40), (18, 100), (19, 40)])
        self.assertEqual((stats.penalty_days_month, stats.penalty_days_total), (2, 2))
        self.assertEqual((stats.met_days, stats.missed_days, stats.cash_fine_month), (2, 3, 20000))
        self.assertEqual(by_day[15].cash_fine, 20000)
        self.assertEqual(by_day[18].cash_fine, 0)
        self.assertFalse(by_day[19].closed)
        self.assertEqual(by_day[19].cash_fine, 0)
        self.db.set_penalty_mode(self.chat, 7, date(2026, 12, 15), "off", 1)
        updated = personal_stats(self.db, self.chat, 7, today, self.tz, daily_target=40)
        self.assertEqual(updated.penalty_days_total, 1)
        self.assertEqual(updated.cash_fine_month, 0)

    def test_calendar_duplicate_only_history_and_month_navigation(self):
        self.check(self.job(1, user=8), file_id="same")
        self.assertTrue(self.check(self.job(2), file_id="same"))
        today = date(2026, 12, 1)
        stats = personal_stats(self.db, self.chat, 7, today, self.tz,
                               date(2026, 11, 1), cash_fine=750)
        self.assertEqual(stats.first_month, date(2026, 11, 1))
        first = stats.calendar[0]
        self.assertEqual(first.day, self.now.date())
        self.assertTrue(first.duplicate)
        self.assertEqual(first.cash_fine, 750)
        self.assertEqual(stats.cash_fine_month, 750)
        self.assertEqual(stats.penalty_days_total, stats.penalty_days_month + 1)
        self.assertGreaterEqual(stats.penalty_days_month, 1)
        content = render_personal_card(stats, 7, "A & B", today, first.day).html
        self.assertIn("A &amp; B", content)
        self.assertIn('data="me:7:2026-11-24"', content)
        self.assertIn('data="me:7:2026-12"', content)
        self.assertIn("Дубликат ×5", content)
        self.assertIn("750 ₽", content)
        self.assertIn("Текущий месяц", content)
        self.assertIn("Личные рекорды", content)
        self.assertIn("Штрафных дней за всё время", content)
        self.assertNotIn("Последние 7 дней", content)

    def test_calendar_empty_user(self):
        today = date(2026, 12, 19)
        stats = personal_stats(self.db, self.chat, 99, today, self.tz)
        self.assertEqual(stats.calendar, ())
        self.assertEqual((stats.penalty_days_total, stats.met_days, stats.missed_days), (0, 0, 0))
        content = render_personal_card(stats, 99, "New", today).html
        self.assertIn("нет данных", content)
        self.assertIn('data="me:99:2026-12-19"', content)

    def test_duplicate_id_is_rejected_but_original_retry_is_not(self):
        first = self.job(1)
        self.assertFalse(self.check(first, file_id="a", file_unique_id="unique"))
        self.assertFalse(self.check(first, file_unique_id="unique"))
        self.db.replace_video_result(*first, 25)
        duplicate = self.job(2)
        self.assertTrue(self.check(duplicate, file_id="b", file_unique_id="unique"))
        self.assertEqual(self.db.get_video_job(*duplicate).state, "duplicate")
        self.assertTrue(self.db.get_video_job(*duplicate).actions_closed)
        self.assertFalse(self.db.replace_video_result(*duplicate, 25))
        self.assertIsNone(self.db.get_video_result(*duplicate))
        self.assertTrue(self.check(duplicate, file_id="b"))
        self.assertEqual(personal_totals(self.db, self.chat, 7, self.now.date(), self.tz), (25, 25))

    def test_hash_alias_and_other_group(self):
        first = self.job(1)
        self.assertFalse(self.check(first, sha256="same"))
        duplicate = self.job(2, user=8)
        self.assertFalse(self.check(duplicate, file_unique_id="second"))
        self.assertTrue(self.check(duplicate, sha256="same"))
        self.assertTrue(self.check(self.job(3), file_unique_id="second"))
        self.assertFalse(self.check(self.job(4, chat=-200), sha256="same"))

    def test_cash_fine_once_per_day_without_carryover(self):
        original = self.job(1, user=8)
        self.check(original, file_id="same")
        for i in (2, 3):
            self.assertTrue(self.check(self.job(i), file_id="same"))
        day = self.now.date()
        rows = daily_report_rows(self.db, self.chat, day, self.tz, 100)
        self.assertEqual(rows, [("7", 0, 0, 0, 500, False, True)])
        report = report_text(day, rows, 100, 750)
        self.assertEqual(report.count("750 ₽"), 1)
        self.assertNotIn("назначена норма", report)
        tomorrow = daily_report_rows(self.db, self.chat, day + timedelta(days=1), self.tz, 100)
        self.assertEqual(tomorrow[0][4], 100)
        self.db.set_daily_override(self.chat, 7, "7", day, 500, 1)
        report = report_text(day, daily_report_rows(self.db, self.chat, day, self.tz), 100, 750)
        self.assertNotIn("750 ₽", report)
        self.assertIn("денежного штрафа нет", report)

    def test_penalty_applies_to_local_submission_date(self):
        self.check(self.job(1), file_id="same")
        late = datetime(2026, 11, 24, 23, 30, tzinfo=timezone.utc)
        self.assertTrue(self.check(self.job(2, when=late), file_id="same"))
        self.assertEqual(self.db.duplicate_penalty_days(self.chat, date(2026, 11, 24)), [])
        self.assertEqual(self.db.duplicate_penalty_days(self.chat, date(2026, 11, 25)), [(7, "7", date(2026, 11, 25))])

    def test_known_file_id_survives_restart_and_backfill(self):
        with TemporaryDirectory() as directory:
            path = str(Path(directory) / "db.sqlite")
            db = Storage(path)
            db.create_video_job(self.chat, 1, 7, "7", "old-file", 20, 100, self.now)
            db.close()
            db = Storage(path)
            try:
                db.create_video_job(self.chat, 2, 7, "7", "old-file", 20, 100, self.now)
                self.assertTrue(db.check_video_fingerprints(self.chat, 2, {"file_id": "old-file"}, self.tz))
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
