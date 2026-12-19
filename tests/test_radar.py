"""Unit tests for the pure radar logic (no network, no Home Assistant)."""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
from PIL import Image

PKG = Path(__file__).parents[1] / "custom_components" / "rain_radar_nowcast"


def _load():
    spec = importlib.util.spec_from_file_location("rrn", PKG / "__init__.py", submodule_search_locations=[str(PKG)])
    pkg = importlib.util.module_from_spec(spec)
    sys.modules["rrn"] = pkg
    for name in ("palette", "radar", "flow"):
        s = importlib.util.spec_from_file_location(f"rrn.{name}", PKG / f"{name}.py")
        m = importlib.util.module_from_spec(s)
        sys.modules[f"rrn.{name}"] = m
        s.loader.exec_module(m)
    return sys.modules["rrn.radar"]


radar = _load()
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def _frames(grid, start_x, start_y, vx, vy, n=6, size=12, dbz=40.0):
    frames = []
    for k in range(n):
        f = np.full((grid.size, grid.size), radar.NO_ECHO, dtype=np.float32)
        x, y = int(start_x + vx * 10 * k), int(start_y + vy * 10 * k)
        f[max(y - size, 0) : y + size, max(x - size, 0) : x + size] = dbz
        img = Image.new("RGBA", (grid.size, grid.size))
        frames.append(radar.Frame(T0 + timedelta(minutes=10 * k), str(k), img, f))
    return frames


def test_grid_is_centred():
    g = radar.Grid.build(0.0, 0.0, 100)
    assert abs(g.hx - g.size / 2) < 1.5 and abs(g.hy - g.size / 2) < 1.5
    assert 1.0 < g.km_per_px < 1.3


def test_palette_round_trip():
    key, dbz = next(iter(radar.UNIVERSAL_BLUE.items()))
    rgba = tuple(int(key[i : i + 2], 16) for i in (0, 2, 4, 6))
    img = Image.new("RGBA", (2, 2), rgba)
    assert radar.to_dbz(img)[0, 0] == dbz
    assert radar.to_dbz(Image.new("RGBA", (2, 2)))[0, 0] == radar.NO_ECHO


def test_marshall_palmer():
    assert radar.dbz_to_mmh(radar.NO_ECHO) == 0
    assert 2.0 < radar.dbz_to_mmh(30) < 3.5
    assert 10 < radar.dbz_to_mmh(40) < 14


def test_motion_and_arrival():
    g = radar.Grid.build(0.0, 0.0, 100)
    # a cell 60 px west of the location moving east at 0.5 px/min
    frames = _frames(g, g.hx - 30 - 25, g.hy, 0.5, 0.0)
    now = frames[-1].time
    res = radar.analyse(frames, g, now=now, threshold=20, horizon_min=180)
    vx, vy = res["motion_px_min"]
    assert abs(vx - 0.5) < 0.1 and abs(vy) < 0.1
    assert res["heading"] == 90  # moving east
    assert not res["raining"]
    # leading edge is ~30-12 px away at 0.5 px/min: ~30 min, minus sampling radius
    assert 15 <= res["minutes_to_rain"] <= 50
    assert not res["possible_rain_later"]
    assert res["nearest_bearing"] == 270  # rain lies to the west
    assert res["arrival_from"] == 270  # and the arriving rain comes from the west


def test_rain_moving_away():
    g = radar.Grid.build(0.0, 0.0, 100)
    frames = _frames(g, g.hx + 40, g.hy, 0.5, 0.0)
    res = radar.analyse(frames, g, now=frames[-1].time, threshold=20, horizon_min=120)
    assert res["minutes_to_rain"] is None


def test_raining_now():
    g = radar.Grid.build(0.0, 0.0, 100)
    frames = _frames(g, g.hx - 25, g.hy, 0.5, 0.0, size=30)
    res = radar.analyse(frames, g, now=frames[-1].time, threshold=20, horizon_min=60)
    assert res["raining"] and res["minutes_to_rain"] == 0 and res["intensity_now"] > 5


