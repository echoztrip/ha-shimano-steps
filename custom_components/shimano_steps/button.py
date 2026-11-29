"""Button to read battery diagnostics from the bike on demand."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .coordinator import ShimanoCoordinator

if TYPE_CHECKING:
    from . import ShimanoConfigEntry


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ShimanoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([ReadDiagnosticsButton(entry.runtime_data)])


class ReadDiagnosticsButton(ButtonEntity):
    """Read battery health and charge cycles while the bike is awake."""

    _attr_has_entity_name = True
    _attr_name = "Read battery diagnostics"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: ShimanoCoordinator) -> None:
        self._coordinator = coordinator
        self._attr_unique_id = f"{coordinator.address}_read_diagnostics"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, coordinator.address)})

    async def async_press(self) -> None:
        await self._coordinator.async_read_diagnostics(pair=True)
