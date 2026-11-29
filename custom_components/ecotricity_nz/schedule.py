"""When to check the portal for new usage, learnt from when it has taken in meter data.

The portal takes in meter data once a day. The time looks steady for an ICP, but it isn't
published and may differ between ICPs, so each entry learns its own from the portal's
`lastImportDate`: it keeps the import times from the last 30 days and checks shortly after their
median time of day in NZ time. No Home Assistant imports.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, time, timedelta, tzinfo
from itertools import pairwise
from statistics import median

_DAY_SECONDS = 24 * 60 * 60
# A check the coordinator runs a moment before it's due counts as on time, so it doesn't
# schedule another one straight away.
_EARLY_TOLERANCE = timedelta(minutes=1)


@dataclass(frozen=True, slots=True)
class ImportSchedule:
    """The portal's recent import times for an entry, and the entry's own delay after them."""

    offset: timedelta
    """A delay picked at random once per entry, so installs that learn the same time don't all
    ask the portal in the same minute."""
    imports: tuple[datetime, ...] = ()
    """The portal's import times (`PortalIndicator.last_import`), oldest first."""

    def with_import(
        self, last_import: datetime, *, window: timedelta, limit: int
    ) -> ImportSchedule:
        """Return the schedule with a newer import time added, keeping the latest ones.

        Only the times within `window` of the newest, and at most `limit` of them, are kept. A
        time no newer than the latest kept one is the same import seen again, so it's ignored.
        """
        if self.imports and last_import <= self.imports[-1]:
            return self
        newest = last_import.astimezone(UTC)
        kept = tuple(instant for instant in (*self.imports, newest) if newest - instant < window)
        return replace(self, imports=kept[-limit:])


def usual_time(imports: tuple[datetime, ...], tz: tzinfo) -> time | None:
    """Return the median time of day of the imports, in `tz`, or None without any.

    Times of day go round in a circle, so the circle is cut at the widest gap between them
    before the median is taken: times either side of midnight stay together, rather than
    23:50 and 00:10 giving midday.
    """
    if not imports:
        return None
    seconds = sorted(_seconds_of_day(instant.astimezone(tz)) for instant in imports)
    gaps = [later - earlier for earlier, later in pairwise(seconds)]
    gaps.append(seconds[0] + _DAY_SECONDS - seconds[-1])
    start = (gaps.index(max(gaps)) + 1) % len(seconds)
    unwrapped = [
        value if value >= seconds[start] else value + _DAY_SECONDS
        for value in (*seconds[start:], *seconds[:start])
    ]
    middle = round(median(unwrapped)) % _DAY_SECONDS
    return time(middle // 3600, middle // 60 % 60, middle % 60)


def next_check(schedule: ImportSchedule, tz: tzinfo, delay: timedelta) -> datetime | None:
    """Return when to check for the portal's next import, in UTC, or None with no imports.

    That's `delay` plus the entry's offset after the usual time of day, on the day nearest a day
    after the latest import. It stays put until the portal imports again, so once it has passed
    the import is late.
    """
    usual = usual_time(schedule.imports, tz)
    if usual is None:
        return None
    expected = schedule.imports[-1].astimezone(UTC) + timedelta(days=1)
    day = expected.astimezone(tz).date()
    candidates = (
        # Combined in NZ time, then moved on in UTC, so a daylight saving change on the day
        # doesn't stretch or shrink the delay.
        datetime.combine(day + timedelta(days=days), usual, tz).astimezone(UTC)
        + delay
        + schedule.offset
        for days in (-1, 0, 1)
    )
    return min(candidates, key=lambda candidate: abs(candidate - expected))


def check_interval(
    due: datetime,
    now: datetime,
    *,
    late_recheck: timedelta,
    late_for: timedelta,
    recheck: timedelta,
) -> timedelta:
    """Return how long to wait before the next check.

    Until `due`, that's the time left. Once it has passed, the portal is late, so it's checked
    every `late_recheck` for `late_for`, then every `recheck` until it imports again.
    """
    if due - now > _EARLY_TOLERANCE:
        return due - now
    if now < due + late_for:
        return late_recheck
    return recheck


def _seconds_of_day(local: datetime) -> int:
    return local.hour * 3600 + local.minute * 60 + local.second
