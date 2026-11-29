"""Tests for learning when the portal takes in meter data."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta

import pytest

from custom_components.ecotricity_nz.schedule import (
    ImportSchedule,
    check_interval,
    next_check,
    usual_time,
)
from tests.conftest import NZ

WINDOW = timedelta(days=30)
DELAY = timedelta(minutes=10)


def _imports(*times: datetime) -> tuple[datetime, ...]:
    return tuple(instant.astimezone(UTC) for instant in times)


def _at(day: int, hour: int, minute: int, month: int = 11) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=NZ)


def test_usual_time_is_the_median_so_a_late_day_does_not_move_it() -> None:
    imports = _imports(_at(1, 2, 5), _at(2, 2, 10), _at(3, 2, 15), _at(4, 9, 40))
    assert usual_time(imports, NZ) == time(2, 12, 30)


def test_usual_time_keeps_times_either_side_of_midnight_together() -> None:
    imports = _imports(_at(1, 23, 50), _at(3, 0, 10), _at(4, 0, 20))
    assert usual_time(imports, NZ) == time(0, 10)
    # An even count averages the middle two, across midnight.
    assert usual_time(_imports(_at(1, 23, 50), _at(3, 0, 10)), NZ) == time(0, 0)


def test_usual_time_is_in_nz_time_across_a_daylight_saving_change() -> None:
    # The same NZ time of day either side of daylight saving starting (27 September).
    imports = _imports(_at(26, 2, 10, month=9), _at(28, 2, 10, month=9))
    assert usual_time(imports, NZ) == time(2, 10)


def test_usual_time_needs_an_import() -> None:
    assert usual_time((), NZ) is None


def test_an_import_seen_again_is_not_counted_twice() -> None:
    schedule = ImportSchedule(timedelta(0)).with_import(_at(1, 2, 5), window=WINDOW, limit=30)
    assert schedule.with_import(_at(1, 2, 5), window=WINDOW, limit=30) is schedule
    assert schedule.with_import(_at(1, 1, 0), window=WINDOW, limit=30) is schedule


def test_only_the_latest_imports_are_kept() -> None:
    schedule = ImportSchedule(timedelta(0))
    for day in range(1, 31):
        schedule = schedule.with_import(_at(day, 2, 5), window=WINDOW, limit=30)
    assert len(schedule.imports) == 30

    # The window is counted back from the newest import, so a long gap keeps the last ones.
    later = schedule.with_import(_at(20, 2, 5, month=12), window=WINDOW, limit=30)
    assert later.imports == _imports(*(_at(day, 2, 5) for day in range(21, 31)), _at(20, 2, 5, 12))
    assert len(schedule.with_import(_at(1, 2, 5, 12), window=WINDOW, limit=5).imports) == 5


def test_next_check_is_after_the_usual_time_the_day_after_the_latest_import() -> None:
    schedule = ImportSchedule(timedelta(minutes=4), _imports(_at(27, 2, 7), _at(28, 2, 42)))
    # Usual time 02:24:30, plus the delay and the entry's offset.
    assert next_check(schedule, NZ, DELAY) == _at(29, 2, 38).astimezone(UTC) + timedelta(seconds=30)


def test_next_check_after_a_late_import_is_still_the_next_day() -> None:
    schedule = ImportSchedule(timedelta(0), _imports(_at(26, 2, 5), _at(27, 2, 5), _at(28, 11, 0)))
    assert next_check(schedule, NZ, DELAY) == _at(29, 2, 15)


def test_next_check_after_an_import_just_after_midnight_is_the_same_night_a_day_on() -> None:
    schedule = ImportSchedule(timedelta(0), _imports(_at(26, 23, 55), _at(28, 0, 5)))
    assert next_check(schedule, NZ, DELAY) == _at(29, 0, 10)


def test_next_check_needs_an_import() -> None:
    assert next_check(ImportSchedule(timedelta(0)), NZ, DELAY) is None


@pytest.mark.parametrize(
    ("latest", "expected"),
    [
        # 02:10 doesn't exist when daylight saving starts, so the check is an hour on in NZ time.
        (_at(26, 2, 10, month=9), datetime(2026, 9, 26, 14, 20, tzinfo=UTC)),
        # It happens twice when daylight saving ends: the first time is checked.
        (_at(4, 2, 10, month=4), datetime(2026, 4, 4, 13, 20, tzinfo=UTC)),
    ],
)
def test_next_check_on_a_daylight_saving_change(latest: datetime, expected: datetime) -> None:
    schedule = ImportSchedule(timedelta(0), _imports(latest))
    assert next_check(schedule, NZ, DELAY) == expected


def test_check_interval_waits_for_the_check_then_rechecks_more_often_while_late() -> None:
    due = datetime(2026, 11, 29, 13, 20, tzinfo=UTC)
    intervals = {
        "late_recheck": timedelta(minutes=30),
        "late_for": timedelta(hours=4),
        "recheck": timedelta(hours=3),
    }
    assert check_interval(due, due - timedelta(hours=5), **intervals) == timedelta(hours=5)
    # A refresh a moment early counts as the check, so it isn't run again straight away.
    assert check_interval(due, due - timedelta(seconds=1), **intervals) == timedelta(minutes=30)
    assert check_interval(due, due + timedelta(hours=3), **intervals) == timedelta(minutes=30)
    assert check_interval(due, due + timedelta(hours=4), **intervals) == timedelta(hours=3)