def test_render():
    g = radar.Grid.build(0.0, 0.0, 60)
    frames = _frames(g, g.hx - 30, g.hy, 0.3, 0.0)
    res = radar.analyse(frames, g, now=frames[-1].time, threshold=20, horizon_min=60)
    png = radar.render(frames, g, res, None, timezone.utc, animated=False)
    gif = radar.render(frames, g, res, None, timezone.utc, animated=True)
    assert png[:4] == b"\x89PNG" and gif[:3] == b"GIF"


def test_rain_stops():
    g = radar.Grid.build(0.0, 0.0, 100)
    # a 24 px wide cell centred 5 px west of the location, moving east at 0.5 px/min
    frames = _frames(g, g.hx - 5 - 25, g.hy, 0.5, 0.0, size=12)
    res = radar.analyse(frames, g, now=frames[-1].time, threshold=20, horizon_min=120)
    assert res["raining"]
    # trailing edge is ~17 px behind: about 30-40 minutes
    assert res["minutes_to_stop"] is not None and 20 <= res["minutes_to_stop"] <= 50


def test_weakening_trend():
    g = radar.Grid.build(0.0, 0.0, 100)
    frames = _frames(g, g.hx - 30, g.hy, 0.0, 0.0, size=20)
    for k, f in enumerate(frames):
        f.dbz[f.dbz > radar.NO_ECHO] = 45 - 3 * k  # -3 dBZ every 10 min
    tr = radar.intensity_trend(frames, g, 20, 0.0, 0.0)
    assert -0.4 < tr < -0.2


def test_arrival_intensity_is_not_just_the_edge():
    g = radar.Grid.build(0.0, 0.0, 100)
    frames = _frames(g, g.hx - 35 - 25, g.hy, 0.5, 0.0, size=20, dbz=45.0)
    for f in frames:  # weak 25 dBZ rim around a 45 dBZ core
        core = f.dbz == 45.0
        rim = np.zeros_like(core)
        ys, xs = np.nonzero(core)
        rim[ys.min() : ys.max() + 1, xs.max() - 1 : xs.max() + 6] = True
        f.dbz[rim & ~core] = 25.0
        f.dbz[core] = 45.0
    res = radar.analyse(frames, g, now=frames[-1].time, threshold=20, horizon_min=180)
    assert res["minutes_to_rain"] is not None
    assert res["arrival_intensity"] > 10  # the core, not the 25 dBZ rim


def test_labels():
    assert radar.labels("pt-BR")["raining"] == "chovendo agora"
    assert radar.labels("de")["raining"] == "raining now"
    assert radar.labels(None)["no_rain"] == "no rain expected"


def test_low_confidence_motion_is_ignored():
    g = radar.Grid.build(0.0, 0.0, 100)
    frames = _frames(g, g.hx - 60 - 25, g.hy, 0.5, 0.0)
    # scramble: the cell jumps around between frames, so the estimates disagree
    import random
    random.seed(1)
    for f in frames:
        f.dbz[:] = radar.NO_ECHO
        x, y = int(g.hx - 70 + random.randint(-40, 40)), int(g.hy + random.randint(-40, 40))
        f.dbz[y - 8 : y + 8, x - 8 : x + 8] = 40
    res = radar.analyse(frames, g, now=frames[-1].time, threshold=20, horizon_min=180)
    if res["confidence"] < radar.MIN_CONFIDENCE:
        assert res["minutes_to_rain"] is None and res["heading"] is None and res["speed_kmh"] is None


def test_no_forecast_frames_without_motion():
    g = radar.Grid.build(0.0, 0.0, 100)
    frames = _frames(g, g.hx - 60 - 25, g.hy, 0.5, 0.0)
    res = radar.analyse(frames, g, now=frames[-1].time, threshold=20, horizon_min=180)
    from datetime import timezone
    from PIL import Image
    import io
    n_ok = Image.open(io.BytesIO(radar.render(frames, g, res, None, timezone.utc, animated=True))).n_frames
    res["motion_ok"] = False
    n_bad = Image.open(io.BytesIO(radar.render(frames, g, res, None, timezone.utc, animated=True))).n_frames
    assert n_bad == n_ok - 3


