"""Sensor platform for Consumers Energy Green Button."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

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
from homeassistant.const import UnitOfEnergy, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import ConsumersEnergyConfigEntry
from .const import (
    DOMAIN,
    STAT_ELECTRICITY_ENERGY,
    STAT_ELECTRICITY_COST,
    STAT_GAS_COST,
    STAT_GAS_VOLUME,
)
from .api import GasBill, IntervalReading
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
    if coordinator.gas_meter_uids:
        entities += [
            ConsumersEnergyGasLastBillUsageSensor(coordinator, entry),
            ConsumersEnergyGasLastBillCostSensor(coordinator, entry),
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


def _gas_daily(
    bills: list[GasBill],
) -> list[tuple[datetime, float, float | None]]:
    """Spread each monthly gas bill evenly over the days it covers.

    Returns (chunk_start, ft3, cost_or_None) sorted by time, one entry per
    24h chunk starting at the bill's start hour, so the Energy Dashboard
    shows a daily average instead of one spike per month. Bills from
    multiple gas meters that share a chunk are summed.
    """
    chunks: dict[datetime, list] = {}
    for bill in bills:
        start = bill.start.astimezone(timezone.utc).replace(
            minute=0, second=0, microsecond=0
        )
        end = bill.end.astimezone(timezone.utc)
        total = (end - start).total_seconds()
        if total <= 0:
            continue
        t = start
        while t < end:
            nxt = min(t + timedelta(days=1), end)
            frac = (nxt - t).total_seconds() / total
            c = chunks.setdefault(t, [0.0, None])
            c[0] += bill.volume_ft3 * frac
            if bill.cost_usd is not None:
                c[1] = (c[1] or 0.0) + bill.cost_usd * frac
            t = nxt
    return [(t, c[0], c[1]) for t, c in sorted(chunks.items())]


def _build_series(
    rows: list[tuple[datetime, float | None]],
    last_sum: float,
    last_dt: datetime | None,
) -> list[StatisticData]:
    """Turn (start, value) rows into cumulative StatisticData after last_dt."""
    stats: list[StatisticData] = []
    running = last_sum
    for start, value in rows:
        if value is None or (last_dt is not None and start <= last_dt):
            continue
        running += value
        stats.append(StatisticData(start=start, sum=running, state=value))
    return stats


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
    """Inject readings and gas bills into HA statistics for Energy Dashboard.

    Each series is append-only: we look up the last stored hour and sum,
    then add only newer rows, continuing the cumulative sum (the Energy
    Dashboard computes usage/cost per period as the difference of sums).
    """
    hourly = _hourly_buckets(coordinator.latest_readings)
    gas = _gas_daily(coordinator.gas_bills)

    series = [
        (
            "Consumers Energy Electricity",
            STAT_ELECTRICITY_ENERGY,
            UnitOfEnergy.KILO_WATT_HOUR,
            "energy",
            [(t, kwh) for t, kwh, _ in hourly],
        ),
        (
            "Consumers Energy Electricity Cost",
            STAT_ELECTRICITY_COST,
            "USD",
            None,
            [(t, cost) for t, _, cost in hourly],
        ),
        (
            "Consumers Energy Gas",
            STAT_GAS_VOLUME,
            UnitOfVolume.CUBIC_FEET,
            "volume",
            [(t, ft3) for t, ft3, _ in gas],
        ),
        (
            "Consumers Energy Gas Cost",
            STAT_GAS_COST,
            "USD",
            None,
            [(t, cost) for t, _, cost in gas],
        ),
    ]

    added = False
    for name, statistic_id, unit, unit_class, rows in series:
        if not any(v is not None for _, v in rows):
            continue
        last_sum, last_dt = await _last_stat(hass, statistic_id)
        stats = _build_series(rows, last_sum, last_dt)
        if not stats:
            continue
        _LOGGER.info("Injecting %d new rows into %s", len(stats), statistic_id)
        async_add_external_statistics(
            hass, _metadata(name, statistic_id, unit, unit_class), stats
        )
        added = True

    if not added:
        _LOGGER.debug("No new statistics to inject")
        return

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


def _last_gas_bill(coordinator: ConsumersEnergyCoordinator) -> GasBill | None:
    return coordinator.gas_bills[-1] if coordinator.gas_bills else None


def _gas_bill_attrs(bill: GasBill | None) -> dict | None:
    if bill is None:
        return None
    return {
        "billing_start": bill.start.isoformat(),
        "billing_end": bill.end.isoformat(),
        "billed_volume": bill.raw_volume,
        "billed_unit": bill.raw_unit,
    }


class ConsumersEnergyGasLastBillUsageSensor(ConsumersEnergyBaseSensor):
    """Gas usage on the most recent bill, in cubic feet."""

    _attr_name = "Consumers Energy Gas Last Bill Usage"
    _attr_icon = "mdi:fire"
    _attr_device_class = SensorDeviceClass.GAS
    _attr_native_unit_of_measurement = UnitOfVolume.CUBIC_FEET

    @property
    def unique_id(self) -> str:
        return f"{self._entry.entry_id}_gas_last_bill_usage"

    @property
    def native_value(self) -> float | None:
        bill = _last_gas_bill(self.coordinator)
        return round(bill.volume_ft3, 2) if bill else None

    @property
    def extra_state_attributes(self) -> dict | None:
        return _gas_bill_attrs(_last_gas_bill(self.coordinator))


class ConsumersEnergyGasLastBillCostSensor(ConsumersEnergyBaseSensor):
    """Total cost of the most recent gas bill."""

    _attr_name = "Consumers Energy Gas Last Bill Cost"
    _attr_icon = "mdi:cash"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "USD"

    @property
    def unique_id(self) -> str:
        return f"{self._entry.entry_id}_gas_last_bill_cost"

    @property
    def native_value(self) -> float | None:
        bill = _last_gas_bill(self.coordinator)
        return bill.cost_usd if bill else None

    @property
    def extra_state_attributes(self) -> dict | None:
        return _gas_bill_attrs(_last_gas_bill(self.coordinator))
