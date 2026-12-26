import unittest
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from progression import Progress, calculate_xp
from storage import Storage
from tracker_core import (
    daily_report_entries, personal_stats, report_text, setup_manual_storage, today_text,
)


class PenaltyXPTests(unittest.TestCase):
    def setUp(self):
        self.db = Storage(":memory:")
        self.addCleanup(self.db.close)
        setup_manual_storage(self.db)
        self.tz = ZoneInfo("UTC")
        self.before = date(2026, 12, 25)
        self.start = date(2026, 12, 26)
        self.after = date(2026, 12, 27)
        self.db.register_chat(-1, "Game")
        self.db.register_chat(-2, "Other")
        self.db.record_daily_target(self.start, 40, {self.before: 40})
        self.message_id = 0

    def save(self, day, count, chat=-1, user=7):
        self.message_id += 1
        self.db.save_video(chat, self.message_id, user, "Player", count,
                           datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc))

    def assert_progress(self, day, goal, today_xp, total_xp, chat=-1, user=7):
        progress = {}
        entries = daily_report_entries(self.db, chat, day, self.tz, 40, progression=progress)
        row = dict(entries)[user]
        self.assertEqual(row[4], goal)
        expected = Progress(total_xp, today_xp)
        self.assertEqual(progress[user], expected)
        stats = personal_stats(self.db, chat, user, day, self.tz, daily_target=40)
        self.assertEqual(stats.progress, expected)
        self.assertEqual(stats.calendar[-1].goal, goal)
        self.assertIn(f"+{today_xp} XP", today_text(day, [row], progression=[expected]))
        self.assertIn(f"+{today_xp} XP", report_text(day, [row], 40, progression=[expected]))

    def test_cutoff_preserves_old_xp_and_uses_actual_goal_from_today(self):
        self.save(self.before, 100)
        self.save(self.start, 100)
        for day in (self.before, self.start):
            self.db.set_penalty_mode(-1, 7, day, "on", 1)
        old_xp = calculate_xp(100, 40)
        self.assert_progress(self.before, 100, old_xp, old_xp)
        self.assert_progress(self.start, 100, 100, old_xp + 100)
        self.db.set_daily_override(-1, 7, "Player", self.start, 40, 1)
        self.assert_progress(self.start, 100, 40, old_xp + 40)
        self.db.set_daily_override(-1, 7, "Player", self.start, 150, 1)
        bonus = calculate_xp(150, 100)
        self.assertGreater(bonus, 100)
        self.assert_progress(self.start, 100, bonus, old_xp + bonus)

    def test_automatic_penalty_uses_previous_day_base_and_resets(self):
        self.db.record_daily_target(self.start, 60, {})
        self.save(self.before, 20)
        self.save(self.start, 50)
        self.save(self.after, 60)
        self.assert_progress(self.before, 40, 50, 50)
        self.assert_progress(self.start, 100, 50, 100)
        self.assert_progress(self.after, 60, 100, 200)
        # Correcting the missed day changes future goals across the cutoff.
        self.db.set_daily_override(-1, 7, "Player", self.before, 40, 1)
        self.assert_progress(self.start, 60, 83, 183)
        self.assert_progress(self.after, 150, 40, 223)

    def test_duplicate_goal_and_penalty_override_are_group_local(self):
        self.save(self.before, 40)
        self.save(self.start, 80)
        self.save(self.start, 80, chat=-2)
        with self.db.conn:
            for day in (self.before, self.start):
                self.message_id += 1
                self.db.conn.execute(
                    "INSERT INTO duplicate_videos VALUES (?,?,?,?,?,?)",
                    (-1, self.message_id, 7, 1, day.isoformat(),
                     datetime.now(timezone.utc).isoformat()),
                )
        regular_bonus = calculate_xp(80, 40)
        self.assert_progress(self.before, 200, 100, 100)
        self.assert_progress(self.start, 200, 40, 140)
        self.assert_progress(self.start, 40, regular_bonus, regular_bonus, chat=-2)
        self.db.set_daily_override(-1, 7, "Player", self.start, 200, 1)
        self.assert_progress(self.start, 200, 100, 200)
        self.db.set_penalty_mode(-1, 7, self.start, "on", 1)
        self.assert_progress(self.start, 200, 100, 200)
        self.db.set_penalty_mode(-1, 7, self.start, "off", 1)
        self.assert_progress(self.start, 40, 175, 275)

    def test_missing_user_and_zero_result_have_zero_progress(self):
        self.assertEqual(
            personal_stats(self.db, -1, 7, self.start, self.tz, daily_target=40).progress,
            Progress(),
        )
        self.save(self.start, 0)
        with self.db.conn:
            self.db.conn.execute(
                "INSERT INTO duplicate_videos VALUES (?,?,?,?,?,?)",
                (-1, 99, 7, 1, self.start.isoformat(), datetime.now(timezone.utc).isoformat()),
            )
        self.assert_progress(self.start, 200, 0, 0)


if __name__ == "__main__":
    unittest.main()
