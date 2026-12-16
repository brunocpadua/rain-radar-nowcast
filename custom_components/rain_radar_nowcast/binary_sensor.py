"""Binary sensors for Rain Radar Nowcast."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import RainRadarConfigEntry, RainRadarCoordinator
from .entity import RainRadarEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: RainRadarConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    c = entry.runtime_data
    async_add_entities([RainingNow(c), RainExpected(c)])


class RainingNow(RainRadarEntity, BinarySensorEntity):
    _attr_device_class = BinarySensorDeviceClass.MOISTURE

    def __init__(self, coordinator: RainRadarCoordinator) -> None:
        super().__init__(coordinator, "raining")

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.data["raining"])


class RainExpected(RainRadarEntity, BinarySensorEntity):
    """On when rain is expected within the alert window (or already falling)."""

    def __init__(self, coordinator: RainRadarCoordinator) -> None:
        super().__init__(coordinator, "rain_expected")

    @property
    def is_on(self) -> bool:
        m = self.coordinator.data["minutes_to_rain"]
        return m is not None and m <= self.coordinator.alert_minutes

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"window_minutes": self.coordinator.alert_minutes}