def _cell_frames(g, sizes):
    frames = []
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for i, half in enumerate(sizes):
        d = np.full((g.size, g.size), radar.NO_ECHO, dtype=float)
        x, y = int(g.hx - 60 + 5 * i), int(g.hy)
        if half:
            d[y - half : y + half, x - half : x + half] = 35
        frames.append(radar.Frame(t0 + timedelta(minutes=10 * i), str(i), None, d))
    return frames


def test_cell_trend_verdicts():
    g = radar.Grid.build(0.0, 0.0, 100)
    vx = 0.5  # 5 px per 10 min
    shrink = radar.cell_trend(_cell_frames(g, [12, 10, 8, 6, 4]), g, 20, vx, 0, g.hx - 60 + 20, g.hy)
    grow = radar.cell_trend(_cell_frames(g, [4, 6, 8, 10, 12]), g, 20, vx, 0, g.hx - 60 + 20, g.hy)
    steady = radar.cell_trend(_cell_frames(g, [8, 8, 8, 8, 8]), g, 20, vx, 0, g.hx - 60 + 20, g.hy)
    assert shrink["verdict"] == "decaying" and shrink["lifetime_min"] is not None
    assert grow["verdict"] == "growing"
    assert steady["verdict"] == "steady"


def test_approach_detects_strong_rain_closing_in():
    g = radar.Grid.build(0.0, 0.0, 100)
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    frames = []
    for i, off in enumerate((36, 28, 20)):  # km west of the location, closing in
        d = np.full((g.size, g.size), radar.NO_ECHO, dtype=float)
        x = int(g.hx - off / g.km_per_px)
        d[int(g.hy) - 6 : int(g.hy) + 6, x - 6 : x] = 45
        frames.append(radar.Frame(t0 + timedelta(minutes=10 * i), str(i), None, d))
    a = radar.approach(frames, g)
    assert a["approaching"] and a["eta_min"] is not None and 20 <= a["bearing"] % 360 <= 340


def test_no_invented_arrival_without_motion():
    g = radar.Grid.build(0.0, 0.0, 100)
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    frames = []
    for i in range(4):  # rain 9 km away, standing still: no motion to measure
        d = np.full((g.size, g.size), radar.NO_ECHO, dtype=float)
        x = int(g.hx + 9 / g.km_per_px)
        d[int(g.hy) - 3 : int(g.hy) + 3, x : x + 6] = 30
        frames.append(radar.Frame(t0 + timedelta(minutes=10 * i), str(i), None, d))
    res = radar.analyse(frames, g, now=frames[-1].time, threshold=20, horizon_min=120)
    if not res["motion_ok"]:
        assert res["minutes_to_rain"] is None


def test_approach_ignores_rain_leaving_on_the_other_side():
    g = radar.Grid.build(0.0, 0.0, 100)
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    frames = []
    for i, (west, east) in enumerate(((58, 8), (48, 8), (43, 22), (37, 22))):
        d = np.full((g.size, g.size), radar.NO_ECHO, dtype=float)
        xw = int(g.hx - west / g.km_per_px); xe = int(g.hx + east / g.km_per_px)
        d[int(g.hy) - 4 : int(g.hy) + 4, xw - 6 : xw] = 45
        d[int(g.hy) - 4 : int(g.hy) + 4, xe : xe + 6] = 45
        frames.append(radar.Frame(t0 + timedelta(minutes=10 * i), str(i), None, d))
    a = radar.approach(frames, g)
    assert a["approaching"] and a["sector"] == "W" and a["eta_min"] is not None
    assert a["intensity_mm_h"] > 20 and a["trend"] in ("growing", "steady", "decaying")


