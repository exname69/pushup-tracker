import unittest
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from progression import (
    Progress, calculate_xp, level_for_xp, level_threshold, next_rank, rank_for_level,
)
from rich_messages import render_personal_card, render_players_card
from storage import Storage
from tracker_core import daily_report_entries, level_up_text, personal_stats, today_text, report_text, setup_manual_storage


class FormulaTests(unittest.TestCase):
    def test_xp_curve(self):
        for target in (30, 40, 100):
            self.assertEqual(calculate_xp(0, target), 0)
            self.assertEqual(calculate_xp(target, target), 100)
            self.assertEqual(calculate_xp(3 * target, target), 175)
            self.assertEqual(calculate_xp(100_000, target), 175)
            values = [calculate_xp(reps, target) for reps in range(4 * target)]
            self.assertEqual(values, sorted(values))
            self.assertLessEqual(max(values), 175)
        self.assertEqual([calculate_xp(n, 40) for n in (20, 40, 50, 60, 80, 120)],
                         [50, 100, 121, 137, 157, 175])
        self.assertLess(calculate_xp(80, 40) - calculate_xp(70, 40),
                        calculate_xp(50, 40) - calculate_xp(40, 40))

    def test_level_boundaries(self):
        self.assertEqual(level_for_xp(0), 1)
        for level in range(2, 1000):
            threshold = level_threshold(level)
            self.assertEqual(level_for_xp(threshold - 1), level - 1)
            self.assertEqual(level_for_xp(threshold), level)
        self.assertEqual(level_threshold(2), 300)
        self.assertEqual(level_threshold(10), 6300)
        self.assertEqual(level_threshold(30), 49300)
        self.assertEqual(level_threshold(50), 132300)
        p = Progress(18130, 157)
        self.assertEqual((p.level, p.level_xp, p.next_level_cost, p.remaining_xp),
                         (17, 1330, 1900, 570))

    def test_rank_boundaries(self):
        self.assertEqual(rank_for_level(11).level, 11)
        self.assertEqual(rank_for_level(9).title, "Школьный физрук")
        self.assertEqual(rank_for_level(10).title, "Грузчик на Нашествии")
        self.assertEqual(rank_for_level(11).title, "Вышибала в Лазурном")
        self.assertEqual(rank_for_level(12).title, "Амбассадор правой руки")
        self.assertEqual(next_rank(10).level, 11)
        self.assertEqual(next_rank(11).level, 12)
        self.assertEqual(rank_for_level(31).level, 30)
        self.assertIsNone(next_rank(30))
        self.assertEqual(rank_for_level(30).title, "Непревзойдённый грудной авторитет")


class DailyReportProgressTests(unittest.TestCase):
    def test_progress_and_penalty_details_in_same_report(self):
        day = date(2026, 12, 18)
        rows = [("<Same>", 40, 2, 0, 40, False, False),
                ("<Same>", 80, 3, 1, 200, True, True)]
        progress = [Progress(4950, 100), Progress(5860, 157)]
        legacy = report_text(day, rows, 40, 500)
        report = report_text(day, rows, 40, 500, progression=progress)
        self.assertIn("✅ <b>&lt;Same&gt;</b> — 40/40 · 🎥 2", report)
        self.assertIn("🔥 <b>LVL 8</b> · +100 XP", report)
        self.assertIn("🟦" * 7 + "⬜" * 3, report)
        self.assertIn("<b>750 / 1 000 XP</b> · 75,0%", report)
        self.assertIn("До LVL 9 — 250 XP", report)
        self.assertIn("🦾 <b>LVL 9</b> · +157 XP", report)
        self.assertIn("<b>660 / 1 100 XP</b> · 60,0%", report)
        self.assertIn("До LVL 10 — 440 XP", report)
        for line in legacy.splitlines():
            if line:
                self.assertIn(line, report)

    def test_zero_xp_and_exact_level_boundary(self):
        day = date(2026, 12, 18)
        rows = [("Zero", 0, 0, 0, 40, False, False),
                ("New level", 40, 1, 0, 40, False, False)]
        report = report_text(day, rows, 40, progression=[Progress(), Progress(300, 100)])
        self.assertIn("<b>LVL 1</b> · +0 XP", report)
        self.assertIn("<b>LVL 2</b> · +100 XP", report)
        self.assertIn("⬜" * 10, report)
        self.assertIn("<b>0 / 300 XP</b> · 0,0%", report)
        self.assertIn("<b>0 / 400 XP</b> · 0,0%", report)
        self.assertEqual(report_text(day, [], 40, progression=[]), report_text(day, [], 40))


class PlayerDirectoryTests(unittest.TestCase):
    def test_sorting_pagination_and_escaping(self):
        today = date(2026, 12, 15)
        players = [(uid, f"Player {uid}", Progress(uid * 100)) for uid in range(1, 10)]
        players[8] = (9, "<Top>", Progress(900))
        first = render_players_card(players, today).html
        second = render_players_card(players, today, 1).html
        self.assertIn("1. 🐅 &lt;Top&gt; · LVL 3", first)
        self.assertIn("me:9:2026-12-15:p:l0", first)
        self.assertIn('data="players:1"', first)
        self.assertNotIn("me:1:", first)
        self.assertIn("me:1:2026-12-15:p:l1", second)
        self.assertIn('data="players:0"', second)
        self.assertIn("Пока нет участников", render_players_card([], today).html)


