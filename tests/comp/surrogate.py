"""Surrogate comps for the D37 comp edge detectors (validation only; no media in the repo).

Cleared stock plates are decoded once into scene-linear float16 crops (cache folder given by
the caller, never the repo), then composited in scene-linear: a foreground element (a crop of
another plate) under a generated soft matte (smooth random blob, animated position, 1-4 px
soft edge, motion blur by sub-frame averaging) over a background plate, as a CORRECT
premultiplied over. Each defect is planted on top with a truth mask.

    plates = load_plates(cache_dir)                      # {name: float32 [n, h, w, 3] linear}
    comp = make_comp(plates["city"], plates["farm"], defect="double_premult", seed=1)
    comp.frames (linear RGB), comp.alpha, comp.truth (bool per frame), comp.meta

Numbers only: nothing here writes or shows pictures except `write_exr_sequence` (for the
end-to-end runs through `cmr check`). Stock locations come from CMR_COMP_STOCK and
CMR_COMP_PLATE7 (see tests/CLAUDE.md); the cache folder must be outside the repo.
"""
from __future__ import annotations

import os

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

# folders of the cleared stock (environment, never committed paths): CMR_COMP_STOCK = the
# folder with the three stock movies, CMR_COMP_PLATE7 = the plate_7 EXR folder
STOCK = Path(os.environ.get("CMR_COMP_STOCK", "stock"))
PLATE7 = Path(os.environ.get("CMR_COMP_PLATE7", "plate_7"))
# name: (source, transfer, first frame, crop x, crop y)
PLATES = {
    "farm": (STOCK / "6195935_Flowering Countryside Ranch Farmland_By_Brad_Kremer_Artlist_LOG_4K.mov",
             "slog3", 100, 960, 540),
    "city": (STOCK / "6623930_Cityscape Outdoor Daytime Dynamic_By_Pressmaster_Artlist_4K.mov",
             "bt1886", 20, 960, 700),
    "woman": (STOCK / "116292_Woman walking by a tree _By_KWB_Creative_Artlist_LOG_HD.mov",
              "slog3", 10, 960, 540),
    "plate7": (PLATE7 / "plate_7.%06d.exr", "linear", 1, 960, 540),
}
W, H = 1920, 1080
DEFECTS = ("clean", "sharpened", "double_premult", "missing_premult", "spill", "chatter",
           "holes", "hard_edge", "soft_edge", "grain")


def slog3_to_linear(x):
    """Sony S-Log3 code value (0..1) -> scene-linear reflectance (Sony S-Log3 white paper)."""
    x = np.asarray(x, np.float32)
    c = x * 1023.0
    hi = (10.0 ** ((c - 420.0) / 261.5)) * (0.18 + 0.01) - 0.01
    lo = (c - 95.0) * 0.01125 / (171.2102946929 - 95.0)
    return np.where(c >= 171.2102946929, hi, lo).astype(np.float32)


def bt1886_to_linear(x):
    return np.clip(np.asarray(x, np.float32), 0, None) ** 2.4


def load_plates(cache: str | Path, n: int = 16, names=None) -> dict:
    """{name: float32 [n, H, W, 3] scene-linear} from the cache (.npy float16), decoding the
    stock crops on first use (akcommon decode for movies, OpenImageIO for the EXR plate)."""
    cache = Path(cache)
    cache.mkdir(parents=True, exist_ok=True)
    out = {}
    for name in names or PLATES:
        p = cache / f"plate_{name}_{n}.npy"
        if not p.exists():
            np.save(p, _decode_plate(name, n).astype(np.float16))
        out[name] = np.load(p).astype(np.float32)
    return out


def _decode_plate(name, n):
    src, transfer, first, cx, cy = PLATES[name]
    if transfer == "linear":
        from cmr.analysis import read_exr
        fr = [read_exr(str(src) % (first + i), ("R", "G", "B")) for i in range(n)]
        arr = np.stack(fr)
    else:
        from akcommon.editorial import decode
        info = decode.probe(src)
        rd = decode.FrameReader(info, width=None, hwaccel="none", start=first, count=n)
        arr = np.concatenate(list(rd.batches(4)))
        arr = slog3_to_linear(arr) if transfer == "slog3" else bt1886_to_linear(arr)
    y0, x0 = cy - H // 2, cx - W // 2
    return np.ascontiguousarray(arr[:, y0:y0 + H, x0:x0 + W, :3])


