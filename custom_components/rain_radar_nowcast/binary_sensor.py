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
RAINING_ETA_MAX = 30


async def async_setup_entry(
    hass: HomeAssistant, entry: RainRadarConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    c = entry.runtime_data
    async_add_entities([RainingNow(c), RainExpected(c), RainApproaching(c), StrongRainApproaching(c)])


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


class RainApproaching(RainRadarEntity, BinarySensorEntity):
    """On when rain is closing in from some direction while it is still dry here.

    Followed per direction, so it also works when the motion estimate has no
    confidence. Its timing is rough: show where the rain is, not when it arrives.
    """

    def __init__(self, coordinator: RainRadarCoordinator) -> None:
        super().__init__(coordinator, "rain_approaching")

    @property
    def _a(self) -> dict[str, Any]:
        if self.coordinator.data["raining"]:
            return {}
        a = self.coordinator.data.get("rain_approach") or {}
        return a if a.get("approaching") else {}

    @property
    def is_on(self) -> bool:
        return bool(self._a)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        a = self._a
        return {
            "distance_km": a.get("distance_km"),
            "direction": compass(a.get("bearing")),
            "bearing": a.get("bearing"),
            "rough_eta_minutes": a.get("eta_min"),
            "trend": a.get("trend"),
        }


class StrongRainApproaching(RainRadarEntity, BinarySensorEntity):
    """On when strong rain is close and closing in, even if its motion is unclear."""

    _attr_device_class = BinarySensorDeviceClass.SAFETY

    def __init__(self, coordinator: RainRadarCoordinator) -> None:
        super().__init__(coordinator, "strong_rain_approaching")
        self._held: tuple[Any, dict[str, Any]] | None = None

    def _fresh(self) -> dict[str, Any]:
        """Current approach result, with the stricter rule while it is already raining."""
        a = self.coordinator.data.get("approach") or {}
        if not a.get("approaching"):
            return {}
        if self.coordinator.data["raining"]:
            # cells all around during a storm: only warn when one is clearly coming soon
            eta = a.get("eta_min")
            if not (a.get("clear") and eta is not None and eta <= RAINING_ETA_MAX):
                return {}
        return a

    @property
    def _a(self) -> dict[str, Any]:
        a = self._fresh()
        if a:
            return a
        if self._held:
            # held between frames: no arrival time or countdown, which would go stale
            return {k: v for k, v in self._held[1].items() if k not in ("eta_min", "arrival")}
        return {}

    @property
    def is_on(self) -> bool:
        dbz_now = self.coordinator.data.get("dbz_now")
        if dbz_now is not None and dbz_now >= STRONG_DBZ:
            self._held = None
            return False
        now = dt_util.utcnow()
        a = self._fresh()
        if a:
            self._held = (now, dict(a))
            return True
        if self._held:
            arrival = self._held[1].get("arrival")
            expired = (now - self._held[0]).total_seconds() >= HOLD_S
            if expired or (arrival is not None and now >= arrival):
                self._held = None  # predicted time passed without the strong rain: drop it
        return self._held is not None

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
