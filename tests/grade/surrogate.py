"""Surrogate for grade.flicker: reference = cleared stock clip frames (display RGB 0..1),
render = reference through a smooth nonlinear grade with a slow animation, plus planted local
flicker (soft blob, luma key, pumping, global jump) and controls (clean, a light flickering in
BOTH, a cut). Deterministic. Array level (no encode) unless written with write_movie()."""
from __future__ import annotations

import os
from pathlib import Path

import numpy as np

STOCK = Path(os.environ.get("CMR_COMP_STOCK", "")).expanduser()     # cleared stock clips (local)
CLIPS = {"walk": "116292_*", "cars": "123090_*", "city": "166036_*"}


def clip_frames(name, n=24, width=640, start=48, pan=0):
    from akcommon.editorial import decode
    path = next(STOCK.glob(CLIPS[name]))
    info = decode.probe(path)
    rd = decode.FrameReader(info, width=width + pan * n, hwaccel="none", start=start, count=n)
    fr = [f for b in rd.batches(8) for f in b]
    out = np.stack(fr[:n]).astype(np.float32)
    if pan:                             # fast synthetic camera pan: pan px per frame
        h = int(round(out.shape[1] * width / out.shape[2] / 2)) * 2
        out = np.stack([out[i, :h, i * pan:i * pan + width] for i in range(n)])
    if name in ("walk", "city"):        # LOG clips: a simple display-ish contrast so the
        out = np.clip((out - 0.1) / 0.6, 0, 1) ** 1.3   # reference is not flat
    return out


def grade(ref, t, n, strong=True, soft=False):
    """Base grade, gain animates slowly (+8 % over the clip). strong: S-curve contrast,
    saturation +80 %, hue rotation 20 deg, a constant soft window (+15 % warm) and a constant
    luma-key secondary (highlights cooler, shadows lifted): stays the same every frame."""
    g = 1.0 + 0.08 * t / max(n - 1, 1)
    x = np.clip(ref, 0, 1)
    if not strong:
        x = x ** 0.9 * np.array([1.04, 1.0, 0.93], np.float32) * g
        return np.clip(x, 0, 1).astype(np.float32)
    h, w = x.shape[:2]
    y = (x @ np.array([0.2126, 0.7152, 0.0722], np.float32))[..., None]
    c = x - y
    a = np.deg2rad(20)                   # rotate chroma about the grey axis (Rodrigues)
    k = np.ones(3, np.float32) / np.sqrt(3)
    c = c * np.cos(a) + np.cross(k, c) * np.sin(a) + k * (c @ k)[..., None] * (1 - np.cos(a))
    x = y + 1.8 * c
    x = 1 / (1 + np.exp(-6 * (np.clip(x, -0.2, 1.2) - 0.5)))         # S-curve
    x = (x - 0.0474) / (0.9526 - 0.0474)
    win = blob(h, w, 0.3, 0.6, 0.15)[..., None]                       # constant window
    x = x * (1 + win * np.array([0.15, 0.05, -0.08], np.float32))
    key = np.clip((y - 0.6) / 0.2, 0, 1)                             # constant luma secondary
    if soft:                    # the key's matte softened in space (blur 4 px): not per pixel
        import cv2
        key = cv2.GaussianBlur(key, (0, 0), 4)[..., None]
        hk = np.clip((x @ np.array([0.0, -0.5, 1.0], np.float32)) * 4, 0, 1)   # a hue key
        x = x * (1 + cv2.GaussianBlur(hk.astype(np.float32), (0, 0), 4)[..., None] *
                 np.array([0.12, -0.04, -0.1], np.float32))
    x = x * (1 + key * np.array([-0.06, 0, 0.08], np.float32)) + 0.03 * (1 - y)
    return np.clip(x * g, 0, 1).astype(np.float32)


def blob(h, w, cx, cy, r):
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    d = np.sqrt((xx - cx * w) ** 2 + (yy - cy * h) ** 2) / (r * w)
    return np.clip(1.5 - d, 0, 1).astype(np.float32) ** 2       # soft edge


def luma_key(fr, lo=0.35, hi=0.55):
    y = fr @ np.array([0.2126, 0.7152, 0.0722], np.float32)
    return np.clip((y - lo) / (hi - lo), 0, 1).astype(np.float32)


