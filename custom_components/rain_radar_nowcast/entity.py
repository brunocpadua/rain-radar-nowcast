"""Base entity for Rain Radar Nowcast."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import RainRadarCoordinator


class RainRadarEntity(CoordinatorEntity[RainRadarCoordinator]):
    """Common device info and naming."""

    _attr_has_entity_name = True
    _attr_attribution = "Weather data by RainViewer (rainviewer.com); map (c) OpenStreetMap contributors"

    def __init__(self, coordinator: RainRadarCoordinator, key: str) -> None:
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer="Rain Radar Nowcast",
            model="RainViewer radar extrapolation",
            entry_type=DeviceEntryType.SERVICE,
        )
