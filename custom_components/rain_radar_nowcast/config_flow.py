"""Config and options flow for Rain Radar Nowcast."""

from __future__ import annotations

from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_LATITUDE, CONF_LOCATION, CONF_LONGITUDE, CONF_NAME
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    LocationSelector,
    LocationSelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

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
    DEFAULT_NAME,
    DEFAULT_RADIUS,
    DEFAULT_THRESHOLD,
    DOMAIN,
    IMAGE_LANGUAGES,
)
from .radar import INDEX_URL

OPTION_KEYS = (CONF_RADIUS, CONF_THRESHOLD, CONF_HORIZON, CONF_ALERT, CONF_BASEMAP, CONF_LANGUAGE)
INT_KEYS = (CONF_RADIUS, CONF_THRESHOLD, CONF_HORIZON, CONF_ALERT)


def _number(lo: int, hi: int, step: int, unit: str) -> NumberSelector:
    return NumberSelector(
        NumberSelectorConfig(min=lo, max=hi, step=step, mode=NumberSelectorMode.SLIDER, unit_of_measurement=unit)
    )


def _options_schema(values: dict[str, Any]) -> dict[Any, Any]:
    """Fields shared by setup and the options dialog."""
    return {
        vol.Required(CONF_RADIUS, default=values.get(CONF_RADIUS, DEFAULT_RADIUS)): _number(50, 300, 10, "km"),
        vol.Required(CONF_THRESHOLD, default=values.get(CONF_THRESHOLD, DEFAULT_THRESHOLD)): _number(10, 40, 1, "dBZ"),
        vol.Required(CONF_HORIZON, default=values.get(CONF_HORIZON, DEFAULT_HORIZON)): _number(30, 180, 10, "min"),
        vol.Required(CONF_ALERT, default=values.get(CONF_ALERT, DEFAULT_ALERT)): _number(5, 120, 5, "min"),
        vol.Required(CONF_BASEMAP, default=values.get(CONF_BASEMAP, DEFAULT_BASEMAP)): BooleanSelector(),
        vol.Required(CONF_LANGUAGE, default=values.get(CONF_LANGUAGE, DEFAULT_LANGUAGE)): SelectSelector(
            SelectSelectorConfig(
                options=list(IMAGE_LANGUAGES),
                mode=SelectSelectorMode.DROPDOWN,
                translation_key=CONF_LANGUAGE,
            )
        ),
    }


def _clean_options(user_input: dict[str, Any]) -> dict[str, Any]:
    out = {k: user_input[k] for k in OPTION_KEYS if k in user_input}
    for key in INT_KEYS:
        if key in out:
            out[key] = int(out[key])
    return out


async def _can_connect(flow) -> bool:
    try:
        async with async_get_clientsession(flow.hass).get(
            INDEX_URL, timeout=aiohttp.ClientTimeout(total=15)
        ) as resp:
            return resp.status == 200
    except (aiohttp.ClientError, TimeoutError):
        return False


class RainRadarConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle setup."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            loc = user_input[CONF_LOCATION]
            lat, lon = float(loc[CONF_LATITUDE]), float(loc[CONF_LONGITUDE])
            await self.async_set_unique_id(f"{lat:.3f}_{lon:.3f}")
            self._abort_if_unique_id_configured()
            if await _can_connect(self):
                return self.async_create_entry(
                    title=user_input[CONF_NAME],
                    data={CONF_NAME: user_input[CONF_NAME], CONF_LATITUDE: lat, CONF_LONGITUDE: lon},
                    options=_clean_options(user_input),
                )
            errors["base"] = "cannot_connect"

        values = user_input or {}
        default_loc = values.get(
            CONF_LOCATION,
            {CONF_LATITUDE: self.hass.config.latitude, CONF_LONGITUDE: self.hass.config.longitude},
        )
        schema = {
            vol.Required(CONF_NAME, default=values.get(CONF_NAME, DEFAULT_NAME)): str,
            vol.Required(CONF_LOCATION, default=default_loc): LocationSelector(LocationSelectorConfig(radius=False)),
            **_options_schema(values),
        }
        return self.async_show_form(step_id="user", data_schema=vol.Schema(schema), errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return RainRadarOptionsFlow()


class RainRadarOptionsFlow(OptionsFlow):
    """Change radius, threshold and alert settings after setup."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=_clean_options(user_input))
        values = {**self.config_entry.data, **self.config_entry.options}
        return self.async_show_form(step_id="init", data_schema=vol.Schema(_options_schema(values)))
