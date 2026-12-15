"""Saved pricing, so prices and time-of-use windows keep working across restarts and offline.

Everything the pricing coordinator fetches from the onboarding site is kept here: ICP details,
plans (with their seasons and rates), plan names and the chart readings. Prices for any day are
worked out from this, so nothing needs fetching again until Ecotricity might have changed it.

Personal details no entity uses, such as the ICP's address, aren't parsed, so they never reach
the file. The ICP number and meter serial numbers are kept, because sensors show them.

The cost statistics' own store (`CostStore`) keeps where each side's costs start for the plan
that's costing them now, and which GST registration setting export was costed with when.
`ImportScheduleStore` keeps when the portal has imported meter data, to learn when to check for
usage.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.helpers.storage import Store

from .api import IcpDetails, MeterChannel, Plan, PlanList, Rate, RateUnit, Season
from .api.timeframes import ChartReading, LegendEntry
from .const import DOMAIN, LOGGER
from .schedule import ImportSchedule

if TYPE_CHECKING:
    from collections.abc import Mapping

    from homeassistant.core import HomeAssistant

# Version 2 reads chart legends rather than bar heights, and version 3 keeps each network rate's
# price category; older snapshots are fetched again.
STORAGE_VERSION = 3


class _SnapshotStore(Store[dict[str, Any]]):
    """A store that drops snapshots saved in an older format, so pricing is fetched again."""

    async def _async_migrate_func(
        self,
        old_major_version: int,
        old_minor_version: int,
        old_data: dict[str, Any],  # noqa: ARG002 - the signature Store calls
    ) -> dict[str, Any]:
        LOGGER.debug(
            "Discarding saved pricing in format %s.%s", old_major_version, old_minor_version
        )
        return {}


@dataclass(frozen=True, slots=True)
class PricingSnapshot:
    """Everything fetched from the onboarding site, and when."""

    icp: IcpDetails
    plans: PlanList
    """Plans with their customer-facing names applied."""
    fetched_at: datetime
    plan_titles: Mapping[str, str] = field(default_factory=dict)
    charts: Mapping[str, ChartReading] = field(default_factory=dict)
    """Chart readings by chart path."""
    charts_plan_id: str | None = None
    """The plan the charts were downloaded for."""
    chart_gaps: tuple[str, ...] = ()
    """The side and season of each chart this fetch left missing (see `PlanSlots.gaps`), on the
    day it was made."""
    missing_chart_fetches: int = 0
    """How many fetches in a row, up to and including this one, left charts missing, counted
    from the last that found a new gap."""


BACKOFF_STORAGE_VERSION = 1


@dataclass(frozen=True, slots=True)
class FetchBackoff:
    """Fetches setup needed that failed in a row, for the ICP and plan chosen when they did.

    Each setup retry starts a new coordinator, so they're saved, apart from the snapshot, as
    setup can need a fetch when there's no snapshot.
    """

    icp: str
    plan_id: str
    """The plan chosen in the options, or an empty string if none was."""
    fetch_failures: int
    attestation_failures: int
    """How many of those were refused by the onboarding site's security check."""
    failed_at: datetime
    """When the last of those failed."""


