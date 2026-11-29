"""Keep ride distances after Recorder purges detailed sensor history."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, NotRequired, TypedDict

from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .protocol import distance_since_sync

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .coordinator import Telemetry


class Ride(TypedDict):
    """A positive odometer change between two Bluetooth syncs."""

    synced_at: str
    distance_km: float
    odometer_km: float
    battery_percent: int
    battery_change_pp: NotRequired[int]


# Baselines saved before 0.4.1 may hold the trip counter instead of the
# lifetime odometer. They are discarded once; ride records are kept.
_BASELINE_FORMAT = 2


class RideLogData(TypedDict):
    """Persisted odometer baseline and ride records."""

    previous_m: int | None
    baseline_format: NotRequired[int]
    previous_battery_percent: NotRequired[int]
    rides: list[Ride]


@dataclass(frozen=True, slots=True)
class SyncChanges:
    """Travel and net charge change since the previous saved sync."""

    distance_km: float | None
    battery_pp: int | None


class RideLog:
    """Maintain a separate ride log for each configured bike."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store = Store[RideLogData](
            hass, 1, f"{DOMAIN}.rides.{entry_id}", private=True, atomic_writes=True
        )
        self._data: RideLogData = {
            "previous_m": None, "baseline_format": _BASELINE_FORMAT, "rides": [],
        }

    async def async_load(self) -> None:
        """Restore the ride records and baseline."""
        if (saved := await self._store.async_load()) is not None:
            if saved.get("baseline_format") != _BASELINE_FORMAT:
                saved = {**saved, "previous_m": None, "baseline_format": _BASELINE_FORMAT}
            self._data = saved

    async def async_record(self, sample: Telemetry) -> SyncChanges:
        """Record a positive distance and advance both baselines."""
        current_m = sample.distance.odometer_m
        previous_m = self._data["previous_m"]
        previous_battery = self._data.get("previous_battery_percent")
        distance_km = distance_since_sync(previous_m, current_m)
        change_pp = (
            sample.battery - previous_battery if previous_battery is not None else None
        )
        changes = SyncChanges(distance_km, change_pp)
        if current_m == previous_m and sample.battery == previous_battery:
            return changes
        rides = self._data["rides"]
        if distance_km is not None and distance_km > 0:
            ride: Ride = {
                "synced_at": sample.synced_at.isoformat(),
                "distance_km": distance_km,
                "odometer_km": current_m / 1000,
                "battery_percent": sample.battery,
            }
            if change_pp is not None:
                ride["battery_change_pp"] = change_pp
            rides = [*rides, ride]
        data: RideLogData = {
            "previous_m": current_m,
            "baseline_format": _BASELINE_FORMAT,
            "previous_battery_percent": sample.battery,
            "rides": rides,
        }
        await self._store.async_save(data)
        self._data = data
        return changes

    def records(self) -> list[Ride]:
        """Return rides in sync order."""
        return [ride.copy() for ride in self._data["rides"]]
