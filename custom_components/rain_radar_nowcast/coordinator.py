"""Data update coordinator for Rain Radar Nowcast."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_LATITUDE, CONF_LONGITUDE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ALERT,
    CONF_BASEMAP,
    CONF_HORIZON,
    CONF_LANGUAGE,
    CONF_RADIUS,
    CONF_THRESHOLD,
    DEFAULT_ALERT,
    DEFAULT_BASEMAP,
    DEFAULT_HORIZON,
    DEFAULT_LANGUAGE,
    DEFAULT_RADIUS,
    DEFAULT_THRESHOLD,
    DOMAIN,
    LOGGER,
    STALE_DATA_MAX,
    UPDATE_INTERVAL,
    USER_AGENT,
)
from .flow import flow_nowcast
from .radar import Fetcher, Grid, RadarError, analyse, render

type RainRadarConfigEntry = ConfigEntry[RainRadarCoordinator]


def entry_option(entry: ConfigEntry, key: str, default: Any) -> Any:
    """Read a setting from options, falling back to data, then default."""
    return entry.options.get(key, entry.data.get(key, default))


class RainRadarCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Downloads radar frames, extrapolates them and renders the images."""

    config_entry: RainRadarConfigEntry

    def __init__(self, hass: HomeAssistant, entry: RainRadarConfigEntry) -> None:
        """Initialize."""
        super().__init__(
            hass, LOGGER, config_entry=entry, name=DOMAIN, update_interval=UPDATE_INTERVAL
        )
        self.grid = Grid.build(
            float(entry.data[CONF_LATITUDE]),
            float(entry.data[CONF_LONGITUDE]),
            float(entry_option(entry, CONF_RADIUS, DEFAULT_RADIUS)),
        )
        self.threshold = float(entry_option(entry, CONF_THRESHOLD, DEFAULT_THRESHOLD))
        self.horizon = int(entry_option(entry, CONF_HORIZON, DEFAULT_HORIZON))
        self.alert_minutes = int(entry_option(entry, CONF_ALERT, DEFAULT_ALERT))
        self.use_basemap = bool(entry_option(entry, CONF_BASEMAP, DEFAULT_BASEMAP))
        lang = entry_option(entry, CONF_LANGUAGE, DEFAULT_LANGUAGE)
        self.image_language = hass.config.language if lang in (None, "", "auto") else lang
        self._fetcher: Fetcher | None = None
        self.image_png: bytes | None = None
        self.image_gif: bytes | None = None

    async def _async_setup(self) -> None:
        integration = await async_get_integration(self.hass, DOMAIN)
        self._fetcher = Fetcher(
            async_get_clientsession(self.hass),
            USER_AGENT.format(version=integration.version or "dev"),
        )

    async def _async_update_data(self) -> dict[str, Any]:
        assert self._fetcher is not None
        loop = self.hass.loop
        try:
            frames = await self._fetcher.async_frames(self.grid, loop)
        except RadarError as err:
            if self.data and dt_util.utcnow() - self.data["radar_time"] < STALE_DATA_MAX:
                LOGGER.warning("Radar update failed (%s); keeping the previous data", err)
                return self.data
            raise UpdateFailed(str(err)) from err

        now = dt_util.utcnow()
        result = await self.hass.async_add_executor_job(
            lambda: analyse(
                frames, self.grid, now=now, threshold=self.threshold, horizon_min=self.horizon
            )
        )
        try:  # experimental model, shadow only: never let it break the main sensors
            result["flow"] = await self.hass.async_add_executor_job(lambda: flow_nowcast(frames, self.grid, now))
        except Exception:  # noqa: BLE001
            LOGGER.exception("Experimental flow nowcast failed")
            result["flow"] = None
        basemap = await self._fetcher.async_basemap(self.grid, loop) if self.use_basemap else None
        tz = dt_util.get_default_time_zone()
        try:
            self.image_png = await self.hass.async_add_executor_job(
                lambda: render(frames, self.grid, result, basemap, tz, animated=False, language=self.image_language)
            )
            self.image_gif = await self.hass.async_add_executor_job(
                lambda: render(frames, self.grid, result, basemap, tz, animated=True, language=self.image_language)
            )
        except Exception:  # noqa: BLE001 - images are optional, sensors must still update
            LOGGER.exception("Could not render the radar image")
        return result
