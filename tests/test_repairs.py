"""Tests for the GST registration question: its repair issue, fix flow and options."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component

from custom_components.ecotricity_nz.api import EcotricityConnectionError
from custom_components.ecotricity_nz.const import (
    CONF_GST_REGISTERED,
    CONF_INCLUDE_GST_EXPORT,
    CONF_INCLUDE_GST_IMPORT,
    CONF_PLAN_ID,
    DOMAIN,
    EXPORT_GST_REGISTERED_ONLY_FROM,
    GST_FACTOR,
    ISSUE_GST_REGISTRATION,
    PRICING_RETRY_INTERVAL,
)
from custom_components.ecotricity_nz.repairs import async_create_fix_flow
from tests.conftest import NZ, TEST_ICP, WINTER_PEAK

if TYPE_CHECKING:
    from freezegun.api import FrozenDateTimeFactory
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant_custom_component.common import MockConfigEntry

pytestmark = pytest.mark.freeze_time(WINTER_PEAK)


async def _setup(hass: HomeAssistant, entry: MockConfigEntry, **options: Any) -> None:
    """Set the entry up with the GST registration question unanswered, plus `options`."""
    entry.add_to_hass(hass)
    unanswered = {key: value for key, value in entry.options.items() if key != CONF_GST_REGISTERED}
    hass.config_entries.async_update_entry(entry, options={**unanswered, **options})
    assert await async_setup_component(hass, "repairs", {})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


def _issue_id(entry: MockConfigEntry) -> str:
    return f"{ISSUE_GST_REGISTRATION}_{entry.entry_id}"


async def _fix(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    manager = repairs_flow_manager(hass)
    assert manager is not None
    return dict(await manager.async_init(DOMAIN, data={"issue_id": _issue_id(entry)}))


async def _answer(hass: HomeAssistant, flow_id: str, **answer: bool) -> dict[str, Any]:
    manager = repairs_flow_manager(hass)
    assert manager is not None
    return dict(await manager.async_configure(flow_id, answer))


@pytest.mark.usefixtures("mock_onboarding")
async def test_icp_with_export_is_asked_until_it_answers(
    hass: HomeAssistant, config_entry: MockConfigEntry, issue_registry: ir.IssueRegistry
) -> None:
    await _setup(hass, config_entry)
    issue = issue_registry.async_get_issue(DOMAIN, _issue_id(config_entry))
    assert issue is not None
    assert issue.is_fixable

    result = await _fix(hass, config_entry)
    assert result["type"] is FlowResultType.FORM
    result = await _answer(
        hass, result["flow_id"], **{CONF_GST_REGISTERED: False, CONF_INCLUDE_GST_EXPORT: False}
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert config_entry.options[CONF_GST_REGISTERED] is False
    assert config_entry.options[CONF_INCLUDE_GST_EXPORT] is False
    # The rest of the options are kept, and the entry reloads without the issue.
    assert config_entry.options[CONF_PLAN_ID]
    assert issue_registry.async_get_issue(DOMAIN, _issue_id(config_entry)) is None


@pytest.mark.usefixtures("mock_onboarding")
async def test_gst_registered_answer_shows_gst_on_export_by_default(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    await _setup(hass, config_entry, **{CONF_INCLUDE_GST_EXPORT: False})

    result = await _fix(hass, config_entry)
    # Not registered yet, so neither is ticked.
    defaults = {str(key): key.default() for key in result["data_schema"].schema}
    assert defaults == {CONF_GST_REGISTERED: False, CONF_INCLUDE_GST_EXPORT: False}
    await _answer(
        hass, result["flow_id"], **{CONF_GST_REGISTERED: True, CONF_INCLUDE_GST_EXPORT: False}
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert config_entry.options[CONF_GST_REGISTERED] is True
    assert config_entry.options[CONF_INCLUDE_GST_EXPORT] is True


@pytest.mark.usefixtures("mock_onboarding")
async def test_fix_flow_needs_gst_registration_for_gst_on_export(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    await _setup(hass, config_entry)

    result = await _fix(hass, config_entry)
    result = await _answer(
        hass, result["flow_id"], **{CONF_GST_REGISTERED: False, CONF_INCLUDE_GST_EXPORT: True}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_INCLUDE_GST_EXPORT: "export_gst_not_registered"}
    assert CONF_GST_REGISTERED not in config_entry.options


async def test_fix_flow_for_a_removed_entry_aborts(hass: HomeAssistant) -> None:
    flow = await async_create_fix_flow(hass, "gst_registration_gone", {"entry_id": "gone"})
    flow.hass = hass

    result = await flow.async_step_init()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "entry_removed"


async def test_icp_without_export_is_never_asked(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_onboarding: MagicMock,
    issue_registry: ir.IssueRegistry,
) -> None:
    icp = mock_onboarding.async_get_icp.return_value
    mock_onboarding.async_get_icp.return_value = replace(
        icp, channels=tuple(channel for channel in icp.channels if channel.register_code != "EG")
    )
    await _setup(hass, config_entry)

    assert issue_registry.async_get_issue(DOMAIN, _issue_id(config_entry)) is None
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert CONF_GST_REGISTERED not in result["data_schema"].schema


@pytest.mark.usefixtures("mock_onboarding")
async def test_options_answer_the_question_and_show_gst_on_export_once_registered(
    hass: HomeAssistant, config_entry: MockConfigEntry, issue_registry: ir.IssueRegistry
) -> None:
    await _setup(hass, config_entry, **{CONF_INCLUDE_GST_EXPORT: False})

    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_INCLUDE_GST_IMPORT: True,
            CONF_GST_REGISTERED: True,
            CONF_INCLUDE_GST_EXPORT: False,
        },
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert config_entry.options[CONF_GST_REGISTERED] is True
    assert config_entry.options[CONF_INCLUDE_GST_EXPORT] is True
    assert issue_registry.async_get_issue(DOMAIN, _issue_id(config_entry)) is None

    # Once registered, turning it off again is kept.
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    defaults = {str(key): key.default() for key in result["data_schema"].schema}
    assert defaults[CONF_INCLUDE_GST_EXPORT] is True
    await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_INCLUDE_GST_IMPORT: True,
            CONF_GST_REGISTERED: True,
            CONF_INCLUDE_GST_EXPORT: False,
        },
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert config_entry.options[CONF_INCLUDE_GST_EXPORT] is False


@pytest.mark.usefixtures("mock_onboarding")
async def test_export_price_has_gst_until_the_cutoff_after_saying_not_gst_registered(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    # A registered customer who hides GST on export, then says they aren't registered: before
    # the cutoff everyone is paid GST on export, so the price shows it whatever the options say.
    await _setup(hass, config_entry, **{CONF_GST_REGISTERED: True, CONF_INCLUDE_GST_EXPORT: False})
    without_gst = float(_export_price(hass))

    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_INCLUDE_GST_IMPORT: True,
            CONF_GST_REGISTERED: False,
            CONF_INCLUDE_GST_EXPORT: False,
        },
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert config_entry.options[CONF_GST_REGISTERED] is False
    assert config_entry.options[CONF_INCLUDE_GST_EXPORT] is False
    assert WINTER_PEAK.astimezone(NZ).date() < EXPORT_GST_REGISTERED_ONLY_FROM
    assert float(_export_price(hass)) == pytest.approx(without_gst * GST_FACTOR, abs=1e-4)


def _export_price(hass: HomeAssistant) -> str:
    state = hass.states.get(f"sensor.icp_{TEST_ICP.lower()}_current_export_price")
    assert state is not None
    return state.state


@pytest.mark.usefixtures("mock_onboarding")
async def test_options_need_gst_registration_for_gst_on_export(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    await _setup(hass, config_entry)

    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_INCLUDE_GST_IMPORT: True,
            CONF_GST_REGISTERED: False,
            CONF_INCLUDE_GST_EXPORT: True,
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_INCLUDE_GST_EXPORT: "export_gst_not_registered"}


async def test_options_submitted_after_the_entry_loads_keep_the_gst_registration(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_onboarding: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    # The form is shown while setup is retrying, so it doesn't ask about GST registration, and
    # the entry loads before it's submitted.
    icp = mock_onboarding.async_get_icp.return_value
    mock_onboarding.async_get_icp.side_effect = EcotricityConnectionError("down")
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry,
        options={
            **config_entry.options,
            CONF_GST_REGISTERED: True,
            CONF_INCLUDE_GST_EXPORT: True,
        },
    )
    await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert CONF_GST_REGISTERED not in result["data_schema"].schema

    # Setup only tries again once its backoff has passed.
    mock_onboarding.async_get_icp.side_effect = None
    mock_onboarding.async_get_icp.return_value = icp
    freezer.tick(PRICING_RETRY_INTERVAL + timedelta(minutes=1))
    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert config_entry.state is ConfigEntryState.LOADED
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_INCLUDE_GST_IMPORT: False}
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert config_entry.options[CONF_INCLUDE_GST_IMPORT] is False
    assert config_entry.options[CONF_GST_REGISTERED] is True
    assert config_entry.options[CONF_INCLUDE_GST_EXPORT] is True


@pytest.mark.usefixtures("mock_onboarding")
async def test_removing_the_entry_removes_its_repair_issues(
    hass: HomeAssistant, config_entry: MockConfigEntry, issue_registry: ir.IssueRegistry
) -> None:
    await _setup(hass, config_entry)
    issue = issue_registry.async_get_issue(DOMAIN, _issue_id(config_entry))
    assert issue is not None
    # The title names the ICP, for installs with more than one.
    assert issue.translation_placeholders == {"icp": TEST_ICP}
    # Another entry's issue stays.
    ir.async_create_issue(
        hass,
        DOMAIN,
        "plan_not_found_other_entry",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="plan_not_found",
    )

    assert await hass.config_entries.async_remove(config_entry.entry_id)
    await hass.async_block_till_done()

    assert issue_registry.async_get_issue(DOMAIN, _issue_id(config_entry)) is None
    assert issue_registry.async_get_issue(DOMAIN, "plan_not_found_other_entry") is not None
