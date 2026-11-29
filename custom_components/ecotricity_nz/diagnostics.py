"""Diagnostics for Ecotricity NZ."""

from __future__ import annotations

from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from homeassistant.components.diagnostics import async_redact_data

from .const import CONF_ACCOUNT_NUMBER, CONF_ICP, CONF_PASSWORD

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .coordinator import EcotricityConfigEntry

TO_REDACT = {
    CONF_ACCOUNT_NUMBER,
    CONF_PASSWORD,
    CONF_ICP,
    "serial_number",
    "indicator_id",
    "title",
    "unique_id",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,  # noqa: ARG001 - signature set by Home Assistant
    entry: EcotricityConfigEntry,
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    runtime = entry.runtime_data
    pricing = runtime.pricing.data
    consumption = runtime.consumption.data if runtime.consumption else None
    return async_redact_data(
        {
            "entry": entry.as_dict(),
            "pricing": {
                # Not "icp", which is redacted as a key and would hide the whole block.
                "icp_details": _lists(asdict(pricing.icp)),
                "plan": {
                    "id": pricing.plan.id,
                    "code": pricing.plan.code,
                    "description": pricing.plan.description,
                    # Not "title", which is redacted to hide the entry title.
                    "name": pricing.plan.name,
                    "seasons": [asdict(season) for season in pricing.plan.seasons],
                },
                "available_plans": [plan.name for plan in pricing.plans.all_plans],
                "fetched_at": pricing.fetched_at,
                "day": pricing.day,
                "season": asdict(pricing.season) if pricing.season else None,
                "pricing": asdict(pricing.pricing),
                "periods": _lists(asdict(pricing.periods)),
                "tou_error": pricing.tou_error,
                "missing_charts": list(pricing.missing_charts),
                "later_errors": list(pricing.later_errors),
            },
            "consumption": asdict(consumption) if consumption else None,
            "consumption_last_update_success": (
                runtime.consumption.last_update_success if runtime.consumption else None
            ),
            "consumption_schedule": (
                runtime.consumption.schedule_diagnostics() if runtime.consumption else None
            ),
        },
        TO_REDACT,
    )


def _lists(value: Any) -> Any:  # noqa: ANN401 - walks arbitrary dataclass output
    """Turn tuples and sets into lists.

    async_redact_data only looks inside lists, and Home Assistant's JSON encoder writes a set as
    its repr, so sets become sorted lists.
    """
    if isinstance(value, dict):
        return {key: _lists(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_lists(item) for item in value]
    if isinstance(value, set | frozenset):
        return [_lists(item) for item in sorted(value, key=str)]
    return value