# --- matte -------------------------------------------------------------------------------
def blob_polygon(rng, cx, cy, radius, k=6, wobble=0.18, phases=None, amps=None):
    """Smooth random closed shape: r(t) = R (1 + sum a_j sin(j t + p_j)), j = 2..k."""
    if amps is None:
        amps = rng.uniform(0, wobble, k - 1) / np.arange(2, k + 1) ** 0.6
        phases = rng.uniform(0, 2 * np.pi, k - 1)
    t = np.linspace(0, 2 * np.pi, 720, endpoint=False)
    r = radius * (1 + sum(a * np.sin(j * t + p) for j, a, p in zip(range(2, k + 1), amps, phases)))
    return np.stack([cx + r * np.cos(t), cy + r * np.sin(t)], 1), amps, phases


def raster_alpha(poly, soft_sigma, shape=(H, W), ss=4):
    """Anti-aliased polygon (4x supersampled fill + box down), then Gaussian softness."""
    import cv2
    h, w = shape
    big = np.zeros((h * ss, w * ss), np.uint8)
    pts = np.round(poly * ss * 16).astype(np.int32)    # 4 fractional bits (fillPoly shift=4)
    cv2.fillPoly(big, [pts], 255, lineType=cv2.LINE_8, shift=4)
    a = big.reshape(h, ss, w, ss).mean(axis=(1, 3)).astype(np.float32) / 255.0
    if soft_sigma > 0:
        a = cv2.GaussianBlur(a, (0, 0), soft_sigma)
    return a


@dataclass
class Comp:
    frames: list            # float32 [H, W, 3] scene-linear finals
    alpha: list             # float32 [H, W] the element's alpha (the "render matte")
    truth: list             # bool [H, W] per frame: where the planted defect is
    meta: dict = field(default_factory=dict)


def _shift(img, dx, dy):
    import cv2
    m = np.float32([[1, 0, dx], [0, 1, dy]])
    return cv2.warpAffine(img, m, (img.shape[1], img.shape[0]), flags=cv2.INTER_LINEAR,
                          borderMode=cv2.BORDER_REFLECT)