class PricingStore:
    """Load and save a config entry's pricing snapshot, and the fetches setup is waiting on."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Initialise the store."""
        self._store = _SnapshotStore(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.pricing")
        self._backoff: Store[dict[str, Any]] = Store(
            hass, BACKOFF_STORAGE_VERSION, f"{DOMAIN}.{entry_id}.backoff"
        )

    async def async_load(self) -> PricingSnapshot | None:
        """Return the saved snapshot, or None if there isn't a usable one."""
        raw = await self._store.async_load()
        if not raw:
            return None
        try:
            return _snapshot(raw)
        except (KeyError, TypeError, ValueError) as err:
            # A damaged or outdated file is no worse than none: the pricing is fetched again.
            LOGGER.warning("Ignoring the saved pricing, which can't be read: %s", err)
            return None

    async def async_save(self, snapshot: PricingSnapshot) -> None:
        """Save a snapshot."""
        await self._store.async_save(_snapshot_dict(snapshot))

    async def async_load_backoff(self) -> FetchBackoff | None:
        """Return the saved failures, or None if there aren't any that can be read."""
        raw = await self._backoff.async_load()
        if not raw:
            return None
        try:
            return FetchBackoff(
                icp=str(raw["icp"]),
                plan_id=str(raw["plan_id"]),
                fetch_failures=int(raw["fetch_failures"]),
                attestation_failures=int(raw["attestation_failures"]),
                failed_at=_aware(raw["failed_at"], "failed_at"),
            )
        except (KeyError, TypeError, ValueError) as err:
            # Without them, setup tries again straight away.
            LOGGER.warning("Ignoring the saved fetch failures, which can't be read: %s", err)
            return None

    async def async_save_backoff(self, backoff: FetchBackoff | None) -> None:
        """Save the failures, or delete them if None."""
        if backoff is None:
            await self._backoff.async_remove()
            return
        await self._backoff.async_save(
            {
                "icp": backoff.icp,
                "plan_id": backoff.plan_id,
                "fetch_failures": backoff.fetch_failures,
                "attestation_failures": backoff.attestation_failures,
                "failed_at": backoff.failed_at.isoformat(),
            }
        )

    async def async_remove(self) -> None:
        """Delete the saved snapshot and failures."""
        await self._store.async_remove()
        await self._backoff.async_remove()


COST_STORAGE_VERSION = 1


@dataclass(frozen=True, slots=True)
class CostStart:
    """Where a side's cost statistics start for the plan costing them now."""

    keys: frozenset[str]
    """The side's statistic keys (`CostKeys.statistic_keys`) for that plan."""
    after: datetime | None
    """The side's latest costed hour when they started, or None if it had none. Hours up to it
    were costed by another plan's statistics."""


@dataclass(frozen=True, slots=True)
class ExportGstStart:
    """The GST registration setting export compensation was costed with, from an hour on.

    The compensation statistic keeps the GST each hour was costed with (`export_carries_gst`),
    so the bill card needs to know which hours each setting costed.
    """

    registered: bool
    after: datetime | None
    """The compensation's latest costed hour when the setting started costing it, or None if it
    had none. Hours up to it were costed with the setting before."""


class CostStore:
    """Load and save where a config entry's cost statistics start, and how export was costed.

    Where they start is kept by side, and how export was costed is each GST registration setting
    it was costed with, from the hour it started (`ExportGstStart`).
    """

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Initialise the store."""
        self._store: Store[dict[str, Any]] = Store(
            hass, COST_STORAGE_VERSION, f"{DOMAIN}.{entry_id}.costs"
        )
        self._export_gst: Store[list[dict[str, Any]]] = Store(
            hass, COST_STORAGE_VERSION, f"{DOMAIN}.{entry_id}.export_gst"
        )

    async def async_load(self) -> dict[str, CostStart]:
        """Return each side's start, by side, leaving out any that can't be read."""
        raw = await self._store.async_load() or {}
        starts: dict[str, CostStart] = {}
        for side, value in raw.items():
            try:
                after = _aware(value["after"], "after") if value["after"] else None
                starts[side] = CostStart(frozenset(str(key) for key in value["keys"]), after)
            except (KeyError, TypeError, ValueError) as err:
                # Without it, the side starts again from its latest costed hour.
                LOGGER.warning(
                    "Ignoring where the %s costs start, which can't be read: %s", side, err
                )
        return starts

    async def async_save(self, starts: Mapping[str, CostStart]) -> None:
        """Save each side's start."""
        await self._store.async_save(
            {
                side: {
                    "keys": sorted(start.keys),
                    "after": start.after.isoformat() if start.after else None,
                }
                for side, start in starts.items()
            }
        )

    async def async_load_export_gst(self) -> tuple[ExportGstStart, ...]:
        """Return each GST registration setting export was costed with, oldest first.

        None can be read from a file that can't be read, as if export had never been costed.
        """
        raw = await self._export_gst.async_load() or []
        try:
            return tuple(
                ExportGstStart(
                    registered=_strict_bool(value["registered"]),
                    after=_aware(value["after"], "after") if value["after"] else None,
                )
                for value in raw
            )
        except (KeyError, TypeError, ValueError) as err:
            LOGGER.warning(
                "Ignoring the GST registration export was costed with, which can't be read: %s",
                err,
            )
            return ()

    async def async_save_export_gst(self, history: tuple[ExportGstStart, ...]) -> None:
        """Save each GST registration setting export was costed with, oldest first."""
        await self._export_gst.async_save(
            [
                {
                    "registered": start.registered,
                    "after": start.after.isoformat() if start.after else None,
                }
                for start in history
            ]
        )

    async def async_remove(self) -> None:
        """Delete the saved starts and GST registration settings."""
        await self._store.async_remove()
        await self._export_gst.async_remove()


SCHEDULE_STORAGE_VERSION = 1


class ImportScheduleStore:
    """Load and save when the portal has imported meter data for a config entry."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Initialise the store."""
        self._store: Store[dict[str, Any]] = Store(
            hass, SCHEDULE_STORAGE_VERSION, f"{DOMAIN}.{entry_id}.import_schedule"
        )

    async def async_load(self) -> ImportSchedule | None:
        """Return the saved schedule, or None if there isn't one that can be read."""
        raw = await self._store.async_load()
        if not raw:
            return None
        try:
            return ImportSchedule(
                offset=timedelta(seconds=float(raw["offset"])),
                imports=tuple(_aware(value, "imports") for value in raw["imports"]),
            )
        except (KeyError, TypeError, ValueError) as err:
            # Without it, the schedule is learnt again from the next import time.
            LOGGER.warning("Ignoring the saved import times, which can't be read: %s", err)
            return None

    async def async_save(self, schedule: ImportSchedule) -> None:
        """Save a schedule."""
        await self._store.async_save(
            {
                "offset": schedule.offset.total_seconds(),
                "imports": [instant.isoformat() for instant in schedule.imports],
            }
        )

    async def async_remove(self) -> None:
        """Delete the saved schedule."""
        await self._store.async_remove()


def _snapshot_dict(snapshot: PricingSnapshot) -> dict[str, Any]:
    return {
        "icp": _icp_dict(snapshot.icp),
        "plans": {
            "default": _plan_dict(snapshot.plans.default),
            "alternative": (
                _plan_dict(snapshot.plans.alternative) if snapshot.plans.alternative else None
            ),
            "others": [_plan_dict(plan) for plan in snapshot.plans.others],
        },
        "fetched_at": snapshot.fetched_at.isoformat(),
        "plan_titles": dict(snapshot.plan_titles),
        "charts": {path: _chart_dict(chart) for path, chart in snapshot.charts.items()},
        "charts_plan_id": snapshot.charts_plan_id,
        "chart_gaps": list(snapshot.chart_gaps),
        "missing_chart_fetches": snapshot.missing_chart_fetches,
    }


def _snapshot(raw: dict[str, Any]) -> PricingSnapshot:
    plans = raw["plans"]
    fetched_at = _aware(raw["fetched_at"], "fetched_at")
    return PricingSnapshot(
        icp=_icp(raw["icp"]),
        plans=PlanList(
            default=_plan(plans["default"]),
            alternative=_plan(plans["alternative"]) if plans["alternative"] else None,
            others=tuple(_plan(plan) for plan in plans["others"]),
        ),
        fetched_at=fetched_at,
        plan_titles={str(key): str(value) for key, value in raw["plan_titles"].items()},
        charts={str(path): _chart(chart) for path, chart in raw["charts"].items()},
        charts_plan_id=raw["charts_plan_id"],
        chart_gaps=tuple(str(gap) for gap in raw["chart_gaps"]),
        missing_chart_fetches=int(raw["missing_chart_fetches"]),
    )


def _aware(value: str, name: str) -> datetime:
    instant = datetime.fromisoformat(value)
    if instant.tzinfo is None:
        raise ValueError(f"{name} has no time zone")
    return instant


def _strict_bool(value: object) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{value!r} isn't true or false")
    return value


def _date_str(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


def _date(value: str | None) -> date | None:
    return date.fromisoformat(value) if value is not None else None


def _icp_dict(icp: IcpDetails) -> dict[str, Any]:
    return {
        "icp": icp.icp,
        "network_code": icp.network_code,
        "network_name": icp.network_name,
        "price_category": icp.price_category,
        "price_category_description": icp.price_category_description,
        "retailer_code": icp.retailer_code,
        "retailer_name": icp.retailer_name,
        "meter_type": icp.meter_type,
        "channels": [
            {
                "serial_number": channel.serial_number,
                "register_code": channel.register_code,
                "channel_number": channel.channel_number,
                "energy_flow": channel.energy_flow,
                "settlement": channel.settlement,
            }
            for channel in icp.channels
        ],
        "smart_meter": icp.smart_meter,
        "generation_capacity_kw": icp.generation_capacity_kw,
        "certification_expiry": _date_str(icp.certification_expiry),
        "loss_factor_consumption": icp.loss_factor_consumption,
        "loss_factor_generation": icp.loss_factor_generation,
    }


def _icp(raw: dict[str, Any]) -> IcpDetails:
    return IcpDetails(
        icp=raw["icp"],
        network_code=raw["network_code"],
        network_name=raw["network_name"],
        price_category=raw["price_category"],
        price_category_description=raw["price_category_description"],
        retailer_code=raw["retailer_code"],
        retailer_name=raw["retailer_name"],
        meter_type=raw["meter_type"],
        channels=tuple(
            MeterChannel(
                serial_number=channel["serial_number"],
                register_code=channel["register_code"],
                channel_number=channel["channel_number"],
                energy_flow=channel["energy_flow"],
                settlement=channel["settlement"],
            )
            for channel in raw["channels"]
        ),
        smart_meter=raw["smart_meter"],
        generation_capacity_kw=raw["generation_capacity_kw"],
        certification_expiry=_date(raw["certification_expiry"]),
        loss_factor_consumption=raw["loss_factor_consumption"],
        loss_factor_generation=raw["loss_factor_generation"],
    )


def _rate_dict(rate: Rate) -> dict[str, Any]:
    return {
        "description": rate.description,
        "charge": rate.charge,
        "register_type": rate.register_type,
        "unit": rate.unit.value,
        "price": rate.price,
        "is_network": rate.is_network,
        "season": rate.season,
        "valid_start": _date_str(rate.valid_start),
        "valid_end": _date_str(rate.valid_end),
        "price_category": rate.price_category,
    }


def _rate(raw: dict[str, Any]) -> Rate:
    return Rate(
        description=raw["description"],
        charge=raw["charge"],
        register_type=raw["register_type"],
        unit=RateUnit(raw["unit"]),
        price=float(raw["price"]),
        is_network=raw["is_network"],
        season=raw["season"],
        valid_start=_date(raw["valid_start"]),
        valid_end=_date(raw["valid_end"]),
        price_category=raw["price_category"],
    )


def _plan_dict(plan: Plan) -> dict[str, Any]:
    return {
        "id": plan.id,
        "code": plan.code,
        "description": plan.description,
        "network": plan.network,
        "price_category": plan.price_category,
        "retail_rates": [_rate_dict(rate) for rate in plan.retail_rates],
        "network_rates": [_rate_dict(rate) for rate in plan.network_rates],
        "seasons": [
            {"name": season.name, "start": season.start.isoformat(), "end": season.end.isoformat()}
            for season in plan.seasons
        ],
        "timeframe_chart_weekday": plan.timeframe_chart_weekday,
        "timeframe_chart_weekend": plan.timeframe_chart_weekend,
        "title": plan.title,
    }


def _plan(raw: dict[str, Any]) -> Plan:
    return Plan(
        id=raw["id"],
        code=raw["code"],
        description=raw["description"],
        network=raw["network"],
        price_category=raw["price_category"],
        retail_rates=tuple(_rate(rate) for rate in raw["retail_rates"]),
        network_rates=tuple(_rate(rate) for rate in raw["network_rates"]),
        seasons=tuple(
            Season(
                name=season["name"],
                start=date.fromisoformat(season["start"]),
                end=date.fromisoformat(season["end"]),
            )
            for season in raw["seasons"]
        ),
        timeframe_chart_weekday=raw["timeframe_chart_weekday"],
        timeframe_chart_weekend=raw["timeframe_chart_weekend"],
        title=raw["title"],
    )


def _entry_dict(entry: LegendEntry) -> list[Any]:
    return [entry.start, entry.end, entry.text, entry.clipped, entry.estimate]


def _entry(raw: list[Any]) -> LegendEntry:
    start, end, text, clipped, estimate = raw
    return LegendEntry(
        start=int(start),
        end=int(end),
        text=str(text),
        clipped=bool(clipped),
        estimate=None if estimate is None else float(estimate),
    )


def _chart_dict(chart: ChartReading) -> dict[str, Any]:
    return {
        "import": [_entry_dict(entry) for entry in chart.import_entries],
        "export": [_entry_dict(entry) for entry in chart.export_entries],
    }


def _chart(raw: dict[str, Any]) -> ChartReading:
    return ChartReading(
        import_entries=tuple(_entry(entry) for entry in raw["import"]),
        export_entries=tuple(_entry(entry) for entry in raw["export"]),
    )
