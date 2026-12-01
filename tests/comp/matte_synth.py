"""Synthetic animated mattes for inputs.matte_stability (D43): clean scenes (a soft element with
motion blur and a hair-like soft fringe moving, entering, fading, a fast move, a cut, a static
matte) and planted flicker with its truth. Numbers only; deterministic per seed. Used by the
smoke gates (small rasters) and by tests/comp/validate_flicker.py (1080p, also mattes keyed from
cleared stock plates)."""
from __future__ import annotations

import numpy as np

SCENES = ("static", "move", "enter", "fade", "fast", "cut", "sway")


def _disc(shape, cx, cy, r, soft, ss=2):
    import cv2
    h, w = shape
    big = np.zeros((h * ss, w * ss), np.uint8)
    cv2.circle(big, (int(round(cx * ss * 16)), int(round(cy * ss * 16))), int(round(r * ss * 16)),
               255, -1, lineType=cv2.LINE_8, shift=4)
    a = big.reshape(h, ss, w, ss).mean(axis=(1, 3)).astype(np.float32) / 255.0
    return cv2.GaussianBlur(a, (0, 0), soft) if soft > 0 else a


def _hair_texture(shape, rng, scale):
    """Static strand-like texture 0..1 (noise stretched along one direction)."""
    import cv2
    h, w = shape
    n = rng.normal(0, 1, (h + 64, w + 64)).astype(np.float32)
    n = cv2.GaussianBlur(n, (0, 0), sigmaX=max(0.6, 0.8 * scale), sigmaY=max(2.0, 6 * scale))
    n = (n - n.mean()) / (n.std() + 1e-6)
    return np.clip(0.5 + 0.35 * n, 0, 1)


def _shift(img, dx, dy):
    import cv2
    m = np.float32([[1, 0, dx], [0, 1, dy]])
    return cv2.warpAffine(img, m, (img.shape[1], img.shape[0]), flags=cv2.INTER_LINEAR,
                          borderMode=cv2.BORDER_CONSTANT, borderValue=0)


def element(shape, cx, cy, r, soft, hair, tex, blur_dx=0.0, blur_dy=0.0, subs=5):
    """A soft disc (core) with a hair-like soft fringe (texture inside a ring), motion blurred
    by averaging `subs` sub-frame positions over (blur_dx, blur_dy)."""
    acc = np.zeros(shape, np.float32)
    offs = np.linspace(-0.5, 0.5, subs) if subs > 1 else [0.0]
    h, w = shape
    for o in offs:
        x, y = cx + o * blur_dx, cy + o * blur_dy
        core = _disc(shape, x, y, r, soft)
        a = core
        if hair:
            ring = _disc(shape, x, y, r + hair, hair / 3) - core
            t = _shift(tex[32:32 + h, 32:32 + w], x - w / 2, y - h / 2)   # moves with it
            a = np.clip(core + np.clip(ring, 0, 1) * t, 0, 1)
        acc += a
    return acc / len(offs)