class HistoryTests(unittest.TestCase):
    def test_history_and_cards(self):
        tz = ZoneInfo("UTC")
        today = date(2026, 12, 15)
        with TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "game.sqlite3")
            with closing(Storage(path)) as db:
                setup_manual_storage(db)
                db.register_chat(-1, "Game")
                db.register_chat(-2, "Other")
                db.record_daily_target(today, 40, {today - timedelta(days=3): 30,
                                                   today - timedelta(days=1): 40})
                for i, count in enumerate((30, 30, 40, 80, 100), 1):
                    day = today + timedelta(days=i - 4)
                    db.save_video(-1, i, 7, "<Test>", count,
                                  datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc))
                db.save_video(-2, 20, 7, "Other", 120,
                              datetime.combine(today, datetime.min.time(), tzinfo=timezone.utc))
                db.set_penalty_mode(-1, 7, today, "on", 1)
                with db.conn:
                    db.conn.execute(
                        "INSERT INTO duplicate_videos VALUES (?,?,?,?,?,?)",
                        (-1, 99, 7, 4, today.isoformat(), datetime.now(timezone.utc).isoformat()),
                    )
                stats = personal_stats(db, -1, 7, today, tz, daily_target=40)
                self.assertEqual((stats.progress.total_xp, stats.progress.today_xp), (457, 157))
                self.assertEqual(stats.calendar[-1].count, 80)
                self.assertEqual(stats.calendar[-1].goal, 200)
                group = {}
                entries = daily_report_entries(db, -1, today, tz, 40, progression=group)
                self.assertEqual(group[7], stats.progress)
                self.assertIn("LVL 2", today_text(today, [row for _, row in entries],
                                                  progression=[group[uid] for uid, _ in entries]))
                self.assertIn("+157 XP", today_text(today, [row for _, row in entries],
                                                    progression=[group[uid] for uid, _ in entries]))
                self.assertEqual(level_up_text(entries, group), "")
                previous = {}
                yesterday = daily_report_entries(db, -1, today - timedelta(days=1), tz, 40,
                                                 progression=previous)
                self.assertIn("LVL 2", level_up_text(yesterday, previous))
                self.assertIn("&lt;Test&gt;", level_up_text(yesterday, previous))
                report = report_text(today - timedelta(days=1), [row for _, row in yesterday],
                                     40, progression=[previous[uid] for uid, _ in yesterday])
                self.assertIn("<b>LVL 2</b> · +100 XP", report)
                self.assertIn("<b>0 / 400 XP</b> · 0,0%", report)
                self.assertNotIn("+157 XP", report)
                day = today - timedelta(days=2)
                profile = render_personal_card(stats, 7, "<Test>", today, day, page="profile").html
                self.assertIn("457 XP", profile)
                self.assertIn("LVL 2", profile)
                self.assertIn("me:7:2026-12-13:p", profile)
                self.assertIn('data="me:7:2026-12-13"', profile)
                self.assertIn("<h1>💪 LVL 2</h1>", profile)
                self.assertIn("39,2%", profile)
                self.assertIn("🟦" * 3 + "⬜" * 7, profile)
                self.assertIn("<table bordered compact>", profile)
                self.assertIn("243 XP", profile)
                self.assertIn("&lt;Test&gt;", profile)
                self.assertNotIn("Игровой профиль", profile)
                self.assertNotIn("<table compact>", profile)
                calendar = render_personal_card(stats, 7, "<Test>", today, day, page="stats").html
                self.assertIn("<table compact>", calendar)
                self.assertIn("me:7:2026-12-13:p", calendar)
                self.assertIn("80/200", render_personal_card(stats, 7, "<Test>", today).html)
                directory_profile = render_personal_card(stats, 7, "<Test>", today, day,
                                                         page="profile", players_page=2).html
                directory_stats = render_personal_card(stats, 7, "<Test>", today, day,
                                                       page="stats", players_page=2).html
                self.assertIn('data="players:2"', directory_profile)
                self.assertIn('data="me:7:2026-12-13:l2"', directory_profile)
                self.assertIn('data="me:7:2026-12-13:p:l2"', directory_stats)
                self.assertIn('data="me:7:2026-12-15:l2"', directory_stats)
                self.assertNotIn("Все участники", profile)
                db.set_daily_override(-1, 7, "<Test>", today, 120, 1)
                self.assertEqual(personal_stats(db, -1, 7, today, tz, daily_target=40).progress.total_xp, 475)
                self.assertTrue(db.clear_daily_override(-1, 7, today))
            with closing(Storage(path)) as db:
                self.assertEqual(personal_stats(db, -1, 7, today, tz, daily_target=40).progress.total_xp, 457)
                self.assertEqual(personal_stats(db, -2, 7, today, tz, daily_target=40).progress.total_xp, 175)


if __name__ == "__main__":
    unittest.main()
