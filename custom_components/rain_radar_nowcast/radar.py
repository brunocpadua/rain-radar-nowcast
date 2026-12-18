"""Radar download, decoding, motion estimation and extrapolation.

Everything except the two ``async_fetch_*`` helpers is plain numpy/Pillow code with
no Home Assistant dependency, so it can be unit-tested and run in an executor.
"""

from __future__ import annotations

import asyncio
import io
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import aiohttp
import numpy as np
from pathlib import Path
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont

from .palette import UNIVERSAL_BLUE

INDEX_URL = "https://api.rainviewer.com/public/weather-maps.json"
OSM_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
ZOOM = 7  # highest zoom level served by the free RainViewer API
TILE = 256
EARTH_KM = 40075.016686
NO_ECHO = -32.0
MAX_SPEED_KMH = 150.0
# Below this motion confidence the vector is not trusted: rain is assumed to stay put.
MIN_CONFIDENCE = 0.3
SLOW_KMH = 15.0  # "rain in X min" is not given for rain slower than this ...
LIGHT_MMH = 2.0  # ... that is also lighter than this on arrival
MAX_TIMED_MIN = 60  # farther out than this only "possible rain later", without a time

# Colour lookup: packed RGBA uint32 -> dBZ
_KEYS = np.array([int(k, 16) for k in UNIVERSAL_BLUE], dtype=np.uint32)
_VALS = np.array(list(UNIVERSAL_BLUE.values()), dtype=np.float32)
_ORDER = np.argsort(_KEYS)
_KEYS, _VALS = _KEYS[_ORDER], _VALS[_ORDER]

COMPASS = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")

# Text drawn on the radar images. Add a language by adding a dict here; the key is the
# first part of Home Assistant's language code ("pt" for "pt-BR").
LABELS: dict[str, dict[str, str]] = {
    "en": {
        "raining_stops": "raining, stops in ~{m} min",
        "raining": "raining now",
        "rain_in": "rain in ~{m} min",
        "no_rain": "no rain expected",
        "radar": "radar",
        "forecast": "forecast",
    },
    "pt": {
        "raining_stops": "chovendo, para em ~{m} min",
        "raining": "chovendo agora",
        "rain_in": "chuva em ~{m} min",
        "no_rain": "sem chuva prevista",
        "radar": "radar",
        "forecast": "previsão",
    },
}


def labels(language: str | None) -> dict[str, str]:
    """Labels for a Home Assistant language code, falling back to English."""
    code = (language or "en").replace("_", "-").split("-")[0].lower()
    return LABELS.get(code, LABELS["en"])


class RadarError(Exception):
    """Raised when radar data cannot be fetched."""