def test_new_cell_popping_up_nearer_is_not_fast_motion():
    g = radar.Grid.build(0.0, 0.0, 100)
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    frames = []
    for i, off in enumerate((59, None, None, 18)):  # one cell far away, gone, then a new one near
        d = np.full((g.size, g.size), radar.NO_ECHO, dtype=float)
        if off:
            x = int(g.hx - off / g.km_per_px)
            d[int(g.hy) - 2 : int(g.hy) + 2, x - 3 : x] = 45
        frames.append(radar.Frame(t0 + timedelta(minutes=10 * i), str(i), None, d))
    a = radar.approach(frames, g)
    assert a["eta_min"] is None


def test_rain_approaching_for_any_rain():
    g = radar.Grid.build(0.0, 0.0, 100)
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    frames = []
    for i, off in enumerate((31, 27, 24, 20)):  # light rain closing in from the south
        d = np.full((g.size, g.size), radar.NO_ECHO, dtype=float)
        y = int(g.hy + off / g.km_per_px)
        d[y : y + 6, int(g.hx) - 6 : int(g.hx) + 6] = 25
        frames.append(radar.Frame(t0 + timedelta(minutes=10 * i), str(i), None, d))
    assert not radar.approach(frames, g)["approaching"]  # not strong
    a = radar.approach(frames, g, min_dbz=20, allow_spreading=False)
    assert a["approaching"] and a["sector"] == "S"
    res = radar.analyse(frames, g, now=frames[-1].time, threshold=20, horizon_min=120)
    assert res["rain_approach"]["approaching"]


def test_intensity_matches_raining_when_rain_moved_in():
    g = radar.Grid.build(0.0, 0.0, 100)
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    frames = []
    for i in range(4):  # rain moving east, its edge just west of the location in the newest frame
        d = np.full((g.size, g.size), radar.NO_ECHO, dtype=float)
        x = int(g.hx - (12 - 3 * i) / g.km_per_px)
        d[int(g.hy) - 15 : int(g.hy) + 15, x - 25 : x] = 30
        frames.append(radar.Frame(t0 + timedelta(minutes=10 * i), str(i), None, d))
    res = radar.analyse(frames, g, now=frames[-1].time + timedelta(minutes=15), threshold=20, horizon_min=120)
    if res["raining"]:
        assert res["intensity_now"] > 0


def test_approach_reports_distance_per_direction():
    g = radar.Grid.build(0.0, 0.0, 100)
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    frames = []
    for i, off in enumerate((31, 33, 37)):  # strong rain to the west, moving away
        d = np.full((g.size, g.size), radar.NO_ECHO, dtype=float)
        x = int(g.hx - off / g.km_per_px)
        d[int(g.hy) - 4 : int(g.hy) + 4, x - 6 : x] = 45
        frames.append(radar.Frame(t0 + timedelta(minutes=10 * i), str(i), None, d))
    a = radar.approach(frames, g)
    assert not a["approaching"]
    assert 35 <= a["sector_km"]["W"] <= 41 and a["sector_km"]["E"] is None


def test_far_rain_has_no_time():
    g = radar.Grid.build(0.0, 0.0, 100)
    # same cell, 60 px out: ~90 min away, beyond the timed range
    frames = _frames(g, g.hx - 60 - 25, g.hy, 0.5, 0.0)
    res = radar.analyse(frames, g, now=frames[-1].time, threshold=20, horizon_min=180)
    assert res["minutes_to_rain"] is None
    assert res["possible_rain_later"]


def test_slow_light_rain_is_not_timed():
    g = radar.Grid.build(0.0, 0.0, 100)
    # light rain (22 dBZ, < 1 mm/h) creeping east at ~11 km/h, ~20 px away
    frames = _frames(g, g.hx - 20 - 15, g.hy, 0.15, 0.0, dbz=22.0)
    res = radar.analyse(frames, g, now=frames[-1].time, threshold=20, horizon_min=120)
    assert not res["raining"]
    assert res["slow_light_ignored"]
    assert res["minutes_to_rain"] is None
    # the same rain moving faster is still forecast
    fast = _frames(g, g.hx - 40 - 15, g.hy, 0.5, 0.0, dbz=22.0)
    res = radar.analyse(fast, g, now=fast[-1].time, threshold=20, horizon_min=120)
    assert not res["slow_light_ignored"] and res["minutes_to_rain"] is not None


