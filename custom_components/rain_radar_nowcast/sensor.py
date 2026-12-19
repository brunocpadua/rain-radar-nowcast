"""Sensors for Rain Radar Nowcast."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import DEGREE, EntityCategory, UnitOfLength, UnitOfSpeed, UnitOfTime, UnitOfVolumetricFlux
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .coordinator import RainRadarConfigEntry, RainRadarCoordinator
from .entity import RainRadarEntity
from .radar import COMPASS, compass


@dataclass(frozen=True, kw_only=True)
class RadarSensorDescription(SensorEntityDescription):
    value: Callable[[dict[str, Any]], Any]
    attrs: Callable[[dict[str, Any]], dict[str, Any]] | None = None


def _at(minutes: int | None) -> Any:
    """Clock time ``minutes`` from now, rounded to the minute."""
    if minutes is None:
        return None
    return (dt_util.utcnow() + timedelta(minutes=minutes)).replace(second=0, microsecond=0)


def _forecast_attrs(d: dict[str, Any]) -> dict[str, Any]:
    return {
        "forecast": [{k: f[k] for k in ("datetime", "minutes", "intensity")} for f in d["forecast"]],
        "radar_time": d["radar_time"].isoformat(),
        "confidence": d["confidence"],
        # rain on the way but too far (or too slow and light) for a reliable time
        "possible_rain_later": d.get("possible_rain_later", False),
        "slow_light_ignored": d.get("slow_light_ignored", False),
    }


SENSORS: tuple[RadarSensorDescription, ...] = (
    RadarSensorDescription(
        key="minutes_to_rain",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        value=lambda d: d["minutes_to_rain"],
        attrs=_forecast_attrs,
    ),
    RadarSensorDescription(
        key="rain_start",
        device_class=SensorDeviceClass.TIMESTAMP,
        value=lambda d: None if d["raining"] else _at(d["minutes_to_rain"]),
    ),
    RadarSensorDescription(
        key="minutes_to_stop",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        value=lambda d: d["minutes_to_stop"] if d["raining"] else None,
        attrs=lambda d: {"trend_dbz_per_10min": d["trend_dbz_10min"]},
    ),
    RadarSensorDescription(
        key="rain_end",
        device_class=SensorDeviceClass.TIMESTAMP,
        value=lambda d: _at(d["minutes_to_stop"]) if d["raining"] else None,
    ),
    RadarSensorDescription(
        key="intensity_now",
        device_class=SensorDeviceClass.PRECIPITATION_INTENSITY,
        native_unit_of_measurement=UnitOfVolumetricFlux.MILLIMETERS_PER_HOUR,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value=lambda d: d["intensity_now"],
    ),
    RadarSensorDescription(
        key="arrival_intensity",
        device_class=SensorDeviceClass.PRECIPITATION_INTENSITY,
        native_unit_of_measurement=UnitOfVolumetricFlux.MILLIMETERS_PER_HOUR,
        suggested_display_precision=1,
        value=lambda d: d["arrival_intensity"],
    ),
    RadarSensorDescription(
        key="max_intensity",
        device_class=SensorDeviceClass.PRECIPITATION_INTENSITY,
        native_unit_of_measurement=UnitOfVolumetricFlux.MILLIMETERS_PER_HOUR,
        suggested_display_precision=1,
        value=lambda d: d["max_intensity"],
    ),
    RadarSensorDescription(
        key="nearest_rain_distance",
        device_class=SensorDeviceClass.DISTANCE,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value=lambda d: d["nearest_km"],
        attrs=lambda d: {"bearing": d["nearest_bearing"]},
    ),
    RadarSensorDescription(
        key="nearest_rain_direction",
        device_class=SensorDeviceClass.ENUM,
        options=list(COMPASS),
        value=lambda d: compass(d["nearest_bearing"]),
        attrs=lambda d: {"bearing": d["nearest_bearing"]},
    ),
    RadarSensorDescription(
        key="arrival_direction",
        device_class=SensorDeviceClass.ENUM,
        options=list(COMPASS),
        value=lambda d: compass(d["arrival_from"]),
        attrs=lambda d: {"bearing": d["arrival_from"]},
    ),
    RadarSensorDescription(
        key="rain_trend",
        device_class=SensorDeviceClass.ENUM,
        options=["growing", "steady", "decaying"],
        value=lambda d: d["cell_trend"],
        attrs=lambda d: {
            "area_change_pct_per_10min": (d["cell"] or {}).get("area_pct_10min"),
            "reflectivity_change_dbz_per_10min": (d["cell"] or {}).get("dbz_10min"),
            "minutes_until_it_fades": (d["cell"] or {}).get("lifetime_min"),
            "wet_area_km2": (d["cell"] or {}).get("area_km2"),
            "fades_before_arrival": d["dissipates_before_arrival"],
        },
    ),
    RadarSensorDescription(
        key="rain_coverage",
        native_unit_of_measurement="%",
        state_class=SensorStateClass.MEASUREMENT,
        value=lambda d: d["coverage_25km"],
    ),
    RadarSensorDescription(
        key="storm_speed",
        device_class=SensorDeviceClass.SPEED,
        native_unit_of_measurement=UnitOfSpeed.KILOMETERS_PER_HOUR,
        suggested_display_precision=0,
        value=lambda d: d["speed_kmh"],
    ),
    RadarSensorDescription(
        key="storm_heading",
        device_class=SensorDeviceClass.ENUM,
        options=list(COMPASS),
        value=lambda d: compass(d["heading"]),
        attrs=lambda d: {"bearing": d["heading"]},
    ),
    RadarSensorDescription(
        key="minutes_to_rain_experimental",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda d: (d.get("flow") or {}).get("minutes_to_rain"),
        attrs=lambda d: {k: (d.get("flow") or {}).get(k) for k in ("ok", "frame_time")},
    ),
    RadarSensorDescription(
        key="minutes_to_strong_rain_experimental",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda d: (d.get("flow") or {}).get("minutes_to_strong"),
        attrs=lambda d: {"source_dbz": (d.get("flow") or {}).get("strong_dbz")},
    ),
    RadarSensorDescription(
        key="radar_time",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda d: d["radar_time"],
        attrs=lambda d: {"frames": d["frames"], "age_minutes": d["radar_age_min"]},
    ),
    RadarSensorDescription(
        key="motion_confidence",
        native_unit_of_measurement="%",
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda d: round(d["confidence"] * 100),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: RainRadarConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(RadarSensor(coordinator, d) for d in SENSORS)


class RadarSensor(RainRadarEntity, SensorEntity):
    entity_description: RadarSensorDescription

    def __init__(self, coordinator: RainRadarCoordinator, description: RadarSensorDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        return self.entity_description.value(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.attrs is None:
            return None
        return self.entity_description.attrs(self.coordinator.data)
