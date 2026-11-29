"""Tests for scheduling the consumption import from when the portal takes in meter data."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.ecotricity_nz import coordinator as coordinator_module
from custom_components.ecotricity_nz.api import EcotricityConnectionError
from custom_components.ecotricity_nz.const import (
    CONSUMPTION_CHECK_DELAY,
    CONSUMPTION_LATE_PERIOD,
    CONSUMPTION_LATE_RECHECK_INTERVAL,
    CONSUMPTION_RECHECK_INTERVAL,
    RETRY_AFTER_FAILURE,
)
from custom_components.ecotricity_nz.coordinator import ConsumptionCoordinator
from tests.conftest import NZ, WINTER_PEAK

# The portal took in the day before's data early on WINTER_PEAK's morning. In UTC, so adding to
# it doesn't do wall-clock arithmetic.
PORTAL_IMPORT = datetime(2026, 6, 15, 2, 8, tzinfo=NZ).astimezone(UTC)
OFFSET = timedelta(minutes=4)


def _storage_key(entry: MockConfigEntry) -> str:
    return f"ecotricity_nz.{entry.entry_id}.import_schedule"


@pytest.fixture
def offset() -> Any:
    """Make the entry's random offset known."""
    with patch.object(
        coordinator_module.secrets, "randbelow", return_value=int(OFFSET.total_seconds())
    ) as randbelow:
        yield randbelow


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> ConsumptionCoordinator:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    consumption = entry.runtime_data.consumption
    assert consumption is not None
    return consumption


async def _run_until(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, instant: datetime
) -> None:
    freezer.move_to(instant)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


def _portal_imports(mock_portal: MagicMock, last_import: datetime, data_end: datetime) -> None:
    mock_portal.async_get_indicator.return_value = replace(
        mock_portal.async_get_indicator.return_value, last_import=last_import, data_end=data_end
    )