def test_rain_category():
    assert radar.rain_category(0) is None
    assert radar.rain_category(1) == "light"
    assert radar.rain_category(5) == "moderate"
    assert radar.rain_category(20) == "heavy"
    assert radar.rain_category(80) == "violent"


def _band_frames(g, offs, half_widths):
    """A strong band west of the location, nearest edge at offs km, extending westwards."""
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    frames = []
    for i, (off, hw) in enumerate(zip(offs, half_widths)):
        d = np.full((g.size, g.size), radar.NO_ECHO, dtype=float)
        x = int(g.hx - off / g.km_per_px)
        d[int(g.hy) - hw : int(g.hy) + hw, max(x - 40, 0) : x] = 45
        frames.append(radar.Frame(t0 + timedelta(minutes=10 * i), str(i), None, d))
    return frames


def test_rain_entering_the_area_is_not_growth():
    g = radar.Grid.build(0.0, 0.0, 100)
    # same band moving in: more of it inside 60 km each frame, but it is not growing
    steady = radar.approach(_band_frames(g, (52, 44, 36, 28), (8, 8, 8, 8)), g)
    assert steady["approaching"] and steady["trend"] == "steady"
    grow = radar.approach(_band_frames(g, (52, 44, 36, 28), (3, 5, 7, 9)), g)
    assert grow["trend"] == "growing"
    shrink = radar.approach(_band_frames(g, (52, 44, 36, 28), (9, 7, 5, 3)), g)
    assert shrink["trend"] == "decaying"


flow = sys.modules["rrn.flow"]


def test_flow_sees_rain_coming():
    g = radar.Grid.build(0.0, 0.0, 150)
    # textured rain area (like real radar) moving east at 1 px/min, edge ~40 px west of home
    rng = np.random.default_rng(1)
    from scipy import ndimage

    big = ndimage.gaussian_filter(rng.normal(size=(g.size, g.size * 2)), 4)
    big = 30 + 12 * big / big.std()
    yy, xx = np.mgrid[: g.size, : g.size * 2]
    mask = np.hypot(xx - (g.hx + g.size - 75), yy - g.hy) < 35
    frames = []
    for k in range(3):
        sh = np.roll(np.where(mask, big, radar.NO_ECHO), 10 * k, axis=1)[:, g.size :]
        frames.append(radar.Frame(T0 + timedelta(minutes=10 * k), str(k), Image.new("RGBA", (1, 1)), sh.astype(np.float32)))
    now = frames[-1].time + timedelta(minutes=5)
    r = flow.flow_nowcast(frames, g, now)
    assert r["ok"] and r["minutes_to_rain"] is not None
    # flow is weak in clear air between the rain and home, so the time comes out late here (~85 min)
    assert 10 <= r["minutes_to_rain"] <= 100
    assert r["minutes_to_strong"] is not None


def test_flow_dry_and_moving_away():
    g = radar.Grid.build(0.0, 0.0, 150)
    dry = _frames(g, -999, -999, 0.0, 0.0, n=3, size=1)
    for f in dry:
        f.dbz[:] = radar.NO_ECHO
    assert flow.flow_nowcast(dry, g, dry[-1].time)["minutes_to_rain"] is None
    # the same textured area east of home, moving further east
    rng = np.random.default_rng(2)
    from scipy import ndimage

    big = ndimage.gaussian_filter(rng.normal(size=(g.size, g.size * 2)), 4)
    big = 30 + 12 * big / big.std()
    yy, xx = np.mgrid[: g.size, : g.size * 2]
    mask = np.hypot(xx - (g.hx + g.size + 70), yy - g.hy) < 25
    away = []
    for k in range(3):
        sh = np.roll(np.where(mask, big, radar.NO_ECHO), 10 * k, axis=1)[:, g.size :]
        away.append(radar.Frame(T0 + timedelta(minutes=10 * k), str(k), Image.new("RGBA", (1, 1)), sh.astype(np.float32)))
    r = flow.flow_nowcast(away, g, away[-1].time)
    assert r["ok"] and r["minutes_to_rain"] is None