def scene(kind="move", n=24, size=(256, 256), seed=0, speed=None, hair=None):
    """Clean animated matte: [float32 [h, w]] x n and {cuts: [frame], ...}. Sizes are (w, h)."""
    rng = np.random.default_rng(seed)
    w, h = size
    shape = (h, w)
    s = w / 1920
    r = (rng.uniform(150, 230) if kind != "static" else 200) * s
    hair = (rng.uniform(14, 30) * s if hair is None else hair * s)
    soft = rng.uniform(0.6, 1.5) * max(s, 0.3)
    tex = _hair_texture((h, w), rng, s)
    sp = (rng.uniform(2, 6) if speed is None else speed) * s
    if kind == "fast":
        sp = rng.uniform(25, 40) * s
    ang = rng.uniform(0, 2 * np.pi)
    vx, vy = sp * np.cos(ang), sp * np.sin(ang)
    cx0, cy0 = w / 2 - vx * n / 2, h / 2 - vy * n / 2
    cuts = []
    if kind == "cut":
        cuts = [n // 2]
    out = []
    for i in range(n):
        cx, cy, bx, by, gain = cx0 + vx * i, cy0 + vy * i, vx, vy, 1.0
        if kind == "static":
            cx, cy, bx, by = w / 2, h / 2, 0.0, 0.0
        elif kind == "enter":            # enters from the left edge at 12 px/frame (1080p)
            v = 12 * s
            cx, cy, bx, by = -r - hair - 4 + v * i, h / 2, v, 0.0
        elif kind == "fade":             # fade in over n/3, hold, fade out over n/3
            f = i / max(1, n // 3)
            gain = float(np.clip(min(f, (n - 1 - i) / max(1, n // 3)), 0, 1))
        elif kind == "fast":             # fast and accelerating
            k = 1 + 0.04 * (i - n / 2)
            cx, cy = w / 2 + vx * (i - n / 2) * k, h / 2 + vy * (i - n / 2) * k
            bx, by = vx * (1 + 0.08 * (i - n / 2)), vy * (1 + 0.08 * (i - n / 2))
        elif kind == "cut" and i >= n // 2:
            cx, cy = w - cx, h - cy * 0.8
        elif kind == "sway":             # non-rigid: the fringe width breathes slowly
            pass
        hh = hair * (1 + 0.3 * np.sin(2 * np.pi * i / 40)) if kind == "sway" else hair
        a = element(shape, cx, cy, r, soft, hh, tex, bx, by) * gain
        out.append(a.astype(np.float32))
    return out, {"cuts": cuts, "kind": kind, "radius": r, "hair": hair}


def plant(alphas, defect, seed=0, strength=1.0, frames=None, amount=None, period=None, run=None):
    """Planted flicker on a copy: returns (alphas, truth) with truth = {frame: bool mask} (the
    whole support for global/pumping). defects:
      global  - one 1-frame whole-matte opacity dip of 5-20 % x strength (or `frames`)
      spike   - one 1-frame opacity rise (the element is first scaled to 0.75 so it can rise)
      local   - a soft disc dip (radius 4-8 % of width, depth 0.3-0.6) inside the solid core on
                1-3 consecutive frames
      soft    - alpha noise (sigma 0.05-0.2 x strength, spatially correlated ~1.5 px) on every
                frame where 0.1 < alpha < 0.9
      pumping - alpha x (1 - A (1 - cos(2 pi t / P)) / 2), P 2..6, A 6-15 % x strength (A =
                peak to peak; the sinusoid's amplitude is A / 2)
      hold    - frames f..f+run-1 (run 1-3) repeat frame f-1 exactly (a stutter: the matte
                stops following the picture; truth = the run frames)
      near_hold - as hold, plus alpha noise (sigma `amount`, default 0.005, 1.5 px correlated) and
                a 1 % opacity change on each repeat (a near-duplicate, e.g. re-rendered)
    `amount` (depth, sigma or A), `period` and `run` (local / hold frames) fix the random choices."""
    import cv2
    rng = np.random.default_rng(seed + 1000)
    a = [x.copy() for x in alphas]
    n = len(a)
    h, w = a[0].shape
    truth = {}
    info = {"defect": defect}
    if defect in ("global", "spike"):
        f = frames[0] if frames else int(rng.integers(3, n - 3))
        d = rng.uniform(0.05, 0.20) * strength if amount is None else amount
        if defect == "spike":
            a = [x * 0.75 for x in a]
            a[f] = np.clip(a[f] * (1 + d), 0, 1)
        else:
            a[f] = a[f] * (1 - d)
        truth[f] = a[f] > 0.1
        info.update(frames=[f], depth=round(float(d), 4))
    elif defect == "local":
        run = int(rng.integers(1, 4)) if run is None else run
        f0 = frames[0] if frames else int(rng.integers(3, n - 3 - run))
        f = f0
        ys, xs = np.nonzero(a[f] > 0.97)
        if not len(ys):
            raise ValueError("no solid area to plant a local flicker in")
        k = rng.integers(len(ys))
        rad = rng.uniform(0.04, 0.08) * w
        depth = rng.uniform(0.3, 0.6) * strength if amount is None else amount
        disc = np.zeros((h, w), np.float32)
        cv2.circle(disc, (int(xs[k]), int(ys[k])), int(rad), 1.0, -1)
        disc = cv2.GaussianBlur(disc, (0, 0), max(1.0, rad / 6)) * depth
        for j in range(run):
            a[f0 + j] = a[f0 + j] * (1 - disc)
            truth[f0 + j] = disc > 0.05
        info.update(frames=list(range(f0, f0 + run)), depth=round(float(depth), 3),
                    radius=round(float(rad), 1))
    elif defect == "soft":
        sig = rng.uniform(0.05, 0.2) * strength if amount is None else amount
        for f in range(n):
            nz = cv2.GaussianBlur(rng.normal(0, 1, (h, w)).astype(np.float32), (0, 0), 1.5)
            nz = nz / (nz.std() + 1e-6) * sig
            m = (a[f] > 0.1) & (a[f] < 0.9)
            a[f] = np.where(m, np.clip(a[f] + nz, 0, 1), a[f]).astype(np.float32)
            truth[f] = m
        info.update(sigma=round(float(sig), 4))
    elif defect == "pumping":
        P = int(rng.integers(2, 7)) if period is None else period
        A = rng.uniform(0.06, 0.15) * strength if amount is None else amount
        for f in range(n):
            a[f] = a[f] * (1 - A * (1 - np.cos(2 * np.pi * f / P)) / 2)
            truth[f] = a[f] > 0.1
        info.update(period=P, amplitude=round(float(A), 4))
    elif defect in ("hold", "near_hold"):
        run = int(rng.integers(1, 4)) if run is None else run
        f0 = frames[0] if frames else int(rng.integers(3, n - 3 - run))
        sig = (0.005 if amount is None else amount) if defect == "near_hold" else 0.0
        for j in range(run):
            r = a[f0 - 1].copy()
            if sig:
                nz = cv2.GaussianBlur(rng.normal(0, 1, (h, w)).astype(np.float32), (0, 0), 1.5)
                r = np.clip(r * 0.99 + np.where(r > 0.02, nz / (nz.std() + 1e-6) * sig, 0), 0, 1)
            a[f0 + j] = r.astype(np.float32)
            truth[f0 + j] = a[f0 + j] > 0.1
        info.update(frames=list(range(f0, f0 + run)), sigma=sig)
    else:
        raise ValueError(defect)
    return [x.astype(np.float32) for x in a], truth, info