def add_mover(ref, speeds=None, seed=3):
    """Blur control (v3): a textured disc crossing the frame FAST with an accelerating, then
    decelerating speed (a hair flip / fast hand), motion-blurred by averaging 8 sub-frame
    positions. -> new reference [n, h, w, 3]. Grade it with make(..., soft=True): a spatially
    softened key (grade(..., soft=True)), so the render is not a per-pixel function of the
    reference around the blurred mover (the real-file false-positive mechanism)."""
    import cv2
    n, h, w = ref.shape[:3]
    rng = np.random.default_rng(seed)
    r = int(0.09 * w)
    tex = cv2.GaussianBlur(rng.random((2 * r, 2 * r, 3)).astype(np.float32), (0, 0), 2)
    tex = 0.25 + 0.6 * (tex - tex.min()) / (tex.max() - tex.min())
    tex[..., 0] *= 1.2
    yy, xx = np.mgrid[0:2 * r, 0:2 * r]
    disc = ((yy - r) ** 2 + (xx - r) ** 2 <= r * r).astype(np.float32)
    if speeds is None:      # px/frame at 640 px: 6 .. 40 .. 6 (up to 6 % of the width)
        speeds = 6 + 34 * np.sin(np.pi * np.arange(n) / (n - 1))
    pos = np.concatenate([[0.0], np.cumsum(speeds)[:-1]]) + 0.1 * w
    pos = pos % (w - 2 * r)
    out = ref.copy()
    cy = int(0.45 * h) - r
    for i in range(n):
        acc = np.zeros((h, w, 3), np.float32)
        a = np.zeros((h, w, 1), np.float32)
        for s in np.linspace(-0.5, 0.5, 8):
            x = int(round(pos[i] + s * speeds[i]))
            x = min(max(x, 0), w - 2 * r)
            acc[cy:cy + 2 * r, x:x + 2 * r] += tex * disc[..., None]
            a[cy:cy + 2 * r, x:x + 2 * r, 0] += disc
        a /= 8
        acc /= 8
        out[i] = acc + ref[i] * (1 - a)
    return out.astype(np.float32)


def make(ref, kind="clean", amp=0.04, run=1, at=10, light_ref=False, period=6, strong=True,
         soft=False):
    """-> (render, reference, truth {frame: mask or None})"""
    n, h, w = ref.shape[:3]
    ref = ref.copy()
    truth = {}
    if light_ref:                               # a practical flickering in the SOURCE
        m = blob(h, w, 0.25, 0.3, 0.08)
        for i in range(n):
            ref[i] = np.clip(ref[i] * (1 + 0.25 * m[..., None] * ((i * 7) % 3 == 0)), 0, 1)
    ren = np.stack([grade(ref[i], i, n, strong, soft) for i in range(n)])
    M = blob(h, w, 0.65, 0.45, 0.07)
    for i in range(n):
        f = 0.0
        if kind in ("blob", "key", "global") and at <= i < at + run:
            f = amp
        elif kind == "pump":
            f = amp * 0.5 * (1 + np.sin(2 * np.pi * i / period))
        if not f:
            continue
        mask = {"blob": M, "pump": M, "key": luma_key(ren[i]) * blob(h, w, 0.5, 0.5, 0.25),
                "global": np.ones((h, w), np.float32)}[kind]
        ren[i] = np.clip(ren[i] * (1 + f * mask[..., None]), 0, 1)
        truth[i] = mask > 0.2
    return ren, ref, truth


def detect(ren, ref, cfg=None, cuts=()):
    """Array-level run of the check's core: (local regions, global events)."""
    from cmr.checks.grade import core
    cfg = cfg or core.GradeCfg()
    segs, cur = [], []
    for i in range(len(ren)):
        if cur and i in cuts:
            segs.append(cur)
            cur = []
        cur.append(i)
    segs.append(cur)
    regs, glob = [], []
    for s in segs:
        res = core.segment_residuals(s, lambda i: (ren[i], ref[i]), cfg)
        out = core.analyse_segment(s, res, cfg)
        for f, k, e, ch in out["local"]:
            regs += core.regions(f, k, e, ch, cfg, 1.0, 1.0)
        glob += out["global"]
    return regs, glob


def write_movie(path, frames, fps="24000/1001", codec="prores_ks", profile="1"):
    """frames float RGB 0..1 -> ProRes (LT = profile 1) 10-bit 4:2:2, tagged bt709."""
    import subprocess
    n, h, w = frames.shape[:3]
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb48le", "-s", f"{w}x{h}",
           "-r", fps, "-i", "-", "-c:v", codec, "-profile:v", profile, "-pix_fmt", "yuv422p10le",
           "-vf", "scale=out_color_matrix=bt709:out_range=tv",
           "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", str(path)]
    data = (np.clip(frames, 0, 1) * 65535 + 0.5).astype("<u2").tobytes()
    subprocess.run(cmd, input=data, check=True)
