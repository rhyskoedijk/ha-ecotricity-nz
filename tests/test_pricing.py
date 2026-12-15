"""Tests for when pricing is fetched, and for working from the saved copy."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import MISSING, Field, fields, is_dataclass, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.ecotricity_nz import coordinator as coordinator_module
from custom_components.ecotricity_nz.api import EcotricityConnectionError
from custom_components.ecotricity_nz.api.models import Plan
from custom_components.ecotricity_nz.api.parsers import (
    parse_icp,
    parse_plan_list,
    parse_plan_titles,
)
from custom_components.ecotricity_nz.api.timeframes import ChartReading, read_chart
from custom_components.ecotricity_nz.const import (
    CONF_PLAN_ID,
    PRICING_CHECK_INTERVAL,
    PRICING_FETCH_INTERVAL,
    PRICING_RETRY_INTERVAL,
    PRICING_RETRY_MAX_INTERVAL,
)
from custom_components.ecotricity_nz.coordinator import PricingCoordinator
from custom_components.ecotricity_nz.store import (
    STORAGE_VERSION,
    CostStart,
    CostStore,
    ExportGstStart,
    FetchBackoff,
    PricingSnapshot,
    PricingStore,
    _snapshot,
    _snapshot_dict,
)
from custom_components.ecotricity_nz.tariff import season_charts, season_explained
from tests.conftest import (
    ANYTIME_PLAN,
    DEFAULT_NETWORK,
    DEFAULT_PRICE_CATEGORY,
    NZ,
    SOLAR_PLAN,
    TEST_ICP,
    TIME_OF_USE_PLAN,
    WINTER_PEAK,
    chart_file,
    chart_name,
    chart_reading,
    find_chart_where,
    find_plan,
    find_plan_where,
    has_clipped_price,
    has_overlapping_seasons,
    load_json_fixture,
    load_network_fixture,
    load_plan_list,
    plan_id,
)

PREFIX = f"sensor.icp_{TEST_ICP.lower()}"


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def _reload(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def _move_to(hass: HomeAssistant, freezer: FrozenDateTimeFactory, when: datetime) -> None:
    freezer.move_to(when)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


def _state(hass: HomeAssistant, key: str) -> str:
    state = hass.states.get(f"{PREFIX}_{key}")
    assert state is not None, key
    return state.state


def _go_offline(onboarding: MagicMock) -> None:
    error = EcotricityConnectionError("offline")
    for name in ("async_get_icp", "async_get_plans", "async_get_plan_titles", "async_get_chart"):
        getattr(onboarding, name).side_effect = error


def _storage_key(entry: MockConfigEntry) -> str:
    return f"ecotricity_nz.{entry.entry_id}.pricing"


async def test_restart_works_offline(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_onboarding: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(WINTER_PEAK)
    await _setup(hass, config_entry)
    price = _state(hass, "current_import_price")
    fetched = _state(hass, "last_pricing_update")
    calls = mock_onboarding.async_get_icp.await_count

    # A restart within the week doesn't fetch anything.
    await _reload(hass, config_entry)
    assert mock_onboarding.async_get_icp.await_count == calls

    # Nor does it need to: with no connection at all, everything still works.
    _go_offline(mock_onboarding)
    await _reload(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    assert _state(hass, "current_import_price") == price
    assert _state(hass, "current_import_period") == "peak"
    assert _state(hass, "last_pricing_update") == fetched


async def test_next_season_applies_offline(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_onboarding: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    # A week before the winter season ends, with the next one already published.
    freezer.move_to(datetime(2026, 9, 23, 12, 0, tzinfo=NZ))
    await _setup(hass, config_entry)
    _go_offline(mock_onboarding)

    # The fetches due on the season's last day and on the 1st fail, but its charts were
    # downloaded ahead of time, so the new season works from its first minute.
    await _move_to(hass, freezer, datetime(2026, 10, 1, 0, 0, 10, tzinfo=NZ))
    assert _state(hass, "pricing_season") == "Seasonal Rates 10/2026 - 12/2026"
    assert _state(hass, "current_import_period") == "off_peak"
    assert _state(hass, "current_import_price") != "unavailable"
    assert config_entry.runtime_data.pricing.data.tou_error is None


@pytest.mark.parametrize(
    ("start", "later", "fetched"),
    [
        # Set up at noon, so the daily check runs at noon. Nothing is due within the week.
        (datetime(2026, 6, 15, 12, 0), datetime(2026, 6, 18, 12, 1), False),
        # The 1st of the month, at that day's check rather than at midnight.
        (datetime(2026, 6, 29, 12, 0), datetime(2026, 7, 1, 11, 0), False),
        (datetime(2026, 6, 29, 12, 0), datetime(2026, 7, 1, 12, 1), True),
        # The last day of the season. Daylight saving starts on the 27th, and the check runs every
        # 24 hours, so it moves to 1pm.
        (datetime(2026, 9, 25, 12, 0), datetime(2026, 9, 30, 12, 59), False),
        (datetime(2026, 9, 25, 12, 0), datetime(2026, 9, 30, 13, 1), True),
        # No published season covers today: try daily until one does.
        (datetime(2027, 4, 2, 12, 0), datetime(2027, 4, 3, 11, 0), False),
        (datetime(2027, 4, 2, 12, 0), datetime(2027, 4, 3, 12, 1), True),
        # A week after the last fetch.
        (datetime(2026, 6, 15, 12, 0), datetime(2026, 6, 22, 12, 1), True),
    ],
)
async def test_fetch_schedule(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_onboarding: MagicMock,
    freezer: FrozenDateTimeFactory,
    start: datetime,
    later: datetime,
    fetched: bool,
) -> None:
    freezer.move_to(start.replace(tzinfo=NZ))
    await _setup(hass, config_entry)
    calls = mock_onboarding.async_get_icp.await_count

    # Step through the daily checks and the midnight updates in between.
    when = start.replace(tzinfo=NZ)
    while when < later.replace(tzinfo=NZ):
        when = min(when + timedelta(minutes=30), later.replace(tzinfo=NZ))
        await _move_to(hass, freezer, when)

    assert (mock_onboarding.async_get_icp.await_count > calls) is fetched


async def test_unpublished_season_is_fetched_once_a_day(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_onboarding: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(datetime(2027, 4, 2, 12, 0, tzinfo=NZ))
    await _setup(hass, config_entry)
    assert _state(hass, "current_import_price") == "unavailable"
    calls = mock_onboarding.async_get_icp.await_count
    coordinator = config_entry.runtime_data.pricing

    # Each check sees the same missing season, but only the first of the day fetches.
    await _move_to(hass, freezer, datetime(2027, 4, 3, 9, 0, tzinfo=NZ))
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    assert mock_onboarding.async_get_icp.await_count == calls + 1


async def test_unreadable_windows_are_fetched_again_next_day(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_onboarding: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(WINTER_PEAK)
    mock_onboarding.async_get_chart.side_effect = EcotricityConnectionError("down")
    await _setup(hass, config_entry)
    assert _state(hass, "current_import_price") == "unavailable"
    calls = mock_onboarding.async_get_chart.await_count

    mock_onboarding.async_get_chart.side_effect = None
    mock_onboarding.async_get_chart.return_value = (
        chart_file(chart_name(find_plan(TIME_OF_USE_PLAN), date(2026, 6, 15)))
    ).read_bytes()
    # Set up at 8:15am, so the next day's check runs then.
    await _move_to(hass, freezer, datetime(2026, 6, 16, 8, 16, tzinfo=NZ))
    assert mock_onboarding.async_get_chart.await_count > calls
    assert _state(hass, "current_import_price") != "unavailable"


async def test_each_day_is_priced_once(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_onboarding: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    # Midnight prices the new day, and the day's check prices it again to decide whether to
    # fetch, then for the entities. Every season's charts are explained each time, so it's only
    # worked out once while the saved pricing stays the same.
    freezer.move_to(WINTER_PEAK)
    await _setup(hass, config_entry)
    calls = mock_onboarding.async_get_icp.await_count

    with patch.object(
        coordinator_module, "price_plan_day", wraps=coordinator_module.price_plan_day
    ) as price_plan_day:
        # Set up at 8:15am, so the next day's check runs then.
        await _move_to(hass, freezer, datetime(2026, 6, 16, 8, 16, tzinfo=NZ))

    assert mock_onboarding.async_get_icp.await_count == calls
    assert config_entry.runtime_data.pricing.data.day == date(2026, 6, 16)
    assert price_plan_day.call_count == 1


async def test_choosing_another_plan_fetches(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_onboarding: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(WINTER_PEAK)
    await _setup(hass, config_entry)
    calls = mock_onboarding.async_get_icp.await_count

    # Its charts weren't downloaded with the last fetch, so they're fetched now.
    hass.config_entries.async_update_entry(
        config_entry, options={CONF_PLAN_ID: plan_id(ANYTIME_PLAN)}
    )
    await _reload(hass, config_entry)
    assert mock_onboarding.async_get_icp.await_count == calls + 1
    assert config_entry.runtime_data.pricing.data.plan.id == plan_id(ANYTIME_PLAN)
    assert _state(hass, "current_import_price") != "unavailable"


async def test_setup_retries_when_another_plans_pricing_cant_be_fetched(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_onboarding: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(WINTER_PEAK)
    await _setup(hass, config_entry)

    # The saved charts are the old plan's, so the new plan can't be priced from them.
    mock_onboarding.async_get_icp.side_effect = EcotricityConnectionError("down")
    hass.config_entries.async_update_entry(
        config_entry, options={CONF_PLAN_ID: plan_id(ANYTIME_PLAN)}
    )
    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_choosing_the_old_plan_again_forgets_the_other_plans_failures(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_onboarding: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(WINTER_PEAK)
    await _setup(hass, config_entry)
    options = dict(config_entry.options)
    mock_onboarding.async_get_icp.side_effect = EcotricityConnectionError("down")
    hass.config_entries.async_update_entry(
        config_entry, options={**options, CONF_PLAN_ID: plan_id(ANYTIME_PLAN)}
    )
    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    failed = await PricingStore(hass, config_entry.entry_id).async_load_backoff()
    assert failed is not None
    assert failed.fetch_failures == 1

    # The saved pricing is the old plan's, so setup starts from it without waiting.
    hass.config_entries.async_update_entry(config_entry, options=options)
    await _reload(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    assert await PricingStore(hass, config_entry.entry_id).async_load_backoff() is None


async def test_setup_for_a_plan_not_tried_yet_fetches_without_waiting(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_onboarding: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    # Another plan's fetch failed, then a third plan is chosen once the site is back. That
    # plan's fetch hasn't failed, so it doesn't wait for the other's backoff.
    freezer.move_to(WINTER_PEAK)
    await _setup(hass, config_entry)
    options = dict(config_entry.options)
    mock_onboarding.async_get_icp.side_effect = EcotricityConnectionError("down")
    hass.config_entries.async_update_entry(
        config_entry, options={**options, CONF_PLAN_ID: plan_id(ANYTIME_PLAN)}
    )
    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    calls = mock_onboarding.async_get_icp.await_count

    mock_onboarding.async_get_icp.side_effect = None
    hass.config_entries.async_update_entry(
        config_entry, options={**options, CONF_PLAN_ID: plan_id(SOLAR_PLAN)}
    )
    await _reload(hass, config_entry)
    assert mock_onboarding.async_get_icp.await_count == calls + 1
    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.runtime_data.pricing.data.plan.id == plan_id(SOLAR_PLAN)
    assert await PricingStore(hass, config_entry.entry_id).async_load_backoff() is None


async def _retry_setup(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Move on to Home Assistant's next setup retry, which comes within 10 minutes."""
    freezer.tick(timedelta(minutes=10, seconds=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_setup_retries_for_another_plan_back_off_between_fetches(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_onboarding: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    # Home Assistant retries setup every few minutes, whatever the coordinator asks, and each
    # retry starts a new coordinator. The fetch still backs off as a running one would.
    freezer.move_to(WINTER_PEAK)
    await _setup(hass, config_entry)
    mock_onboarding.async_get_icp.side_effect = EcotricityConnectionError("down")
    hass.config_entries.async_update_entry(
        config_entry, options={CONF_PLAN_ID: plan_id(ANYTIME_PLAN)}
    )
    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    calls = mock_onboarding.async_get_icp.await_count

    failed = dt_util.utcnow()
    delay = PRICING_RETRY_INTERVAL
    for _ in range(4):
        while dt_util.utcnow() < failed + delay - timedelta(minutes=10):
            await _retry_setup(hass, freezer)
            assert config_entry.state is ConfigEntryState.SETUP_RETRY
            assert mock_onboarding.async_get_icp.await_count == calls
        while mock_onboarding.async_get_icp.await_count == calls:
            await _retry_setup(hass, freezer)
        calls += 1
        assert mock_onboarding.async_get_icp.await_count == calls
        failed = dt_util.utcnow()
        delay = min(delay * 2, PRICING_RETRY_MAX_INTERVAL)

    # Once it works, setup finishes with the new plan.
    mock_onboarding.async_get_icp.side_effect = None
    while config_entry.state is ConfigEntryState.SETUP_RETRY:
        await _retry_setup(hass, freezer)
    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.runtime_data.pricing.data.plan.id == plan_id(ANYTIME_PLAN)


async def test_setup_without_saved_pricing_backs_off_between_fetches(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_onboarding: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    # With nothing saved (a new install, or pricing saved in an older format), setup needs a
    # fetch, and each retry starts a new coordinator. The fetch still backs off.
    freezer.move_to(WINTER_PEAK)
    mock_onboarding.async_get_icp.side_effect = EcotricityConnectionError("down")
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    calls = mock_onboarding.async_get_icp.await_count
    assert calls == 1

    failed = dt_util.utcnow()
    while dt_util.utcnow() < failed + PRICING_RETRY_INTERVAL - timedelta(minutes=10):
        await _retry_setup(hass, freezer)
        assert config_entry.state is ConfigEntryState.SETUP_RETRY
        assert mock_onboarding.async_get_icp.await_count == calls
    while mock_onboarding.async_get_icp.await_count == calls:
        await _retry_setup(hass, freezer)

    mock_onboarding.async_get_icp.side_effect = None
    while config_entry.state is ConfigEntryState.SETUP_RETRY:
        await _retry_setup(hass, freezer)
    assert config_entry.state is ConfigEntryState.LOADED
    assert await PricingStore(hass, config_entry.entry_id).async_load_backoff() is None


async def _start(hass: HomeAssistant) -> None:
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_scheduled_fetch_waits_until_home_assistant_has_started(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_onboarding: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(WINTER_PEAK)
    await _setup(hass, config_entry)
    price = _state(hass, "current_import_price")
    calls = mock_onboarding.async_get_icp.await_count

    # Home Assistant restarts a week later, with the weekly fetch due. Setup doesn't wait for
    # it: the saved pricing is used until Home Assistant has started.
    freezer.move_to(WINTER_PEAK + PRICING_FETCH_INTERVAL)
    hass.set_state(CoreState.not_running)
    await _reload(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    assert mock_onboarding.async_get_icp.await_count == calls
    assert _state(hass, "current_import_price") == price

    await _start(hass)
    assert mock_onboarding.async_get_icp.await_count == calls + 1
    assert _state(hass, "last_pricing_update") == (WINTER_PEAK + PRICING_FETCH_INTERVAL).isoformat()


async def test_another_plan_is_fetched_before_home_assistant_has_started(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_onboarding: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    # The saved pricing has no charts for a newly chosen plan, so it can't wait for startup.
    freezer.move_to(WINTER_PEAK)
    await _setup(hass, config_entry)
    calls = mock_onboarding.async_get_icp.await_count

    hass.set_state(CoreState.not_running)
    hass.config_entries.async_update_entry(
        config_entry, options={CONF_PLAN_ID: plan_id(ANYTIME_PLAN)}
    )
    await _reload(hass, config_entry)
    assert mock_onboarding.async_get_icp.await_count == calls + 1
    assert _state(hass, "current_import_price") != "unavailable"

    # Nothing else is due once it has started.
    await _start(hass)
    assert mock_onboarding.async_get_icp.await_count == calls + 1


async def test_saved_pricing_for_another_icp_is_ignored(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    config_entry: MockConfigEntry,
    mock_onboarding: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(WINTER_PEAK)
    snapshot = _fixture_snapshot()
    data = _snapshot_dict(snapshot)
    data["icp"]["icp"] = "9999999999ZZ9Z9"
    hass_storage[_storage_key(config_entry)] = {
        "version": STORAGE_VERSION,
        "key": "x",
        "data": data,
    }

    await _setup(hass, config_entry)
    mock_onboarding.async_get_icp.assert_awaited()
    assert _state(hass, "icp") == TEST_ICP


async def test_damaged_saved_pricing_is_fetched_again(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    config_entry: MockConfigEntry,
    mock_onboarding: MagicMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    freezer.move_to(WINTER_PEAK)
    hass_storage[_storage_key(config_entry)] = {
        "version": STORAGE_VERSION,
        "key": "x",
        "data": {"icp": {}},
    }

    await _setup(hass, config_entry)
    assert "Ignoring the saved pricing" in caplog.text
    mock_onboarding.async_get_icp.assert_awaited()
    assert _state(hass, "current_import_price") != "unavailable"


@pytest.mark.usefixtures("mock_onboarding")
async def test_saved_pricing_is_deleted_with_the_entry(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(WINTER_PEAK)
    await _setup(hass, config_entry)
    await hass.async_block_till_done()
    assert _storage_key(config_entry) in hass_storage

    assert await hass.config_entries.async_remove(config_entry.entry_id)
    await hass.async_block_till_done()
    assert _storage_key(config_entry) not in hass_storage


async def test_offline_warning_is_logged_once(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_onboarding: MagicMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    freezer.move_to(WINTER_PEAK)
    await _setup(hass, config_entry)
    _go_offline(mock_onboarding)
    coordinator = config_entry.runtime_data.pricing

    for _ in range(3):
        assert not await coordinator.async_fetch_now()
    warnings = [
        record
        for record in caplog.records
        if record.levelname == "WARNING" and "Could not fetch pricing" in record.message
    ]
    assert len(warnings) == 1


def _fixture_snapshot() -> PricingSnapshot:
    chart = chart_file(chart_name(find_plan(TIME_OF_USE_PLAN), date(2026, 6, 15)))
    titles = parse_plan_titles(load_json_fixture("ecotricity/plan_mappings.json"))
    return PricingSnapshot(
        icp=parse_icp(load_network_fixture(DEFAULT_NETWORK, "icp.json")),
        plans=parse_plan_list(load_plan_list(DEFAULT_NETWORK, DEFAULT_PRICE_CATEGORY)).with_titles(
            titles
        ),
        fetched_at=datetime(2026, 6, 14, 20, 15, tzinfo=UTC),
        plan_titles=titles,
        charts={
            "/chart.png": read_chart(chart.read_bytes()),
            # A price cut off at the image's edge keeps its digits and an estimate.
            "/clipped.png": chart_reading(find_chart_where(has_clipped_price)),
        },
        charts_plan_id=plan_id(TIME_OF_USE_PLAN),
        chart_gaps=("Export today in 2026-06-01",),
        missing_chart_fetches=2,
    )


def _round_trip_snapshot() -> PricingSnapshot:
    """Return the fixture snapshot with a value in the fields the fixtures leave at a default."""
    snapshot = _fixture_snapshot()
    return replace(snapshot, icp=replace(snapshot.icp, generation_capacity_kw=5.0))


# Fields worked out when pricing, never saved.
NOT_SAVED = {(Plan, "chart_network_rates")}


def _saved_models(value: object, found: dict[type, list[object]]) -> None:
    """Collect every dataclass instance in a snapshot, by type."""
    if is_dataclass(value) and not isinstance(value, type):
        found.setdefault(type(value), []).append(value)
        for model_field in fields(value):
            _saved_models(getattr(value, model_field.name), found)
    elif isinstance(value, Mapping):
        for child in value.values():
            _saved_models(child, found)
    elif isinstance(value, tuple | list):
        for child in value:
            _saved_models(child, found)


def _default(model_field: Field[object]) -> object:
    if model_field.default is not MISSING:
        return model_field.default
    if model_field.default_factory is not MISSING:
        return model_field.default_factory()
    return MISSING


def test_round_trip_snapshot_sets_every_saved_field() -> None:
    # A field the snapshot only holds at its default would round-trip even if store.py
    # dropped it, so the round trip below would prove nothing about it.
    found: dict[type, list[object]] = {}
    _saved_models(_round_trip_snapshot(), found)

    unset = [
        f"{model.__name__}.{model_field.name}"
        for model, instances in found.items()
        for model_field in fields(model)
        if (model, model_field.name) not in NOT_SAVED
        and not any(
            getattr(instance, model_field.name)
            and getattr(instance, model_field.name) != _default(model_field)
            for instance in instances
        )
    ]
    assert found
    assert unset == []


def test_snapshot_round_trip() -> None:
    snapshot = _round_trip_snapshot()
    # Through JSON, as Home Assistant's store saves it.
    assert snapshot.charts
    clipped = snapshot.charts["/clipped.png"]
    assert any(
        entry.clipped and entry.estimate is not None
        for entry in (*clipped.import_entries, *clipped.export_entries)
    )
    saved = json.loads(json.dumps(_snapshot_dict(snapshot)))
    assert _snapshot(saved) == snapshot


async def test_pricing_saved_in_an_older_format_is_fetched_again(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    config_entry: MockConfigEntry,
    mock_onboarding: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    # Snapshots from before chart legends were read hold bar heights, which no longer mean
    # anything, so they're dropped and pricing is fetched again.
    freezer.move_to(WINTER_PEAK)
    old = _snapshot_dict(_fixture_snapshot())
    hass_storage[_storage_key(config_entry)] = {
        "version": STORAGE_VERSION - 1,
        "key": _storage_key(config_entry),
        "data": old,
    }

    await _setup(hass, config_entry)
    mock_onboarding.async_get_icp.assert_awaited()
    assert _state(hass, "current_import_price") != "unavailable"
    assert hass_storage[_storage_key(config_entry)]["version"] == STORAGE_VERSION


@pytest.mark.usefixtures("mock_onboarding")
async def test_saved_file_leaves_out_unused_personal_details(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(WINTER_PEAK)
    raw = load_network_fixture(DEFAULT_NETWORK, "icp.json")
    icp = parse_icp(raw)
    address = raw["content"]["address"]
    assert address["street"]
    assert address["vRegion"]
    await _setup(hass, config_entry)

    saved = json.dumps(hass_storage[_storage_key(config_entry)])
    assert "address" not in saved
    assert "region" not in saved
    assert str(address["street"]) not in saved
    assert f'"{address["vRegion"]}"' not in saved
    # What the sensors show is kept.
    assert TEST_ICP in saved
    for serial in icp.meter_serial_numbers:
        assert serial in saved


async def test_cost_starts_that_cant_be_read_are_left_out(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    store = CostStore(hass, "entry")
    after = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    starts = {
        "import": CostStart(frozenset({"a", "b"}), after),
        "export": CostStart(frozenset(), None),
    }
    await store.async_save(starts)
    assert await store.async_load() == starts

    # Without one, the side starts again from its latest costed hour.
    hass_storage["ecotricity_nz.entry.costs"]["data"]["import"]["after"] = "2026-06-15T12:00:00"
    assert await CostStore(hass, "entry").async_load() == {"export": starts["export"]}


async def test_export_gst_settings_that_cant_be_read_are_forgotten(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    store = CostStore(hass, "entry")
    after = datetime(2027, 2, 10, 3, 0, tzinfo=UTC)
    history = (
        ExportGstStart(registered=False, after=None),
        ExportGstStart(registered=True, after=after),
    )
    await store.async_save_export_gst(history)
    assert await store.async_load_export_gst() == history

    # Without them, export is taken as costed with the current setting.
    hass_storage["ecotricity_nz.entry.export_gst"]["data"][1]["registered"] = "yes"
    assert await CostStore(hass, "entry").async_load_export_gst() == ()


async def test_removing_the_cost_store_removes_the_export_gst_settings(hass: HomeAssistant) -> None:
    store = CostStore(hass, "entry")
    await store.async_save_export_gst((ExportGstStart(registered=True, after=None),))

    await store.async_remove()

    assert await CostStore(hass, "entry").async_load_export_gst() == ()


async def test_fetch_failures_that_cant_be_read_are_ignored(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    store = PricingStore(hass, "entry")
    backoff = FetchBackoff(
        icp=TEST_ICP,
        plan_id=plan_id(ANYTIME_PLAN),
        fetch_failures=2,
        attestation_failures=1,
        failed_at=datetime(2026, 6, 15, 20, 15, tzinfo=UTC),
    )
    await store.async_save_backoff(backoff)
    assert await store.async_load_backoff() == backoff

    # Without them, setup tries again straight away.
    hass_storage["ecotricity_nz.entry.backoff"]["data"]["failed_at"] = "2026-06-15T20:15:00"
    assert await PricingStore(hass, "entry").async_load_backoff() is None

    # They go with the entry, like the snapshot.
    await store.async_save_backoff(backoff)
    await store.async_remove()
    assert "ecotricity_nz.entry.backoff" not in hass_storage


def test_snapshot_needs_a_time_zone() -> None:
    saved = _snapshot_dict(_fixture_snapshot())
    saved["fetched_at"] = "2026-06-14T20:15:00"
    with pytest.raises(ValueError, match="time zone"):
        _snapshot(saved)


async def test_failed_chart_download_keeps_the_saved_reading(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_onboarding: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(WINTER_PEAK)
    await _setup(hass, config_entry)
    coordinator = config_entry.runtime_data.pricing

    # Everything else is fetched, but the charts can't be downloaded this time.
    mock_onboarding.async_get_chart.side_effect = EcotricityConnectionError("down")
    assert await coordinator.async_fetch_now()
    assert coordinator.data.tou_error is None
    assert _state(hass, "current_import_period") == "peak"


async def test_failed_fetches_back_off(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_onboarding: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(WINTER_PEAK)
    await _setup(hass, config_entry)
    coordinator = config_entry.runtime_data.pricing
    assert coordinator.update_interval == PRICING_CHECK_INTERVAL

    # Each failure in a row doubles the wait, up to the maximum.
    _go_offline(mock_onboarding)
    freezer.tick(PRICING_FETCH_INTERVAL)
    waits = []
    for _ in range(6):
        await coordinator.async_refresh()
        assert coordinator.update_interval is not None
        waits.append(coordinator.update_interval)
    assert waits == [timedelta(hours=hours) for hours in (1, 2, 4, 8, 8, 8)]
    assert waits[-1] == PRICING_RETRY_MAX_INTERVAL
    assert _state(hass, "current_import_price") != "unavailable"

    # A fetch that works goes back to the daily check.
    mock_onboarding.async_get_icp.side_effect = None
    mock_onboarding.async_get_plans.side_effect = None
    await coordinator.async_refresh()
    assert coordinator.update_interval == PRICING_CHECK_INTERVAL


async def test_long_outage_keeps_waiting_the_maximum(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_onboarding: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    # Weeks of failed fetches keep waiting the maximum, and the saved pricing keeps working.
    freezer.move_to(WINTER_PEAK)
    await _setup(hass, config_entry)
    coordinator = config_entry.runtime_data.pricing
    _go_offline(mock_onboarding)
    freezer.tick(PRICING_FETCH_INTERVAL)
    for _ in range(64):
        await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.update_interval == PRICING_RETRY_MAX_INTERVAL
    assert _state(hass, "current_import_price") != "unavailable"


async def test_failed_fetch_without_saved_pricing_says_when_to_retry(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_onboarding: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    # With nothing saved to fall back on, the update fails, and says to retry after the same
    # backoff as the coordinator's own interval.
    config_entry.add_to_hass(hass)
    _go_offline(mock_onboarding)
    coordinator = PricingCoordinator(
        hass, config_entry, mock_onboarding, NZ, PricingStore(hass, config_entry.entry_id)
    )

    for wait in (PRICING_RETRY_INTERVAL, 2 * PRICING_RETRY_INTERVAL):
        with pytest.raises(UpdateFailed) as failed:
            await coordinator._async_update_data()
        assert failed.value.retry_after == wait.total_seconds()
        assert coordinator.update_interval == wait
        freezer.tick(wait)


async def test_failed_refresh_action_doesnt_keep_backing_off(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_onboarding: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(WINTER_PEAK)
    await _setup(hass, config_entry)
    coordinator = config_entry.runtime_data.pricing

    # A requested fetch fails, but nothing else is due, so the next check settles back to daily.
    mock_onboarding.async_get_icp.side_effect = EcotricityConnectionError("down")
    assert not await coordinator.async_fetch_now()
    assert coordinator.update_interval == PRICING_RETRY_INTERVAL
    await coordinator.async_refresh()
    assert coordinator.update_interval == PRICING_CHECK_INTERVAL


def test_saved_charts_of_a_season_that_no_longer_applies_are_kept() -> None:
    # A season covered by another for the rest of its days isn't priced, so its saved charts are
    # kept rather than downloaded again.
    plan = find_plan_where(has_overlapping_seasons)
    inner = min(plan.seasons, key=lambda season: season.end - season.start)
    outer = max(plan.seasons, key=lambda season: season.end - season.start)
    plan = replace(plan, seasons=(outer, replace(inner, end=outer.end)))
    charts = dict.fromkeys(season_charts(plan, outer), ChartReading((), ()))

    assert season_explained(charts, plan, outer, inner.start + timedelta(days=14))
    assert not season_explained({}, plan, outer, inner.start + timedelta(days=14))
