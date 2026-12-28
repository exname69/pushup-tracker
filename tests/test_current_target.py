import unittest
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from progression import Progress
from storage import Storage
from tracker_core import (
    daily_report_entries, group_debug_lines, personal_stats, report_text,
    setup_manual_storage, today_text,
)


class CurrentTargetTests(unittest.TestCase):
    def setUp(self):
        self.today = date(2026, 12, 28)
        self.yesterday = self.today - timedelta(days=1)
        self.tomorrow = self.today + timedelta(days=1)
        self.tz = ZoneInfo("UTC")

    def test_command_history_survives_restarts_and_config_changes(self):
        with TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "game.sqlite")
            with closing(Storage(path)) as db:
                # A database created by the previous version has no environment snapshot.
                db.record_daily_target(self.yesterday, 40, {self.yesterday: 40})
                db.record_daily_target(self.today, 40, {}, from_env=True)
                db.set_current_target(self.today, 50)
                self.assertEqual(db.daily_targets(40).on(self.yesterday), 40)
                self.assertEqual(db.daily_targets(40).on(self.today), 50)
            with closing(Storage(path)) as db:
                self.assertEqual(db.record_daily_target(self.today, 40, {}, from_env=True).on(self.today), 50)
                self.assertEqual(db.record_daily_target(self.tomorrow, 40, {}, from_env=True).on(self.tomorrow), 50)
                self.assertEqual(db.record_daily_target(self.tomorrow, 60, {}, from_env=True).on(self.tomorrow), 60)
                self.assertEqual(db.daily_targets(40).on(self.today), 50)
                # The command remains authoritative until the environment changes again.
                db.set_current_target(self.tomorrow, 55)
                self.assertEqual(db.record_daily_target(self.tomorrow, 60, {}, from_env=True).on(self.tomorrow), 55)
            with closing(Storage(path)) as db:
                future = self.tomorrow + timedelta(days=1)
                self.assertEqual(db.record_daily_target(future, 60, {}, from_env=True).on(future), 55)
                self.assertEqual(db.record_daily_target(future, 40, {}, from_env=True).on(future), 40)
                self.assertEqual(db.daily_targets(40).on(self.tomorrow), 55)

    def test_same_day_changes_and_historical_correction(self):
        with closing(Storage(":memory:")) as db:
            db.record_daily_target(self.today, 40, {}, from_env=True)
            db.set_current_target(self.today, 50)
            db.set_current_target(self.today, 60)
            for invalid in (0, -1, 100_001):
                with self.assertRaises(ValueError):
                    db.set_current_target(self.today, invalid)
            self.assertEqual(db.daily_targets(40).on(self.yesterday), 40)
            self.assertEqual(db.daily_targets(40).on(self.today), 60)
            db.set_historical_target(self.yesterday, 35, self.today, 40)
            self.assertEqual(db.daily_targets(40).on(self.yesterday), 35)
            self.assertEqual(db.daily_targets(40).on(self.today), 60)
            self.assertEqual(db.record_daily_target(self.tomorrow, 40, {}, from_env=True).on(self.tomorrow), 60)

    def test_live_reports_profiles_and_penalty_goals_use_current_target(self):
        with closing(Storage(":memory:")) as db:
            setup_manual_storage(db)
            db.record_daily_target(self.today, 40, {self.yesterday: 40}, from_env=True)
            db.register_chat(-1, "Game")
            db.register_chat(-2, "Other")
            message_id = 0

            def save(chat, user, day, count):
                nonlocal message_id
                message_id += 1
                db.save_video(chat, message_id, user, f"Player {user}", count,
                              datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc))

            for user, before, now in ((1, 40, 40), (2, 20, 100), (3, 40, 40)):
                save(-1, user, self.yesterday, before)
                save(-1, user, self.today, now)
            save(-2, 1, self.today, 50)
            with db.conn:
                db.conn.execute(
                    "INSERT INTO duplicate_videos VALUES (?,?,?,?,?,?)",
                    (-1, 99, 3, 5, self.today.isoformat(), datetime.now(timezone.utc).isoformat()),
                )
            before = {}
            daily_report_entries(db, -1, self.yesterday, self.tz, 40, progression=before)
            db.set_current_target(self.today, 50)
            today_xp = {}
            entries = daily_report_entries(db, -1, self.today, self.tz, 40, progression=today_xp)
            rows = dict(entries)
            self.assertEqual([rows[user][4] for user in (1, 2, 3)], [50, 100, 250])
            self.assertEqual(today_xp, {1: Progress(180, 80), 2: Progress(150, 100), 3: Progress(116, 16)})
            for user in (1, 2, 3):
                stats = personal_stats(db, -1, user, self.today, self.tz, daily_target=40)
                self.assertEqual(stats.progress, today_xp[user])
            self.assertIn("40/50", today_text(self.today, [row for _, row in entries],
                                               progression=[today_xp[uid] for uid, _ in entries]))
            report = report_text(self.today, [row for _, row in entries], 50,
                                 progression=[today_xp[uid] for uid, _ in entries])
            self.assertIn("+80 XP", report)
            self.assertIn("+100 XP", report)
            self.assertIn("Базовая норма: <b>50</b>",
                          "\n".join(group_debug_lines(db, -1, self.today, self.tz, 40, 500)))
            after = {}
            daily_report_entries(db, -1, self.yesterday, self.tz, 40, progression=after)
            self.assertEqual(before, after)
            other = {}
            self.assertEqual(dict(daily_report_entries(db, -2, self.today, self.tz, 40,
                                                      progression=other))[1][4], 50)
            self.assertEqual(other[1], Progress(100, 100))


if __name__ == "__main__":
    unittest.main()