def make_comp(bg, fg, defect="clean", seed=0, n=None, soft_sigma=None, fg_gain=1.0,
              speed=None, strength=1.0) -> Comp:
    """One surrogate shot. bg/fg = [n, H, W, 3] linear plates. The element is the fg plate
    seen through a blob matte that moves across the frame; motion blur = 5 sub-frame samples
    over a 0.5 shutter (premultiplied colour and alpha averaged, so the clean over is exact)."""
    import cv2
    rng = np.random.default_rng(seed)
    n = n or len(bg)
    soft = rng.uniform(0.5, 1.4) if soft_sigma is None else soft_sigma
    if defect == "hard_edge":
        soft = 0.0
    if defect == "soft_edge":
        soft = 6.0 * strength
    speed = rng.uniform(2, 6) if speed is None else speed
    ang = rng.uniform(0, 2 * np.pi)
    vx, vy = speed * np.cos(ang), speed * np.sin(ang)
    R = rng.uniform(170, 260)
    cx0 = rng.uniform(W * 0.35, W * 0.65) - vx * n / 2
    cy0 = rng.uniform(H * 0.35, H * 0.65) - vy * n / 2
    _, amps, phases = blob_polygon(rng, 0, 0, R)
    hole_frames = set(rng.choice(np.arange(2, n - 2), size=3, replace=False).tolist()) \
        if defect == "holes" else set()
    frames, alphas, truths = [], [], []
    for i in range(n):
        F = fg[i % len(fg)] * fg_gain
        B = bg[i % len(bg)]
        if defect == "grain":
            F = cv2.GaussianBlur(F, (0, 0), 1.6)        # a grainless (CG-like) element
        a_acc = np.zeros((H, W), np.float32)
        p_acc = np.zeros((H, W, 3), np.float32)
        subs = (-0.25, -0.125, 0.0, 0.125, 0.25) if defect != "hard_edge" else (0.0,)
        for s in subs:
            t = i + s
            cx, cy = cx0 + vx * t, cy0 + vy * t
            a_amps = amps
            if defect == "chatter":
                jr = np.random.default_rng(seed * 1000 + i)      # same jitter for all sub-frames
                a_amps = amps + jr.normal(0, 1, len(amps)) * (1.2 * strength / R)
            poly, _, _ = blob_polygon(rng, cx, cy, R, amps=a_amps, phases=phases)
            if defect == "chatter":
                jr = np.random.default_rng(seed * 1000 + i)
                poly = poly + jr.normal(0, 0.8 * strength, 2)    # whole-edge offset too
            a = raster_alpha(poly, soft)
            Fi = _shift(F, vx * t - vx * i, vy * t - vy * i)   # element moves with its matte
            a_acc += a
            p_acc += a[..., None] * Fi
        a = a_acc / len(subs)
        P = p_acc / len(subs)                                    # premultiplied element
        truth = np.zeros((H, W), bool)
        if defect == "holes" and i in hole_frames:
            hr = np.random.default_rng(seed * 77 + i)
            ys, xs = np.nonzero(a > 0.999)
            k = hr.integers(len(ys))
            hole = np.zeros((H, W), np.float32)
            cv2.circle(hole, (int(xs[k]), int(ys[k])), int(hr.integers(12, 30)), 1.0, -1)
            hole = cv2.GaussianBlur(hole, (0, 0), 2.0) * hr.uniform(0.4, 0.7) * strength
            P = P * (1 - hole[..., None])
            a = a * (1 - hole)
            truth = hole > 0.05
        C = P + (1 - a)[..., None] * B                           # correct premultiplied over
        band = (a > 0.02) & (a < 0.98)
        if defect == "double_premult":
            C = a[..., None] * P + (1 - a)[..., None] * B
            truth = (a > 0.05) & (a < 0.95)
        elif defect == "missing_premult":
            S = np.where(a[..., None] > 1e-3, P / np.maximum(a, 1e-3)[..., None], 0)
            S = S * (a > 0.01)[..., None]                       # straight colour on its support
            C = S + (1 - a)[..., None] * B
            truth = (a > 0.01) & (a < 0.95)
        elif defect == "spill":
            w = cv2.GaussianBlur(4 * a * (1 - a), (0, 0), 1.5)
            w = np.clip(w * 1.6, 0, 1) * (a > 0.02)
            g = np.array([-0.10, 0.30, -0.10], np.float32) * strength
            C = C * (1 + w[..., None] * g)
            truth = w > 0.15
        elif defect in ("chatter", "hard_edge", "soft_edge"):
            truth = band if defect != "hard_edge" else cv2.dilate(
                ((a > 0) & (a < 1)).astype(np.uint8), np.ones((3, 3), np.uint8)) > 0
        elif defect == "grain":
            truth = (cv2.dilate(band.astype(np.uint8), np.ones((25, 25), np.uint8)) > 0) & \
                (a > 0.5)
        if defect == "sharpened":
            C = sharpen_display(C)
        frames.append(C.astype(np.float32))
        alphas.append(a.astype(np.float32))
        truths.append(truth)
    return Comp(frames, alphas, truths, {"defect": defect, "seed": seed, "soft_sigma": soft,
                                         "speed": speed, "radius": R, "fg_gain": fg_gain,
                                         "hole_frames": sorted(hole_frames)})


def sharpen_display(C, amount=0.8, sigma=1.0):
    """Unsharp mask applied in a display encoding (as a finishing sharpen would be), back to
    linear: natural overshoot AND undershoot at every edge."""
    import cv2
    d = np.clip(C, 0, None) ** (1 / 2.4)
    d = d + amount * (d - cv2.GaussianBlur(d, (0, 0), sigma))
    return np.clip(d, 0, None) ** 2.4


def write_exr_sequence(folder, name, frames, first=1001, alpha=None, half=True):
    """frames (linear RGB) -> folder/name.####.exr (OpenImageIO, zip). alpha -> its own
    sequence folder/name_matte.####.exr with one channel A."""
    import OpenImageIO as oiio
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    fmt = oiio.HALF if half else oiio.FLOAT
    for k, fr in enumerate(frames):
        _write(folder / f"{name}.{first + k:04d}.exr", fr, ("R", "G", "B"), fmt)
        if alpha is not None:
            _write(folder / f"{name}_matte.{first + k:04d}.exr", alpha[k][..., None], ("A",), fmt)


def _write(path, arr, names, fmt):
    import OpenImageIO as oiio
    h, w, c = arr.shape
    spec = oiio.ImageSpec(w, h, c, fmt)
    spec.channelnames = names
    spec.attribute("compression", "zip")
    o = oiio.ImageOutput.create(str(path))
    o.open(str(path), spec)
    o.write_image(np.ascontiguousarray(arr, np.float32))
    o.close()


if __name__ == "__main__":       # decode the plate cache: python surrogate.py CACHE_DIR
    import sys
    t = load_plates(sys.argv[1])
    for k, v in t.items():
        print(k, v.shape, "median", float(np.median(v)), "p99", float(np.percentile(v, 99)))

