"""Binary sensors for Rain Radar Nowcast."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import RainRadarConfigEntry, RainRadarCoordinator
from .entity import RainRadarEntity
from .radar import STRONG_DBZ, compass

HOLD_S = 20 * 60


async def async_setup_entry(
    hass: HomeAssistant, entry: RainRadarConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    c = entry.runtime_data
    async_add_entities([RainingNow(c), RainExpected(c), StrongRainApproaching(c)])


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


class StrongRainApproaching(RainRadarEntity, BinarySensorEntity):
    """On when strong rain is close and closing in, even if its motion is unclear."""

    _attr_device_class = BinarySensorDeviceClass.SAFETY

    def __init__(self, coordinator: RainRadarCoordinator) -> None:
        super().__init__(coordinator, "strong_rain_approaching")
        self._held: tuple[Any, dict[str, Any]] | None = None

    @property
    def _a(self) -> dict[str, Any]:
        a = self.coordinator.data.get("approach") or {}
        if not a.get("approaching") and self._held:
            return self._held[1]
        return a

    @property
    def is_on(self) -> bool:
        # Also while it is already raining lightly: the strong part has not arrived yet.
        dbz_now = self.coordinator.data.get("dbz_now")
        strong_here = dbz_now is not None and dbz_now >= STRONG_DBZ
        if strong_here:
            self._held = None
            return False
        now = dt_util.utcnow()
        if self._a.get("approaching"):
            self._held = (now, dict(self._a))
            return True
        # hold for 20 min so the alert does not flicker between radar frames
        if self._held and now and (now - self._held[0]).total_seconds() < HOLD_S:
            return True
        self._held = None
        return False

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        a = self._a
        return {
            "distance_km": a.get("distance_km"),
            "direction": compass(a.get("bearing")),
            "bearing": a.get("bearing"),
            "strong_area_km2": a.get("area_km2"),
            "eta_minutes": a.get("eta_min"),
            "arrival_time": a["arrival"].isoformat() if a.get("arrival") else None,
            "intensity_mm_h": a.get("intensity_mm_h"),
            "trend": a.get("trend"),
        }
