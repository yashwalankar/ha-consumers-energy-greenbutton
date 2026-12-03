"""Sensor platform for Consumers Energy Green Button."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
)

try:  # HA 2025.4+
    from homeassistant.components.recorder.models import StatisticMeanType
except ImportError:  # pragma: no cover - older HA
    StatisticMeanType = None
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import ConsumersEnergyConfigEntry
from .const import (
    DOMAIN,
    STAT_ELECTRICITY_ENERGY,
    STAT_ELECTRICITY_COST,
)
from .api import IntervalReading
from .coordinator import ConsumersEnergyCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConsumersEnergyConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up sensors and inject statistics into recorder."""
    coordinator: ConsumersEnergyCoordinator = entry.runtime_data

    entities = [
        ConsumersEnergyReadingCountSensor(coordinator, entry),
        ConsumersEnergyLastUpdatedSensor(coordinator, entry),
    ]
    async_add_entities(entities)

    # Serialize injections: get_last_statistics reads the DB, so two
    # overlapping runs would both start from the same last sum and the
    # second batch would overwrite the first with wrong cumulative sums.
    lock = asyncio.Lock()

    async def _inject() -> None:
        async with lock:
            await _inject_statistics(hass, coordinator)

    # Inject historical statistics into HA recorder for Energy Dashboard
    await _inject()

    # Also inject on every coordinator update. Unsubscribe on unload so a
    # reload doesn't leave a listener (and its polling timer) behind.
    entry.async_on_unload(
        coordinator.async_add_listener(
            lambda: entry.async_create_background_task(
                hass, _inject(), f"{DOMAIN}_inject_statistics"
            )
        )
    )


def _hourly_buckets(
    readings: list[IntervalReading],
) -> list[tuple[datetime, float, float | None]]:
    """Aggregate readings into top-of-hour UTC buckets.

    HA's recorder rejects external statistics whose start is not aligned to
    the top of the hour, so sub-hourly (e.g. 15-minute) intervals must be
    summed per hour. Returns (hour_start, kwh, cost_or_None) sorted by time.
    The newest bucket is dropped if it doesn't yet cover a full hour, since
    once injected it would never be revisited.
    """
    buckets: dict[datetime, list] = {}
    for r in readings:
        hour = r.start.astimezone(timezone.utc).replace(
            minute=0, second=0, microsecond=0
        )
        b = buckets.setdefault(hour, [0.0, None, 0])
        b[0] += r.value_kwh
        if r.cost_usd is not None:
            b[1] = (b[1] or 0.0) + float(r.cost_usd)
        b[2] += r.duration_seconds or 0

    ordered = sorted(buckets.items())
    if ordered and ordered[-1][1][2] < 3600:
        ordered.pop()
    return [(hour, b[0], b[1]) for hour, b in ordered]


async def _last_stat(
    hass: HomeAssistant, statistic_id: str
) -> tuple[float, datetime | None]:
    """Return (last_sum, last_start) for a statistic, or (0.0, None)."""
    last_stats = await get_instance(hass).async_add_executor_job(
        get_last_statistics, hass, 1, statistic_id, True, {"sum"}
    )
    if last_stats and statistic_id in last_stats:
        last_entry = last_stats[statistic_id][0]
        return (
            last_entry.get("sum") or 0.0,
            datetime.fromtimestamp(last_entry["start"], tz=timezone.utc),
        )
    return 0.0, None


def _metadata(name: str, statistic_id: str, unit: str, unit_class: str | None) -> StatisticMetaData:
    """Build StatisticMetaData compatible with old and new HA versions."""
    meta: dict = {
        "has_sum": True,
        "name": name,
        "source": DOMAIN,
        "statistic_id": statistic_id,
        "unit_of_measurement": unit,
    }
    if StatisticMeanType is not None:
        # HA 2025.4+: has_mean is deprecated in favour of mean_type,
        # and unit_class is expected alongside the unit.
        meta["mean_type"] = StatisticMeanType.NONE
        meta["unit_class"] = unit_class
    else:
        meta["has_mean"] = False
    return meta  # type: ignore[return-value]


