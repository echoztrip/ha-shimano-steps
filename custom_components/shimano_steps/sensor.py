"""Telemetry sensors that keep their last readings between syncs."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfEnergy,
    UnitOfLength,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util.dt import parse_datetime

from .const import CONF_BATTERY_CYCLES, CONF_BATTERY_HEALTH, DOMAIN
from .coordinator import ShimanoCoordinator, Telemetry
from .etube import BatteryDiagnostics, counter, dated_count, mode_shares
from .protocol import ASSIST_MODES

if TYPE_CHECKING:
    from . import ShimanoConfigEntry


@dataclass(frozen=True, kw_only=True)
class ShimanoDescription(SensorEntityDescription):
    """Description for a sensor sourced directly from a telemetry snapshot."""

    read: Callable[[Telemetry], int | float | str | datetime | None]


DESCRIPTIONS = (
    ShimanoDescription(
        key="battery", name="Battery",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        read=lambda sample: sample.battery,
    ),
    ShimanoDescription(
        key="battery_change", name="Battery change since previous sync",
        native_unit_of_measurement="pp",
        suggested_display_precision=0,
        read=lambda sample: sample.since_previous_sync_battery_pp,
    ),
    ShimanoDescription(
        key="odometer", name="Odometer",
        device_class=SensorDeviceClass.DISTANCE,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=3,
        read=lambda sample: sample.distance.odometer_m / 1000,
    ),
    ShimanoDescription(
        key="trip", name="Trip distance",
        device_class=SensorDeviceClass.DISTANCE,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=3,
        read=lambda sample: (
            None if sample.distance.trip_m is None else sample.distance.trip_m / 1000
        ),
    ),
    ShimanoDescription(
        key="range_eco", name="Eco range",
        device_class=SensorDeviceClass.DISTANCE,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        read=lambda sample: sample.distance.range_eco_km,
    ),
    ShimanoDescription(
        key="range_trail", name="Trail range",
        device_class=SensorDeviceClass.DISTANCE,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        read=lambda sample: sample.distance.range_trail_km,
    ),
    ShimanoDescription(
        key="range_boost", name="Boost range",
        device_class=SensorDeviceClass.DISTANCE,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        read=lambda sample: sample.distance.range_boost_km,
    ),
    ShimanoDescription(
        key="assist_mode", name="Assist mode",
        device_class=SensorDeviceClass.ENUM,
        options=list(ASSIST_MODES),
        read=lambda sample: sample.assist_mode,
    ),
    ShimanoDescription(
        key="last_sync", name="Last sync",
        device_class=SensorDeviceClass.TIMESTAMP,
        read=lambda sample: sample.synced_at,
    ),
    ShimanoDescription(
        key="sync_distance", name="Distance since previous sync",
        device_class=SensorDeviceClass.DISTANCE,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        suggested_display_precision=3,
        read=lambda sample: sample.since_previous_sync_km,
    ),
)


@dataclass(frozen=True, kw_only=True)
class ShimanoDiagnosticDescription(SensorEntityDescription):
    """Description for a battery value read through the E-TUBE service."""

    read: Callable[[BatteryDiagnostics], int | float | date | None]


def _scaled(value: int | None, factor: float) -> float | None:
    return None if value is None else round(value * factor, 1)


def _share(selector: int, index: int) -> Callable[[BatteryDiagnostics], float | None]:
    def read(diagnostics: BatteryDiagnostics) -> float | None:
        shares = mode_shares(diagnostics.usage.get(selector))
        return None if shares is None else shares[index]

    return read


# Names ending in "(?)" are inferred from one capture and kept so their history
# can confirm or correct them. The order of the three assist modes in each
# share record is a guess; it may be Boost, Trail, Eco instead.
_SHARES = tuple(
    ShimanoDiagnosticDescription(
        key=f"{prefix}_share_{measure.lower()}_{index + 1}",
        name=f"{label} mode share {measure}: {mode} (?)",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=enabled,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        read=_share(selector, index),
    )
    for prefix, label, enabled, selectors in (
        ("lifetime", "Lifetime", True, (0x44, 0x45)),
        ("trip", "Trip", False, (0x40, 0x41)),
    )
    for measure, selector in zip(("A", "B"), selectors)
    for index, mode in enumerate(("Eco", "Trail", "Boost"))
)

USAGE = (
    ShimanoDiagnosticDescription(
        key="lifetime_ride_time", name="Lifetime ride time (?)",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        suggested_unit_of_measurement=UnitOfTime.HOURS,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=1,
        read=lambda d: counter(d.usage.get(0x3F), 4),
    ),
    ShimanoDiagnosticDescription(
        key="trip_ride_time", name="Trip ride time (?)",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.TOTAL_INCREASING,
        read=lambda d: counter(d.usage.get(0x0A), 4),
    ),
    ShimanoDiagnosticDescription(
        key="lifetime_energy", name="Lifetime assist energy (?)",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        suggested_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        read=lambda d: _scaled(counter(d.usage.get(0x46), 3), 0.1),
    ),
    ShimanoDiagnosticDescription(
        key="trip_energy", name="Trip assist energy (?)",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=1,
        read=lambda d: _scaled(counter(d.usage.get(0x42), 3), 0.1),
    ),
    ShimanoDiagnosticDescription(
        key="lifetime_rides", name="Lifetime rides (?)",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement="rides",
        state_class=SensorStateClass.TOTAL_INCREASING,
        read=lambda d: dated_count(d.usage.get(0x47))[1],
    ),
    ShimanoDiagnosticDescription(
        key="usage_since", name="Usage counted since (?)",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.DATE,
        read=lambda d: dated_count(d.usage.get(0x47))[0],
    ),
    ShimanoDiagnosticDescription(
        key="trip_started", name="Trip started (?)",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.DATE,
        read=lambda d: dated_count(d.usage.get(0x43))[0],
    ),
    *_SHARES,
)


DIAGNOSTICS = (
    ShimanoDiagnosticDescription(
        key=CONF_BATTERY_HEALTH, name="Battery health",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        read=lambda diagnostics: diagnostics.health_percent,
    ),
    ShimanoDiagnosticDescription(
        key=CONF_BATTERY_CYCLES, name="Battery charge cycles",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement="cycles",
        state_class=SensorStateClass.TOTAL_INCREASING,
        read=lambda diagnostics: diagnostics.charge_cycles,
    ),
)


def _device_info(address: str) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, address)}, manufacturer="Shimano", name="Shimano STEPS",
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ShimanoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        [ShimanoSensor(coordinator, description) for description in DESCRIPTIONS]
        + [
            ShimanoDiagnostic(coordinator, description, entry.options.get(description.key))
            for description in DIAGNOSTICS
        ]
        + [ShimanoDiagnostic(coordinator, description, None) for description in USAGE]
        + [UsageCountersRaw(coordinator)]
    )


class ShimanoSensor(RestoreSensor):
    """Store the last measured value when the bike is powered off."""

    _attr_has_entity_name = True

    def __init__(
        self, coordinator: ShimanoCoordinator, description: ShimanoDescription
    ) -> None:
        self._coordinator = coordinator
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.address}_{description.key}"
        self._attr_device_info = _device_info(coordinator.address)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (saved := await self.async_get_last_sensor_data()) is not None:
            value = saved.native_value
            if self.device_class == SensorDeviceClass.TIMESTAMP and isinstance(value, str):
                value = parse_datetime(value)
            self._attr_native_value = value
        self.async_on_remove(
            async_dispatcher_connect(self.hass, self._coordinator.signal, self._async_update)
        )
        self._async_update()

    @callback
    def _async_update(self) -> None:
        if (latest := self._coordinator.latest) is not None:
            self._attr_native_value = self.entity_description.read(latest)
            self.async_write_ha_state()


class ShimanoDiagnostic(RestoreSensor):
    """Battery value read from the bike, kept between the daily reads."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: ShimanoCoordinator,
        description: ShimanoDiagnosticDescription,
        manual_value: int | None,
    ) -> None:
        self._coordinator = coordinator
        self.entity_description = description
        self._attr_device_info = _device_info(coordinator.address)
        self._attr_unique_id = f"{coordinator.address}_{description.key}"
        self._manual_value = manual_value
        self._source: str | None = None
        self._last_read: str | None = None
        self._session_ended: bool | None = None

    @property
    def extra_state_attributes(self) -> dict[str, str | bool | None]:
        return {
            "source": self._source,
            "last_read": self._last_read,
            # False: the bike may stay on until its battery is removed.
            "service_session_ended": self._session_ended,
        }

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        saved = await self.async_get_last_sensor_data()
        state = await self.async_get_last_state()
        if saved is not None and saved.native_value is not None and state is not None:
            self._attr_native_value = saved.native_value
            self._source = state.attributes.get("source")
            self._last_read = state.attributes.get("last_read")
            self._session_ended = state.attributes.get("service_session_ended")
        elif self._manual_value is not None:
            # Until the first read, keep the value entered in earlier versions.
            self._attr_native_value = self._manual_value
            self._source = "manual"
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self._coordinator.diagnostics_signal, self._async_update
            )
        )
        self._async_update()

    @callback
    def _async_update(self) -> None:
        diagnostics = self._coordinator.diagnostics
        read_at = self._coordinator.diagnostics_at
        if diagnostics is None or read_at is None:
            return
        if (value := self.entity_description.read(diagnostics)) is None:
            return
        self._attr_native_value = value
        self._source = "bike"
        self._last_read = read_at.isoformat()
        self._session_ended = diagnostics.session_ended
        self.async_write_ha_state()


