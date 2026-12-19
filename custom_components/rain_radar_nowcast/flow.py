"""Experimental optical-flow nowcast (runs in shadow next to the main model).

Dense optical flow (Farnebäck, pure numpy/scipy) between the last two radar
frames. The location is traced *backward* along the flow: the rain that will be
over it in L minutes is the rain that is now L minutes upstream. At each lead we
look at a Gaussian-smoothed "wet" field around that upstream point, and drop
cells that shrank since the previous frame (Lagrangian decay check).

Tuned offline on two rain seasons of radar history (tune on one season, check
on another) to keep false alarms low. It only reports; it does not drive the
binary sensors yet.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import numpy as np
from scipy import ndimage

WET_DBZ = 20.0
STRONG_DBZ = 35.0
LEADS = tuple(range(10, 121, 10))
FLOW_SMOOTH_PX = 8
MAX_SPEED_KMH = 200.0
# rule for "any rain": smoothed wet fraction (sigma 8 px) >= 0.25, no decay below 80 %
RAIN_RULE = {"sigma": 8, "thr": 0.25, "decay": 0.8}
# rule for "strong rain": sigma 6 px, >= 0.4, no decay below 50 %, and >= 35 dBZ at the source
STRONG_RULE = {"sigma": 6, "thr": 0.4, "decay": 0.5}


# --------------------------------------------------------------------------- Farnebäck (port of the OpenCV algorithm)
def _poly_kernels(n: int, sigma: float) -> tuple[list[np.ndarray], np.ndarray]:
    x = np.arange(-n, n + 1, dtype=np.float64)
    g = np.exp(-(x**2) / (2 * sigma**2))
    g /= g.sum()
    yy, xx = np.meshgrid(x, x, indexing="ij")
    g2 = np.outer(g, g)
    basis = [np.ones_like(xx), xx, yy, xx * xx, yy * yy, xx * yy]
    gram = np.array([[np.sum(g2 * bi * bj) for bj in basis] for bi in basis])
    return [g2 * b for b in basis], np.linalg.inv(gram)


def _poly_exp(img: np.ndarray, n: int = 7, sigma: float = 1.5) -> np.ndarray:
    ks, ginv = _poly_kernels(n, sigma)
    m = np.stack([ndimage.correlate(img, k, mode="nearest") for k in ks])
    return np.tensordot(ginv, m, axes=1)


def _update(p0: np.ndarray, p1: np.ndarray, flow: np.ndarray, win: int) -> np.ndarray:
    h, w = flow.shape[:2]
    yy, xx = np.mgrid[:h, :w].astype(np.float64)
    cy, cx = yy + flow[..., 1], xx + flow[..., 0]
    p1w = np.stack([ndimage.map_coordinates(p1[i], [cy, cx], order=1, mode="nearest") for i in range(6)])
    a11 = (p0[3] + p1w[3]) / 2
    a22 = (p0[4] + p1w[4]) / 2
    a12 = (p0[5] + p1w[5]) / 4
    db1 = -0.5 * (p1w[1] - p0[1]) + a11 * flow[..., 0] + a12 * flow[..., 1]
    db2 = -0.5 * (p1w[2] - p0[2]) + a12 * flow[..., 0] + a22 * flow[..., 1]
    g11 = a11 * a11 + a12 * a12
    g12 = a12 * (a11 + a22)
    g22 = a12 * a12 + a22 * a22
    h1 = a11 * db1 + a12 * db2
    h2 = a12 * db1 + a22 * db2

    def box(z: np.ndarray) -> np.ndarray:
        return ndimage.uniform_filter(z, win, mode="nearest")

    g11, g12, g22, h1, h2 = box(g11), box(g12), box(g22), box(h1), box(h2)
    det = g11 * g22 - g12 * g12
    det = np.where(np.abs(det) < 1e-12, 1e-12, det)
    out = np.empty_like(flow)
    out[..., 0] = (g22 * h1 - g12 * h2) / det
    out[..., 1] = (g11 * h2 - g12 * h1) / det
    return out


def farneback(prev: np.ndarray, nxt: np.ndarray, levels: int = 3, scale: float = 0.5, win: int = 25, iters: int = 3) -> np.ndarray:
    """Flow (h, w, 2) in pixels from ``prev`` to ``nxt`` (OpenCV convention)."""
    pyr = [(prev.astype(np.float64), nxt.astype(np.float64))]
    for _ in range(levels - 1):
        a, b = pyr[-1]
        pyr.append(
            (
                ndimage.zoom(ndimage.gaussian_filter(a, 1.0), scale, order=1),
                ndimage.zoom(ndimage.gaussian_filter(b, 1.0), scale, order=1),
            )
        )
    flow: np.ndarray | None = None
    for a, b in reversed(pyr):
        h, w = a.shape
        if flow is None:
            flow = np.zeros((h, w, 2))
        else:
            fh, fw = flow.shape[:2]
            flow = np.stack([ndimage.zoom(flow[..., k], (h / fh, w / fw), order=1) for k in range(2)], -1) / scale
        p0, p1 = _poly_exp(a), _poly_exp(b)
        for _ in range(iters):
            flow = _update(p0, p1, flow, win)
    assert flow is not None
    return flow


# --------------------------------------------------------------------------- nowcast
def _mean3(field: np.ndarray, x: float, y: float) -> float:
    n = field.shape[0]
    ix, iy = int(round(x)), int(round(y))
    if not (1 <= ix < n - 1 and 1 <= iy < n - 1):
        return 0.0
    return float(field[iy - 1 : iy + 2, ix - 1 : ix + 2].mean())


def _max_near(dbz: np.ndarray, x: float, y: float, r: int = 4) -> float | None:
    n = dbz.shape[0]
    ix, iy = int(round(x)), int(round(y))
    if not (r <= ix < n - r and r <= iy < n - r):
        return None
    yy, xx = np.mgrid[-r : r + 1, -r : r + 1]
    return float(dbz[iy - r : iy + r + 1, ix - r : ix + r + 1][np.hypot(xx, yy) <= r].max())


def features(prev: np.ndarray, cur: np.ndarray, minutes: float, hx: float, hy: float, km_per_px: float) -> dict[str, list] | None:
    """Per-lead features at the upstream point; None when the flow is unusable."""
    n = cur.shape[0]
    wet = (cur >= WET_DBZ).astype(np.float32)
    if not wet.any():
        return {"dry": []}

    def to8(d: np.ndarray) -> np.ndarray:
        return np.clip((d - 10) * 4, 0, 255).astype(np.uint8)

    f = farneback(to8(prev), to8(cur)).astype(np.float32)
    f = np.stack([ndimage.gaussian_filter(f[..., c], FLOW_SMOOTH_PX) for c in (0, 1)], -1) / minutes
    if np.hypot(f[..., 0], f[..., 1]).max() * km_per_px * 60 >= MAX_SPEED_KMH:
        return None
    smooth = {s: ndimage.gaussian_filter(wet, s, mode="constant") for s in (6, 8)}
    smooth_prev = ndimage.gaussian_filter((prev >= WET_DBZ).astype(np.float32), 6, mode="constant")

    def vec(x: float, y: float) -> np.ndarray:
        return f[int(min(max(round(y), 0), n - 1)), int(min(max(round(x), 0), n - 1))]

    out: dict[str, list] = {"p6": [], "p8": [], "pp6": [], "mx": []}
    x, y, last = hx, hy, 0
    for lead in LEADS:
        for _ in range(lead - last):
            u, v = vec(x, y)
            x -= u
            y -= v
        last = lead
        xp, yp = x, y
        for _ in range(int(round(minutes))):
            u, v = vec(xp, yp)
            xp -= u
            yp -= v
        out["p6"].append(_mean3(smooth[6], x, y))
        out["p8"].append(_mean3(smooth[8], x, y))
        out["pp6"].append(_mean3(smooth_prev, xp, yp))
        out["mx"].append(_max_near(cur, x, y))
    return out


def _rule(feat: dict[str, list], i: int, sigma: int, thr: float, decay: float) -> bool:
    if feat[f"p{sigma}"][i] < thr:
        return False
    if feat["pp6"][i] > 0.05 and feat["p6"][i] < decay * feat["pp6"][i]:
        return False
    return True


def flow_nowcast(frames: list[Any], grid: Any, now: datetime) -> dict[str, Any]:
    """Minutes until rain / strong rain from the experimental model (None = not expected in 2 h)."""
    result: dict[str, Any] = {"ok": False, "minutes_to_rain": None, "minutes_to_strong": None, "strong_dbz": None}
    if len(frames) < 2:
        return result
    cur_f = frames[-1]
    prev_f = None
    for f in reversed(frames[:-1]):
        age = (cur_f.time - f.time).total_seconds() / 60
        if 8 <= age <= 25:
            prev_f = f
            break
    if prev_f is None:
        return result
    minutes = (cur_f.time - prev_f.time).total_seconds() / 60
    cur = np.asarray(cur_f.dbz, dtype=np.float32)
    feat = features(np.asarray(prev_f.dbz, dtype=np.float32), cur, minutes, grid.hx, grid.hy, grid.km_per_px)
    result["frame_time"] = cur_f.time.isoformat()
    if feat is None:
        return result
    result["ok"] = True
    if "dry" in feat:
        return result
    age = max((now - cur_f.time).total_seconds() / 60, 0.0)
    for i, lead in enumerate(LEADS):
        eta = max(round(lead - age), 0)
        if result["minutes_to_rain"] is None and _rule(feat, i, **RAIN_RULE):
            result["minutes_to_rain"] = eta
        mx = feat["mx"][i]
        if result["minutes_to_strong"] is None and mx is not None and mx >= STRONG_DBZ and _rule(feat, i, **STRONG_RULE):
            result["minutes_to_strong"] = eta
            result["strong_dbz"] = round(mx, 1)
    return result
