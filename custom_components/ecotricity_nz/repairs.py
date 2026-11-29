"""Repairs for Ecotricity NZ: the fix for the GST registration question."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import probatio
from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult

from .config_flow import gst_options, gst_schema

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .coordinator import EcotricityConfigEntry


class GstRegistrationFlow(RepairsFlow):
    """Ask whether the customer is GST registered, and save it in the entry's options."""

    def __init__(self, entry: EcotricityConfigEntry | None) -> None:
        """Remember the entry the issue is for, or None if it's since been removed."""
        self._entry = entry

    async def async_step_init(
        self,
        user_input: dict[str, Any] | None = None,  # noqa: ARG002 - the issue's data, not an answer
    ) -> RepairsFlowResult:
        """Start the flow. Home Assistant passes this step the issue's data, so it asks nothing."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Ask the question, and save the answer to the entry's options."""
        entry = self._entry
        if entry is None:
            return self.async_abort(reason="entry_removed")
        errors: dict[str, str] = {}
        if user_input is not None:
            gst, errors = gst_options(entry.options, user_input)
            if not errors:
                self.hass.config_entries.async_update_entry(entry, options={**entry.options, **gst})
                # Export prices and cost statistics follow the answer once the entry reloads.
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
                return self.async_create_entry(data={})
        return self.async_show_form(
            step_id="confirm",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(gst_schema(entry.options)), user_input or {}
            ),
            description_placeholders={"title": entry.title},
            errors=errors,
        )


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,  # noqa: ARG001 - signature set by Home Assistant
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    """Return the flow that fixes an issue. GST registration is the only fixable one."""
    entry_id = str((data or {}).get("entry_id"))
    return GstRegistrationFlow(hass.config_entries.async_get_entry(entry_id))
