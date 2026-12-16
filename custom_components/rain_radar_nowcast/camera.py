"""Radar image cameras for Rain Radar Nowcast."""

from __future__ import annotations

from homeassistant.components.camera import Camera
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import RainRadarConfigEntry, RainRadarCoordinator
from .entity import RainRadarEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: RainRadarConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    c = entry.runtime_data
    async_add_entities([RadarImage(c, animated=False), RadarImage(c, animated=True)])


class RadarImage(RainRadarEntity, Camera):
    """Latest radar frame (PNG) or the last two hours plus nowcast (GIF)."""

    def __init__(self, coordinator: RainRadarCoordinator, *, animated: bool) -> None:
        RainRadarEntity.__init__(self, coordinator, "radar_loop" if animated else "radar_image")
        Camera.__init__(self)
        self._animated = animated
        self.content_type = "image/gif" if animated else "image/png"

    @callback
    def _handle_coordinator_update(self) -> None:
        self.async_update_token()
        super()._handle_coordinator_update()

    async def async_camera_image(self, width: int | None = None, height: int | None = None) -> bytes | None:
        return self.coordinator.image_gif if self._animated else self.coordinator.image_png