# --------------------------------------------------------------------------- geometry
@dataclass(frozen=True)
class Grid:
    """Square pixel window (Web Mercator, zoom ZOOM) centred on the location."""

    lat: float
    lon: float
    radius_km: float
    x0: int  # global pixel of the window's left edge
    y0: int  # global pixel of the window's top edge
    size: int
    hx: float  # location inside the window (pixels)
    hy: float
    km_per_px: float

    @classmethod
    def build(cls, lat: float, lon: float, radius_km: float) -> Grid:
        n = 2**ZOOM * TILE
        gx = (lon + 180.0) / 360.0 * n
        gy = (1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n
        km_per_px = EARTH_KM * math.cos(math.radians(lat)) / n
        r = int(math.ceil(radius_km / km_per_px))
        x0, y0 = int(gx) - r, int(gy) - r
        return cls(lat, lon, radius_km, x0, y0, 2 * r + 1, gx - x0, gy - y0, km_per_px)

    def tiles(self) -> list[tuple[int, int]]:
        """Tiles (x, y) covering the window."""
        n = 2**ZOOM
        t0x, t0y = self.x0 // TILE, self.y0 // TILE
        t1x, t1y = (self.x0 + self.size) // TILE, (self.y0 + self.size) // TILE
        return [
            (tx % n, ty)
            for tx in range(t0x, t1x + 1)
            for ty in range(max(t0y, 0), min(t1y, n - 1) + 1)
        ]

    def tile_offset(self, tx: int, ty: int) -> tuple[int, int]:
        """Where a tile's top-left corner falls inside the window."""
        n = 2**ZOOM
        ox = tx * TILE - self.x0
        # handle the antimeridian wrap
        if ox < -TILE * (n // 2):
            ox += n * TILE
        elif ox > TILE * (n // 2):
            ox -= n * TILE
        return ox, ty * TILE - self.y0


def mosaic(grid: Grid, tiles: dict[tuple[int, int], bytes | None]) -> Image.Image:
    """Assemble tile PNGs into one RGBA image of the window."""
    img = Image.new("RGBA", (grid.size, grid.size), (0, 0, 0, 0))
    for (tx, ty), data in tiles.items():
        if not data:
            continue
        try:
            tile = Image.open(io.BytesIO(data)).convert("RGBA")
        except OSError:
            continue
        img.paste(tile, grid.tile_offset(tx, ty))
    return img


def to_dbz(img: Image.Image) -> np.ndarray:
    """Turn a Universal Blue RGBA image into a reflectivity (dBZ) array."""
    a = np.asarray(img, dtype=np.uint8)
    packed = (
        (a[..., 0].astype(np.uint32) << 24)
        | (a[..., 1].astype(np.uint32) << 16)
        | (a[..., 2].astype(np.uint32) << 8)
        | a[..., 3].astype(np.uint32)
    )
    idx = np.clip(np.searchsorted(_KEYS, packed), 0, len(_KEYS) - 1)
    out = np.where(_KEYS[idx] == packed, _VALS[idx], NO_ECHO).astype(np.float32)
    return out


def dbz_to_mmh(dbz: float) -> float:
    """Marshall-Palmer: Z = 200 R^1.6."""
    if dbz is None or dbz <= NO_ECHO:
        return 0.0
    return round((10 ** (dbz / 10.0) / 200.0) ** (1 / 1.6), 2)


# --------------------------------------------------------------------------- download
@dataclass
class Frame:
    time: datetime
    path: str
    image: Image.Image
    dbz: np.ndarray


@dataclass
class Fetcher:
    """Downloads frames, caching every tile that has already been seen."""

    session: aiohttp.ClientSession
    user_agent: str
    _frames: dict[str, Frame] = field(default_factory=dict)
    _basemap: Image.Image | None = None

    async def _get(self, url: str) -> bytes | None:
        try:
            async with self.session.get(
                url,
                headers={"User-Agent": self.user_agent},
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                if resp.status != 200:
                    return None
                return await resp.read()
        except (aiohttp.ClientError, TimeoutError):
            return None

    async def async_frames(self, grid: Grid, loop: asyncio.AbstractEventLoop) -> list[Frame]:
        try:
            async with self.session.get(
                INDEX_URL,
                headers={"User-Agent": self.user_agent},
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                resp.raise_for_status()
                index = await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise RadarError(f"radar index unavailable: {err}") from err
        host = index.get("host")
        past = (index.get("radar") or {}).get("past") or []
        if not host or not past:
            raise RadarError("radar index has no frames")
        wanted = {p["path"]: p["time"] for p in past}
        for path in list(self._frames):
            if path not in wanted:
                del self._frames[path]
        for path, ts in wanted.items():
            if path in self._frames:
                continue
            urls = {
                t: f"{host}{path}/{TILE}/{ZOOM}/{t[0]}/{t[1]}/2/0_0.png" for t in grid.tiles()
            }
            data = await asyncio.gather(*(self._get(u) for u in urls.values()))
            if not any(data):
                continue
            tiles = dict(zip(urls, data, strict=True))
            img = await loop.run_in_executor(None, mosaic, grid, tiles)
            dbz = await loop.run_in_executor(None, to_dbz, img)
            self._frames[path] = Frame(datetime.fromtimestamp(ts, timezone.utc), path, img, dbz)
        frames = sorted(self._frames.values(), key=lambda f: f.time)
        if not frames:
            raise RadarError("no radar tiles could be downloaded")
        return frames

    async def async_basemap(self, grid: Grid, loop: asyncio.AbstractEventLoop) -> Image.Image | None:
        """OpenStreetMap background, downloaded once and kept in memory."""
        if self._basemap is None:
            urls = {t: OSM_URL.format(z=ZOOM, x=t[0], y=t[1]) for t in grid.tiles()}
            data = await asyncio.gather(*(self._get(u) for u in urls.values()))
            if any(data):
                self._basemap = await loop.run_in_executor(
                    None, mosaic, grid, dict(zip(urls, data, strict=True))
                )
        return self._basemap


# --------------------------------------------------------------------------- analysis
def _phase_shift(a: np.ndarray, b: np.ndarray) -> tuple[float, float, float]:
    """Sub-pixel shift (dx, dy) that moves ``b`` onto ``a``, plus peak sharpness."""
    win = np.outer(np.hanning(a.shape[0]), np.hanning(a.shape[1]))
    fa, fb = np.fft.fft2(a * win), np.fft.fft2(b * win)
    cross = fa * np.conj(fb)
    r = np.fft.ifft2(cross / (np.abs(cross) + 1e-9)).real
    py, px = np.unravel_index(int(r.argmax()), r.shape)
    peak = r[py, px]
    quality = float(peak / (r.std() + 1e-9))

    def refine(c_m: float, c_0: float, c_p: float) -> float:
        den = c_m - 2 * c_0 + c_p
        return 0.0 if den == 0 else 0.5 * (c_m - c_p) / den

    h, w = r.shape
    dy = py + refine(r[(py - 1) % h, px], peak, r[(py + 1) % h, px])
    dx = px + refine(r[py, (px - 1) % w], peak, r[py, (px + 1) % w])
    if dy > h / 2:
        dy -= h
    if dx > w / 2:
        dx -= w
    return float(dx), float(dy), quality


def estimate_motion(
    frames: list[Frame], grid: Grid, threshold: float
) -> tuple[float, float, float]:
    """Echo motion in pixels per minute (vx, vy) and a 0..1 confidence."""
    if len(frames) < 2:
        return 0.0, 0.0, 0.0
    fields = [np.clip(f.dbz - threshold + 5.0, 0.0, None) for f in frames]
    # Prefer the area around the location; fall back to the whole window.
    r = int(min(grid.size // 2, 120 / grid.km_per_px))
    cy, cx = int(grid.hy), int(grid.hx)
    local = (slice(max(cy - r, 0), cy + r + 1), slice(max(cx - r, 0), cx + r + 1))
    region = local if (fields[-1][local] > 0).mean() > 0.01 else (slice(None), slice(None))

    estimates: list[tuple[float, float, float]] = []
    last = len(frames) - 1
    for newer in (last, last - 1):
        for lag in (1, 2, 3):
            older = newer - lag
            if older < 0:
                continue
            a, b = fields[newer][region], fields[older][region]
            if (a > 0).sum() < 30 or (b > 0).sum() < 30:
                continue
            minutes = (frames[newer].time - frames[older].time).total_seconds() / 60
            if minutes <= 0:
                continue
            dx, dy, q = _phase_shift(a, b)
            estimates.append((dx / minutes, dy / minutes, q))
    if not estimates:
        return 0.0, 0.0, 0.0
    arr = np.array(estimates)
    vx, vy = float(np.median(arr[:, 0])), float(np.median(arr[:, 1]))
    speed_kmh = math.hypot(vx, vy) * grid.km_per_px * 60
    if speed_kmh > MAX_SPEED_KMH:
        return 0.0, 0.0, 0.0
    spread = float(np.median(np.hypot(arr[:, 0] - vx, arr[:, 1] - vy))) * grid.km_per_px * 60
    confidence = max(0.0, min(1.0, 1.0 - spread / 30.0)) * min(1.0, len(estimates) / 4)
    return vx, vy, round(confidence, 2)


def _sample(dbz: np.ndarray, x: float, y: float, radius: float) -> float:
    """Highest reflectivity within ``radius`` pixels of (x, y)."""
    r = int(math.ceil(radius))
    ix, iy = int(round(x)), int(round(y))
    h, w = dbz.shape
    if ix + r < 0 or iy + r < 0 or ix - r >= w or iy - r >= h:
        return NO_ECHO
    win = dbz[max(iy - r, 0) : iy + r + 1, max(ix - r, 0) : ix + r + 1]
    return float(win.max()) if win.size else NO_ECHO


def bearing(dx: float, dy: float) -> float:
    """Compass bearing (degrees) of a pixel offset; +y points south."""
    return round((math.degrees(math.atan2(dx, -dy)) + 360.0) % 360.0, 0)


def compass(deg: float | None) -> str | None:
    if deg is None:
        return None
    return COMPASS[int((deg + 22.5) // 45) % 8]


def intensity_trend(frames: list[Frame], grid: Grid, threshold: float, vx: float, vy: float) -> float:
    """dBZ change per minute of the rain moving over the location (negative = weakening).

    Compares the mean reflectivity of the echoes within 40 km of the location in the
    newest frame with the same, motion-shifted, area about 30 minutes earlier. Only
    weakening is returned: growth is too erratic to extrapolate.
    """
    if len(frames) < 4:
        return 0.0
    new, old = frames[-1], frames[-4]
    minutes = (new.time - old.time).total_seconds() / 60
    if minutes <= 0:
        return 0.0
    r = int(40 / grid.km_per_px)
    cy, cx = int(grid.hy), int(grid.hx)
    sx, sy = int(round(vx * minutes)), int(round(vy * minutes))
    h, w = new.dbz.shape
    y0, y1, x0, x1 = cy - r, cy + r + 1, cx - r, cx + r + 1
    if min(y0, x0, y0 - sy, x0 - sx) < 0 or max(y1, y1 - sy) > h or max(x1, x1 - sx) > w:
        return 0.0
    a = new.dbz[y0:y1, x0:x1]
    b = old.dbz[y0 - sy : y1 - sy, x0 - sx : x1 - sx]
    wa, wb = a[a >= threshold], b[b >= threshold]
    if wa.size < 20 or wb.size < 20:
        return 0.0
    return min(0.0, float(wa.mean() - wb.mean()) / minutes)


# Cell life cycle: how the rain that is about to arrive has been changing.
CELL_RADIUS_KM = 20.0      # window around the arriving rain
CELL_MIN_PIXELS = 15       # smaller than this is noise
GROWING_PCT = 15.0         # area change per 10 min that counts as growing / decaying
GROWING_DBZ = 1.5          # or mean reflectivity change per 10 min


def cell_trend(
    frames: list[Frame], grid: Grid, threshold: float, vx: float, vy: float, x: float, y: float
) -> dict[str, Any] | None:
    """Life cycle of the rain around (x, y) in the newest frame.

    The same window is followed back through older frames along the motion vector, and
    a straight line is fitted to its wet area and mean reflectivity over the last 30-60
    minutes. Returns area change (% per 10 min), reflectivity change (dBZ per 10 min),
    a verdict (growing / steady / decaying) and, when decaying, the minutes until the
    wet area would reach zero.
    """
    use = frames[-6:]
    if len(use) < 3:
        return None
    r = int(CELL_RADIUS_KM / grid.km_per_px)
    t_new = use[-1].time
    ts, areas, means = [], [], []
    h, w = use[-1].dbz.shape
    for f in use:
        dt = (f.time - t_new).total_seconds() / 60  # <= 0
        cx, cy = int(round(x + vx * dt)), int(round(y + vy * dt))
        y0, y1, x0, x1 = max(cy - r, 0), min(cy + r + 1, h), max(cx - r, 0), min(cx + r + 1, w)
        if y1 - y0 < r or x1 - x0 < r:
            continue
        win = f.dbz[y0:y1, x0:x1]
        wet = win[win >= threshold]
        ts.append(dt)
        areas.append(float(wet.size))
        means.append(float(wet.mean()) if wet.size else float(threshold))
    if len(ts) < 3 or max(areas) < CELL_MIN_PIXELS:
        return None
    t = np.array(ts)
    a_slope = float(np.polyfit(t, np.array(areas), 1)[0])  # pixels per minute
    m_slope = float(np.polyfit(t, np.array(means), 1)[0])  # dBZ per minute
    ref_area = max(float(np.mean(areas)), 1.0)
    area_pct = a_slope * 10 / ref_area * 100
    dbz_10 = m_slope * 10
    if area_pct >= GROWING_PCT or (dbz_10 >= GROWING_DBZ and area_pct > -GROWING_PCT):
        verdict = "growing"
    elif area_pct <= -GROWING_PCT or (dbz_10 <= -GROWING_DBZ and area_pct < GROWING_PCT):
        verdict = "decaying"
    else:
        verdict = "steady"
    lifetime = None
    if verdict == "decaying" and a_slope < 0:
        lifetime = max(0.0, areas[-1] / -a_slope)
    return {
        "verdict": verdict,
        "area_pct_10min": round(area_pct, 0),
        "dbz_10min": round(dbz_10, 1),
        "lifetime_min": None if lifetime is None else round(lifetime),
        "area_km2": round(areas[-1] * grid.km_per_px**2),
    }


# Strong rain closing in, independent of the motion vector. Convective systems often
# grow towards a place (new cells forming on one side) while each cell drifts elsewhere,
# so the advection forecast misses them.
STRONG_DBZ = 35.0
APPROACH_KM = 60.0  # how far out strong rain is followed, per direction
APPROACH_ETA_MAX = 60  # only alert for rain expected within this many minutes
NEAR_KM = 20.0  # strong rain this close that is spreading also counts
MAX_JUMP_KM = 25.0  # a bigger step between frames is a different cell, not motion
SECTORS = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")


INTENSITY_PCT = 75.0  # percentile of the strong echoes reported as the alert's intensity
TREND_WINDOW_KM = 15.0  # window followed with the rain's nearest edge for its trend


def rain_category(mm_h: float | None) -> str | None:
    """Usual rain-rate classes (mm/h): light < 2.5 <= moderate < 10 <= heavy < 50 <= violent."""
    if mm_h is None or mm_h <= 0:
        return None
    if mm_h < 2.5:
        return "light"
    if mm_h < 10:
        return "moderate"
    if mm_h < 50:
        return "heavy"
    return "violent"


def _following_trend(
    use: list[Frame], where: list[tuple[int, int] | None], minutes: float, grid: Grid, min_dbz: float
) -> tuple[str | None, float | None]:
    """Growing / steady / decaying of the approaching rain itself.

    The window moves with the rain's nearest edge, so rain entering the followed area
    from farther out does not read as growth (the old per-direction area did, and said
    "growing" for almost every alert).
    """
    pts = [(f, w) for f, w in zip(use, where) if w is not None]
    if len(pts) < 2:
        return None, None
    r = max(1, int(TREND_WINDOW_KM / grid.km_per_px))
    h, w_ = use[-1].dbz.shape

    def strong_area(f: Frame, xy: tuple[int, int]) -> float:
        x, y = xy
        win = f.dbz[max(y - r, 0) : min(y + r + 1, h), max(x - r, 0) : min(x + r + 1, w_)]
        return float((win >= min_dbz).sum())

    a0, a1 = strong_area(*pts[0]), strong_area(*pts[-1])
    span = max((pts[-1][0].time - pts[0][0].time).total_seconds() / 60, 1.0)
    if max(a0, a1) < CELL_MIN_PIXELS / 3:
        return None, None
    pct = (a1 - a0) / max((a0 + a1) / 2, 1.0) * 100 / (span / 10)
    trend = "growing" if pct >= TREND_PCT else "decaying" if pct <= -TREND_PCT else "steady"
    return trend, round(pct, 0)


TREND_PCT = 15.0  # % per 10 min of the followed strong area


def approach(
    frames: list[Frame],
    grid: Grid,
    min_dbz: float = STRONG_DBZ,
    continuous: bool = True,
    allow_spreading: bool = True,
) -> dict[str, Any] | None:
    """Rain of at least min_dbz closing in, followed separately in 8 directions over ~30 minutes.

    Independent of the motion vector: convective systems often advance towards a
    place while each cell drifts elsewhere, and rain leaving on one side must not
    hide rain arriving from another.

    With continuous=True "closing in" needs the rain seen in each of the last three
    frames without jumping more than MAX_JUMP_KM, so a new cell popping up nearer
    is not mistaken for fast-moving rain.
    """
    use = frames[-4:]
    if len(use) < 2:
        return None
    yy, xx = np.ogrid[: grid.size, : grid.size]
    dx, dy = xx - grid.hx, yy - grid.hy
    dist = np.hypot(dx, dy) * grid.km_per_px
    sector = (((np.degrees(np.arctan2(dx, -dy)) + 360 + 22.5) % 360) // 45).astype(int)
    inside = dist <= APPROACH_KM
    minutes = max((use[-1].time - use[0].time).total_seconds() / 60, 1.0)
    best: dict[str, Any] | None = None
    sector_km: dict[str, float | None] = {}  # nearest such rain now, per direction
    for i in range(8):
        cells = (sector == i) & inside
        near, area, where = [], [], []
        for f in use:
            m = cells & (f.dbz >= min_dbz)
            if m.any():
                ys_, xs_ = np.nonzero(m)
                j = int(np.argmin(dist[ys_, xs_]))
                near.append(float(dist[ys_[j], xs_[j]]))
                where.append((int(xs_[j]), int(ys_[j])))
            else:
                near.append(None)
                where.append(None)
            area.append(float((m & (dist <= NEAR_KM)).sum() * grid.km_per_px**2))
        now_km = near[-1]
        sector_km[SECTORS[i]] = None if now_km is None else round(now_km, 1)
        if now_km is None:
            continue
        seen = [d for d in near if d is not None]
        old_km = seen[0]
        # consistently closing: overall at least 3 km nearer, never jumping back out
        steps = [b - a for a, b in zip(seen, seen[1:])]
        closing = len(seen) >= 2 and old_km - now_km >= 3.0 and all(st <= 3.0 for st in steps)
        if continuous and (len(near) < 3 or any(d is None for d in near[-3:]) or any(abs(st) > MAX_JUMP_KM for st in steps)):
            closing = False
        # clearly closing: three or more frames, never moving away, at least two real steps in
        clear = len(seen) >= 3 and old_km - now_km >= 3.0 and all(st <= 0.5 for st in steps) and sum(st <= -1.0 for st in steps) >= 2
        eta = None
        if closing:
            left = now_km / ((old_km - now_km) / minutes)
            if left <= APPROACH_ETA_MAX:
                eta = left  # minutes after the newest frame; made relative to "now" in analyse()
        spreading = allow_spreading and now_km <= NEAR_KM and area[-1] >= 50 and area[-1] >= 1.5 * max(area[0], 1.0)
        if not (eta is not None or spreading):
            continue
        m = cells & (use[-1].dbz >= min_dbz)
        ys, xs = np.nonzero(m)
        k = int(np.argmin(dist[ys, xs]))
        # intensity: a high percentile of the strong echoes in the leading part of the
        # approaching rain. The single strongest pixel overstates what falls at one place.
        lead = cells & (dist <= now_km + 15.0) & (use[-1].dbz >= min_dbz)
        level = float(np.percentile(use[-1].dbz[lead], INTENSITY_PCT))
        trend, pct = _following_trend(use, where, minutes, grid, min_dbz)
        cand = {
            "intensity_mm_h": round(dbz_to_mmh(level), 1),
            "intensity_category": rain_category(dbz_to_mmh(level)),
            "trend": trend,
            "trend_pct_10min": pct,
            "clear": clear and eta is not None,
            "approaching": True,
            "distance_km": round(now_km, 1),
            "bearing": bearing(xs[k] - grid.hx, ys[k] - grid.hy),
            "area_km2": round(area[-1]),
            "eta_min": eta,
            "sector": SECTORS[i],
        }
        key = eta if eta is not None else now_km
        if best is None or key < best["_key"]:
            best = {**cand, "_key": key}
    if best is None:
        return {"approaching": False, "distance_km": None, "bearing": None, "area_km2": 0, "eta_min": None,
                "sector": None, "intensity_mm_h": None, "intensity_category": None, "trend": None,
                "trend_pct_10min": None, "clear": False, "sector_km": sector_km}
    best.pop("_key")
    best["sector_km"] = sector_km
    return best


def _approach_now(frames: list[Frame], grid: Grid, now: datetime, **kw: Any) -> dict[str, Any] | None:
    a = approach(frames, grid, **kw)
    if not a or a.get("eta_min") is None:
        return a
    arrival = frames[-1].time + timedelta(minutes=a["eta_min"])
    left = (arrival - now).total_seconds() / 60
    eta = int(max(5, round(left / 5) * 5))
    a["eta_min"] = eta
    # the newest frame is minutes old: never show an arrival time already in the past
    a["arrival"] = max(arrival, now + timedelta(minutes=eta)) if left < 5 else arrival
    return a


def analyse(
    frames: list[Frame],
    grid: Grid,
    *,
    now: datetime,
    threshold: float,
    horizon_min: int,
    step_min: int = 5,
) -> dict[str, Any]:
    """Current conditions at the location and the extrapolated nowcast."""
    last = frames[-1]
    age = max(0.0, (now - last.time).total_seconds() / 60)
    vx, vy, confidence = estimate_motion(frames, grid, threshold)
    motion_ok = confidence >= MIN_CONFIDENCE
    if not motion_ok:
        # Too few echoes or inconsistent estimates: do not move the rain at all, so no
        # arrival time is invented from a bogus vector.
        vx = vy = 0.0
    trend = intensity_trend(frames, grid, threshold, vx, vy)

    dbz_now = _sample(last.dbz, grid.hx, grid.hy, 1.5)
    # The newest frame is already some minutes old: move it forward to "now".
    dbz_now_adv = _sample(last.dbz, grid.hx - vx * age, grid.hy - vy * age, 1.5)
    here_dbz = max(dbz_now, dbz_now_adv)
    raining = here_dbz >= threshold

    forecast: list[dict[str, Any]] = []
    minutes_to_rain: int | None = 0 if raining else None
    arrival_dbz = max(dbz_now, dbz_now_adv) if raining else NO_ECHO
    minutes_to_stop: int | None = None
    dry_run = 0
    for m in range(step_min, horizon_min + 1, step_min):
        t = age + m
        # Uncertainty grows with lead time - but only when the rain is actually being
        # moved: with no trusted motion a growing radius would "reach" rain that is
        # standing still and invent an arrival time.
        radius = 1.5 + t / 20.0 if motion_ok else 1.5
        d = _sample(last.dbz, grid.hx - vx * t, grid.hy - vy * t, radius)
        if d > NO_ECHO:
            d += trend * t
        if raining and minutes_to_stop is None:
            # For the end of the rain use a tight footprint: the widened one above
            # deliberately errs towards "still raining".
            core = _sample(last.dbz, grid.hx - vx * t, grid.hy - vy * t, 1.5)
            core = core + trend * t if core > NO_ECHO else core
            dry_run = dry_run + 1 if core < threshold else 0
            if dry_run >= 2:
                minutes_to_stop = m - step_min
        forecast.append(
            {
                "datetime": (now + timedelta(minutes=m)).isoformat(),
                "minutes": m,
                "dbz": None if d <= NO_ECHO else round(d, 1),
                "intensity": dbz_to_mmh(d) if d >= threshold else 0.0,
            }
        )
        if minutes_to_rain is None and d >= threshold:
            minutes_to_rain = m
            arrival_dbz = d

    # "Intensity on arrival": the leading edge is always weak, so report the strongest
    # rain expected in the first 30 minutes after it starts.
    if minutes_to_rain is not None:
        window = [
            f["dbz"]
            for f in forecast
            if f["dbz"] is not None and minutes_to_rain <= f["minutes"] <= minutes_to_rain + 30
        ]
        if minutes_to_rain == 0:
            window.append(max(dbz_now, dbz_now_adv))
        if window:
            arrival_dbz = max(arrival_dbz, max(window))

    wet = last.dbz >= threshold
    nearest_km = nearest_deg = None
    if wet.any():
        ys, xs = np.nonzero(wet)
        dist = np.hypot(xs - grid.hx, ys - grid.hy)
        i = int(dist.argmin())
        nearest_km = round(float(dist[i]) * grid.km_per_px, 1)
        nearest_deg = bearing(xs[i] - grid.hx, ys[i] - grid.hy)
    yy, xx = np.ogrid[: grid.size, : grid.size]
    near = np.hypot(xx - grid.hx, yy - grid.hy) * grid.km_per_px <= 25
    coverage = round(float(wet[near].mean() * 100), 1)

    # Life cycle of the rain that is forecast to arrive: where it is now on the map.
    cell = None
    dissipates = False
    if minutes_to_rain is not None and not raining and motion_ok:
        lead = age + minutes_to_rain
        cell = cell_trend(frames, grid, threshold, vx, vy, grid.hx - vx * lead, grid.hy - vy * lead)
        if cell and cell["lifetime_min"] is not None and cell["lifetime_min"] < lead:
            # Shrinking fast enough to vanish before it gets here.
            dissipates = True
    elif raining:
        cell = cell_trend(frames, grid, threshold, vx, vy, grid.hx - vx * age, grid.hy - vy * age)
    if dissipates:
        minutes_to_rain = None
        arrival_dbz = NO_ECHO
        for f in forecast:
            f["dbz"], f["intensity"] = None, 0.0

    speed = math.hypot(vx, vy) * grid.km_per_px * 60
    # Slow, light rain drifting about is what turned into most false "rain in X min"
    # in the archive: it rarely keeps its course. Raining here is still reported.
    slow_light = (
        not raining
        and minutes_to_rain is not None
        and speed < SLOW_KMH
        and dbz_to_mmh(arrival_dbz) < LIGHT_MMH
    )
    # Far-off arrivals: about half never came and the time was off by up to an hour.
    # Kept as "possible rain later", without a time.
    possible_later = False
    if not raining and minutes_to_rain is not None and not slow_light and minutes_to_rain > MAX_TIMED_MIN:
        possible_later = True
    if slow_light or possible_later:
        minutes_to_rain = None
        arrival_dbz = NO_ECHO
    heading = bearing(vx, vy) if motion_ok and speed >= 2 else None
    # Where the rain that will arrive is right now, seen from the location.
    arrival_from = None
    if not raining and minutes_to_rain is not None and heading is not None:
        arrival_from = bearing(-vx, -vy)
    return {
        "radar_time": last.time,
        "radar_age_min": round(age, 1),
        "frames": len(frames),
        "raining": raining,
        # same value that decides "raining": the radar image is minutes old, so the rain
        # moved on by now is taken into account, else it could be raining at 0 mm/h
        "dbz_now": None if here_dbz <= NO_ECHO else round(here_dbz, 1),
        "intensity_now": dbz_to_mmh(here_dbz) if raining else 0.0,
        "minutes_to_rain": minutes_to_rain,
        "minutes_to_stop": minutes_to_stop,
        "trend_dbz_10min": round(trend * 10, 1),
        "arrival_intensity": dbz_to_mmh(arrival_dbz) if minutes_to_rain is not None else None,
        "max_intensity": max((f["intensity"] for f in forecast), default=0.0),
        "nearest_km": 0.0 if raining else nearest_km,
        "nearest_bearing": None if raining else nearest_deg,
        "coverage_25km": coverage,
        "speed_kmh": round(speed, 0) if motion_ok else None,
        "motion_ok": motion_ok,
        "arrival_from": arrival_from,
        "cell_trend": cell["verdict"] if cell else None,
        "cell": cell,
        "dissipates_before_arrival": dissipates,
        "slow_light_ignored": slow_light,
        "possible_rain_later": possible_later,
        "approach": _approach_now(frames, grid, now),
        # any rain (not only strong) closing in: works when the motion has no confidence
        "rain_approach": _approach_now(frames, grid, now, min_dbz=threshold, allow_spreading=False),
        "heading": heading,
        "confidence": confidence,
        "motion_px_min": (vx, vy),
        "forecast": forecast,
    }


# --------------------------------------------------------------------------- rendering
FONT_FILE = Path(__file__).parent / "fonts" / "DejaVuSans.ttf"


@lru_cache(maxsize=8)
def _font(size: int) -> ImageFont.ImageFont:
    # Pillow's built-in font has no accented letters (ã, ç, é...), so ship DejaVu Sans.
    try:
        return ImageFont.truetype(str(FONT_FILE), size)
    except OSError:
        pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow < 10.1
        return ImageFont.load_default()


def _shift(img: Image.Image, dx: float, dy: float) -> Image.Image:
    out = Image.new("RGBA", img.size, (0, 0, 0, 0))
    out.paste(img, (int(round(dx)), int(round(dy))))
    return out


def _decorate(
    img: Image.Image, grid: Grid, result: dict[str, Any], title: str, out_size: int
) -> Image.Image:
    img = img.resize((out_size, out_size), Image.LANCZOS)
    draw = ImageDraw.Draw(img)
    s = out_size / grid.size
    cx, cy = grid.hx * s, grid.hy * s
    font = _font(max(12, out_size // 40))
    for km in (10, 25, 50, 100, 200):
        if km > grid.radius_km:
            break
        r = km / grid.km_per_px * s
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=(70, 70, 70, 170), width=1)
        draw.text((cx + r * 0.71 + 2, cy - r * 0.71 - 14), f"{km} km", fill=(50, 50, 50, 255), font=font)
    vx, vy = result["motion_px_min"]
    if result["heading"] is not None:
        ln = min(out_size * 0.12, math.hypot(vx, vy) * 30 * s)  # 30 minutes of travel
        ang = math.atan2(vy, vx)
        ex, ey = cx + ln * math.cos(ang), cy + ln * math.sin(ang)
        draw.line((cx, cy, ex, ey), fill=(30, 30, 30, 230), width=3)
        for side in (2.6, -2.6):
            draw.line(
                (ex, ey, ex + 10 * math.cos(ang + side), ey + 10 * math.sin(ang + side)),
                fill=(30, 30, 30, 230),
                width=3,
            )
    draw.ellipse((cx - 6, cy - 6, cx + 6, cy + 6), fill=(220, 0, 0, 255), outline=(255, 255, 255, 255), width=2)
    bar = int(font.size * 1.6) if hasattr(font, "size") else 22
    draw.rectangle((0, 0, out_size, bar), fill=(255, 255, 255, 215))
    draw.text((6, 4), title, fill=(0, 0, 0, 255), font=font)
    draw.rectangle((0, out_size - bar, out_size, out_size), fill=(255, 255, 255, 190))
    draw.text((6, out_size - bar + 4), "Weather data by RainViewer | Map (c) OpenStreetMap contributors", fill=(60, 60, 60, 255), font=font)
    return img


def render(
    frames: list[Frame],
    grid: Grid,
    result: dict[str, Any],
    basemap: Image.Image | None,
    tz: Any,
    *,
    animated: bool,
    language: str | None = "en",
    out_size: int = 600,
    future_steps: int = 3,
) -> bytes:
    """PNG of the latest frame, or an animated GIF of the past frames plus nowcast."""
    if basemap is not None:
        bg = Image.blend(basemap, Image.new("RGBA", basemap.size, (255, 255, 255, 255)), 0.35)
    else:
        bg = Image.new("RGBA", (grid.size, grid.size), (236, 236, 236, 255))

    text = labels(language)

    def eta_text() -> str:
        if result["raining"]:
            stop = result["minutes_to_stop"]
            return text["raining_stops"].format(m=stop) if stop is not None else text["raining"]
        m = result["minutes_to_rain"]
        return text["rain_in"].format(m=m) if m is not None else text["no_rain"]

    def frame_img(img: Image.Image, when: datetime, label: str) -> Image.Image:
        local = when.astimezone(tz)
        return _decorate(Image.alpha_composite(bg, img), grid, result, f"{local:%H:%M} {label}", out_size)

    if not animated:
        out = frame_img(frames[-1].image, frames[-1].time, f"| {eta_text()}")
        buf = io.BytesIO()
        out.convert("RGB").save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    images = [frame_img(f.image, f.time, text["radar"]) for f in frames]
    vx, vy = result["motion_px_min"]
    step = 10
    # Forecast frames only make sense when the motion is trusted; otherwise they would
    # just repeat the last radar image.
    if not result.get("motion_ok", True):
        future_steps = 0
    for k in range(1, future_steps + 1):
        t = k * step
        when = frames[-1].time + timedelta(minutes=t)
        images.append(frame_img(_shift(frames[-1].image, vx * t, vy * t), when, text["forecast"]))
    images += [images[-1]] * 2
    rgb = [im.convert("RGB").quantize(colors=128, method=Image.Quantize.MEDIANCUT) for im in images]
    buf = io.BytesIO()
    rgb[0].save(buf, format="GIF", save_all=True, append_images=rgb[1:], duration=600, loop=0, optimize=True)
    return buf.getvalue()