class UsageCountersRaw(RestoreSensor):
    """Raw bytes of every usage counter, recorded to decode them over time."""

    _attr_has_entity_name = True
    _attr_name = "Usage counters (raw)"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_native_unit_of_measurement = "counters"

    def __init__(self, coordinator: ShimanoCoordinator) -> None:
        self._coordinator = coordinator
        self._attr_device_info = _device_info(coordinator.address)
        self._attr_unique_id = f"{coordinator.address}_usage_raw"
        self._attr_extra_state_attributes: dict[str, str] = {}

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (state := await self.async_get_last_state()) is not None:
            self._attr_extra_state_attributes = dict(state.attributes)
            for key in ("unit_of_measurement", "friendly_name"):
                self._attr_extra_state_attributes.pop(key, None)
            if (saved := await self.async_get_last_sensor_data()) is not None:
                self._attr_native_value = saved.native_value
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self._coordinator.diagnostics_signal, self._async_update
            )
        )
        self._async_update()

    @callback
    def _async_update(self) -> None:
        diagnostics = self._coordinator.diagnostics
        read_at = self._coordinator.diagnostics_at
        if diagnostics is None or read_at is None or not diagnostics.usage:
            return
        self._attr_native_value = len(diagnostics.usage)
        self._attr_extra_state_attributes = {
            f"counter_{selector:02x}": raw.hex(" ")
            for selector, raw in sorted(diagnostics.usage.items())
        } | {"last_read": read_at.isoformat()}
        self.async_write_ha_state()