@pytest.mark.usefixtures("mock_onboarding", "offset")
async def test_consumption_is_checked_just_after_the_portals_usual_import_time(
    hass: HomeAssistant,
    portal_config_entry: MockConfigEntry,
    mock_portal: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The next check is the day after the portal's import, a little after its usual time."""
    freezer.move_to(WINTER_PEAK)
    data_end = mock_portal.async_get_indicator.return_value.data_end.astimezone(UTC)
    _portal_imports(mock_portal, PORTAL_IMPORT, data_end)
    consumption = await _setup(hass, portal_config_entry)
    due = PORTAL_IMPORT + timedelta(days=1) + CONSUMPTION_CHECK_DELAY + OFFSET
    assert consumption.update_interval == due - WINTER_PEAK

    # The portal hasn't imported by then, so it's checked every half hour.
    await async_wait_recording_done(hass)
    await _run_until(hass, freezer, due)
    assert consumption.update_interval == CONSUMPTION_LATE_RECHECK_INTERVAL
    reads = mock_portal.async_get_half_hourly.await_count
    indicators = mock_portal.async_get_indicator.await_count
    await _run_until(hass, freezer, due + CONSUMPTION_LATE_RECHECK_INTERVAL)
    # Those checks only ask the portal how much data it has.
    assert mock_portal.async_get_indicator.await_count == indicators + 1
    assert mock_portal.async_get_half_hourly.await_count == reads

    # After a few hours of that, it's checked less often.
    await _run_until(hass, freezer, due + CONSUMPTION_LATE_PERIOD)
    assert consumption.update_interval == CONSUMPTION_RECHECK_INTERVAL

    # Once it imports, the import runs and the next check is the day after, at the usual time.
    late_import = PORTAL_IMPORT + timedelta(days=1, hours=6, minutes=2)
    _portal_imports(mock_portal, late_import, data_end + timedelta(days=1))
    await _run_until(hass, freezer, due + CONSUMPTION_LATE_PERIOD + CONSUMPTION_RECHECK_INTERVAL)
    assert mock_portal.async_get_half_hourly.await_count > reads
    # The usual time is now halfway between the two import times.
    next_due = PORTAL_IMPORT + timedelta(days=2, hours=3, minutes=1) + CONSUMPTION_CHECK_DELAY
    assert consumption.update_interval == next_due + OFFSET - dt_util.utcnow()


@pytest.mark.usefixtures("mock_onboarding", "offset")
async def test_refresh_action_and_failed_checks_dont_move_the_learnt_check(
    hass: HomeAssistant,
    portal_config_entry: MockConfigEntry,
    mock_portal: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Checks run at the learnt time whenever else the portal is asked, and whatever fails."""
    freezer.move_to(WINTER_PEAK)
    data_end = mock_portal.async_get_indicator.return_value.data_end.astimezone(UTC)
    _portal_imports(mock_portal, PORTAL_IMPORT, data_end)
    consumption = await _setup(hass, portal_config_entry)
    due = PORTAL_IMPORT + timedelta(days=1) + CONSUMPTION_CHECK_DELAY + OFFSET

    # The refresh action imports now, and the next check is still the learnt one.
    await async_wait_recording_done(hass)
    freezer.tick(timedelta(hours=3))
    assert await consumption.async_fetch_now()
    assert consumption.update_interval == due - dt_util.utcnow()

    # A check that fails is retried soon, and once that works, the learnt check still stands.
    mock_portal.async_get_indicator.side_effect = EcotricityConnectionError("offline")
    assert not await consumption.async_fetch_now()
    mock_portal.async_get_indicator.side_effect = None
    await _run_until(hass, freezer, dt_util.utcnow() + RETRY_AFTER_FAILURE)
    assert consumption.last_update_success
    assert consumption.update_interval == due - dt_util.utcnow()


@pytest.mark.usefixtures("mock_onboarding")
async def test_learnt_import_times_and_offset_are_kept_across_restarts(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    portal_config_entry: MockConfigEntry,
    mock_portal: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(WINTER_PEAK)
    data_end = mock_portal.async_get_indicator.return_value.data_end.astimezone(UTC)
    _portal_imports(mock_portal, PORTAL_IMPORT - timedelta(days=1, minutes=30), data_end)
    with patch.object(coordinator_module.secrets, "randbelow", return_value=120):
        await _setup(hass, portal_config_entry)
    assert hass_storage[_storage_key(portal_config_entry)]["data"]["offset"] == 120

    _portal_imports(mock_portal, PORTAL_IMPORT, data_end)
    with patch.object(coordinator_module.secrets, "randbelow", return_value=500):
        assert await hass.config_entries.async_reload(portal_config_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    consumption = portal_config_entry.runtime_data.consumption
    assert consumption is not None
    learnt = consumption.schedule_diagnostics()
    assert learnt["offset_seconds"] == 120
    assert learnt["imports"] == [
        PORTAL_IMPORT - timedelta(days=1, minutes=30),
        PORTAL_IMPORT,
    ]
    assert learnt["usual_time"] == "01:53:00"
    assert learnt["next_check"] == WINTER_PEAK + consumption.update_interval


@pytest.mark.usefixtures("mock_onboarding", "mock_portal")
async def test_unreadable_import_times_are_learnt_again(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    portal_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    freezer.move_to(WINTER_PEAK)
    hass_storage[_storage_key(portal_config_entry)] = {
        "version": 1,
        "key": _storage_key(portal_config_entry),
        "data": {"offset": 60, "imports": ["2026-06-14T02:08:00"]},
    }
    consumption = await _setup(hass, portal_config_entry)
    assert "Ignoring the saved import times" in caplog.text
    # The portal's latest import time is learnt instead.
    assert len(consumption.schedule_diagnostics()["imports"]) == 1


@pytest.mark.usefixtures("mock_onboarding", "mock_portal")
async def test_import_times_are_deleted_with_the_entry(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    portal_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(WINTER_PEAK)
    await _setup(hass, portal_config_entry)
    assert _storage_key(portal_config_entry) in hass_storage

    assert await hass.config_entries.async_remove(portal_config_entry.entry_id)
    await hass.async_block_till_done()
    assert _storage_key(portal_config_entry) not in hass_storage