async def _inject_statistics(
    hass: HomeAssistant,
    coordinator: ConsumersEnergyCoordinator,
) -> None:
    """Inject Green Button readings into HA statistics for Energy Dashboard."""
    readings = coordinator.latest_readings
    if not readings:
        return

    hourly = _hourly_buckets(readings)

    # Find the last statistic already inserted for each series so we only
    # append, and continue each cumulative sum from where it left off.
    energy_sum, energy_last_dt = await _last_stat(hass, STAT_ELECTRICITY_ENERGY)
    cost_sum, cost_last_dt = await _last_stat(hass, STAT_ELECTRICITY_COST)

    energy_stats: list[StatisticData] = []
    cost_stats: list[StatisticData] = []

    for hour, kwh, cost in hourly:
        if energy_last_dt is None or hour > energy_last_dt:
            energy_sum += kwh
            energy_stats.append(StatisticData(start=hour, sum=energy_sum, state=kwh))

        if cost is not None and (cost_last_dt is None or hour > cost_last_dt):
            # sum must be cumulative for the Energy Dashboard, which
            # computes per-period cost as the difference between sums.
            cost_sum += cost
            cost_stats.append(StatisticData(start=hour, sum=cost_sum, state=cost))

    if not energy_stats and not cost_stats:
        _LOGGER.debug("No new readings to inject into statistics")
        return

    if energy_stats:
        _LOGGER.info(
            "Injecting %d new hourly energy statistics into recorder",
            len(energy_stats),
        )
        async_add_external_statistics(
            hass,
            _metadata(
                "Consumers Energy Electricity",
                STAT_ELECTRICITY_ENERGY,
                UnitOfEnergy.KILO_WATT_HOUR,
                "energy",
            ),
            energy_stats,
        )

    if cost_stats:
        async_add_external_statistics(
            hass,
            _metadata(
                "Consumers Energy Electricity Cost",
                STAT_ELECTRICITY_COST,
                "USD",
                None,
            ),
            cost_stats,
        )

    # Wait for the recorder to commit so the next run's get_last_statistics
    # sees these rows instead of re-adding them on top of a stale sum.
    await get_instance(hass).async_block_till_done()


class ConsumersEnergyBaseSensor(CoordinatorEntity, SensorEntity):
    """Base class for Consumers Energy sensors."""

    def __init__(
        self,
        coordinator: ConsumersEnergyCoordinator,
        entry,
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "Consumers Energy Green Button",
            "manufacturer": "Consumers Energy",
            "model": "Green Button Connect",
        }


class ConsumersEnergyReadingCountSensor(ConsumersEnergyBaseSensor):
    """Shows how many interval readings have been collected."""

    _attr_name = "Consumers Energy Reading Count"
    _attr_icon = "mdi:counter"
    _attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def unique_id(self) -> str:
        return f"{self._entry.entry_id}_reading_count"

    @property
    def native_value(self) -> int | None:
        if self.coordinator.data:
            return self.coordinator.data.get("reading_count", 0)
        return None


class ConsumersEnergyLastUpdatedSensor(ConsumersEnergyBaseSensor):
    """Shows the timestamp of the most recent interval reading."""

    _attr_name = "Consumers Energy Last Reading"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:clock-check"

    @property
    def unique_id(self) -> str:
        return f"{self._entry.entry_id}_last_reading"

    @property
    def native_value(self) -> datetime | None:
        readings = coordinator_readings(self.coordinator)
        if readings:
            return readings[-1].start
        return None


def coordinator_readings(coordinator: ConsumersEnergyCoordinator):
    """Helper to safely get readings from coordinator."""
    return coordinator.latest_readings or []
