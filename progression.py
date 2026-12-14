"""Deterministic, group-local XP and level progression."""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Callable, Mapping

MAX_DAILY_XP = 175


def calculate_xp(reps: int, target: int) -> int:
    if target <= 0:
        raise ValueError("XP target must be positive")
    if reps <= 0:
        return 0
    if reps <= target:
        return 100 * reps // target
    if reps >= 3 * target:
        return MAX_DAILY_XP
    ratio = reps / target
    return min(MAX_DAILY_XP, math.floor(
        100 + 75 * math.expm1(-1.2 * (ratio - 1)) / math.expm1(-2.4)
    ))


def level_threshold(level: int) -> int:
    """Cumulative XP needed to reach level (1 starts at zero)."""
    if level < 1:
        raise ValueError("level must be positive")
    return 50 * (level - 1) * (level + 4)


def level_for_xp(xp: int) -> int:
    return (math.isqrt(25 + 2 * max(0, xp) // 25) - 3) // 2


@dataclass(frozen=True)
class Rank:
    level: int
    icon: str
    title: str


def load_ranks(path: Path) -> tuple[Rank, ...]:
    ranks = tuple(Rank(**item) for item in json.loads(path.read_text(encoding="utf-8")))
    if not ranks or ranks[0].level != 1 or any(
        a.level >= b.level for a, b in zip(ranks, ranks[1:])
    ):
        raise ValueError("ranks must start at level 1 and increase strictly")
    return ranks


RANKS = load_ranks(Path(__file__).with_name("ranks.json"))


def rank_for_level(level: int) -> Rank:
    return next(rank for rank in reversed(RANKS) if rank.level <= max(1, level))


def next_rank(level: int) -> Rank | None:
    return next((rank for rank in RANKS if rank.level > level), None)


@dataclass(frozen=True)
class Progress:
    total_xp: int = 0
    today_xp: int = 0

    @property
    def level(self) -> int:
        return level_for_xp(self.total_xp)

    @property
    def previous_level(self) -> int:
        return level_for_xp(self.total_xp - self.today_xp)

    @property
    def level_xp(self) -> int:
        return self.total_xp - level_threshold(self.level)

    @property
    def next_level_cost(self) -> int:
        return level_threshold(self.level + 1) - level_threshold(self.level)

    @property
    def remaining_xp(self) -> int:
        return self.next_level_cost - self.level_xp

    @property
    def rank(self) -> Rank:
        return rank_for_level(self.level)


def progress_from_days(days: Mapping[date, int], today: date,
                       target_on: Callable[[date], int]) -> Progress:
    daily = {day: calculate_xp(count, target_on(day))
             for day, count in days.items() if day <= today}
    return Progress(sum(daily.values()), daily.get(today, 0))
