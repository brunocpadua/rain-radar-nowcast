"""Constants for Rain Radar Nowcast."""

from __future__ import annotations

import logging
from datetime import timedelta

DOMAIN = "rain_radar_nowcast"
LOGGER = logging.getLogger(__package__)

CONF_RADIUS = "radius_km"
CONF_THRESHOLD = "threshold_dbz"
CONF_HORIZON = "horizon_minutes"
CONF_ALERT = "alert_minutes"
CONF_BASEMAP = "basemap"
CONF_LANGUAGE = "image_language"

DEFAULT_NAME = "Rain radar"
DEFAULT_RADIUS = 150
DEFAULT_THRESHOLD = 20
DEFAULT_HORIZON = 120
DEFAULT_ALERT = 30
DEFAULT_BASEMAP = True
DEFAULT_LANGUAGE = "auto"
IMAGE_LANGUAGES = ("auto", "en", "pt")

UPDATE_INTERVAL = timedelta(minutes=5)
STALE_DATA_MAX = timedelta(minutes=45)
USER_AGENT = "rain-radar-nowcast/{version} (+https://github.com/brunocpadua/rain-radar-nowcast)"
