"""Offline letterbox/pillarbox mattes (D36 addendum): detection, comparison with the job's
declaration (`inputs.offline.matte`), and the exclusion mask every offline comparison uses
(detected bars, declared bars, `inputs.offline.ignore_regions`). numpy + OpenCV; frames come in
as code values.

Detection: on K frames sampled over the whole offline, a pixel is "always dark" when its luma
is below `black` in every sampled frame. A row (column) is a bar row when at least
`min_dark_share` of its pixels are always dark (a burn-in inside the bar covers less of the
row); bars are runs of bar rows from the frame edge, at least `min_bar` of the frame. A frame
that is dark everywhere gives no information. The picture aspect = picture width / picture
height (square pixels assumed, as for the offlines seen so far).
"""
from __future__ import annotations

from pathlib import Path

import numpy as np

BLACK = 0.06            # code value (0..1) below which a pixel counts as dark
MIN_DARK_SHARE = 0.6    # share of a row's pixels that must be always dark
MIN_BAR = 0.01          # bars thinner than this share of the frame are ignored (edge blanking)
SAMPLE_FRAMES = 16
ASPECT_TOLERANCE = 0.02 # relative difference of the picture aspect accepted as "the same"
MARGIN = 0.01           # exclusion grows by this share of the frame height around bars (the
                        # bar edge is a strong edge the render does not have)
Y709 = np.array([0.2126, 0.7152, 0.0722], np.float32)


COMMON_ASPECTS = (1.33, 1.37, 1.5, 1.66, 1.78, 1.85, 1.9, 2.0, 2.2, 2.35, 2.39)


def nearest_common(aspect: float, tol: float = 0.01) -> float:
    """The common picture aspect within `tol` (relative) of a measured one (bars are whole
    rows, so 2.39 measures 2.38-2.41), else the measured value rounded to 2 decimals."""
    best = min(COMMON_ASPECTS, key=lambda a: abs(a - aspect))
    return best if abs(best - aspect) <= tol * best else round(aspect, 2)


def _run(flags) -> int:
    n = 0
    for f in flags:
        if not f:
            break
        n += 1
    return n


def detect(lumas, black=BLACK, min_dark_share=MIN_DARK_SHARE, min_bar=MIN_BAR) -> dict:
    """lumas [K, h, w] code values 0..1 -> {top, bottom, left, right (fractions), aspect
    (picture), frame_aspect, bars (bool), reason}."""
    lumas = np.asarray(lumas, np.float32)
    k, h, w = lumas.shape
    dark = np.all(lumas < black, axis=0)
    rows, cols = dark.mean(axis=1) >= min_dark_share, dark.mean(axis=0) >= min_dark_share
    t, b = _run(rows), _run(rows[::-1])
    l, r = _run(cols), _run(cols[::-1])
    out = {"frame_aspect": round(w / h, 4), "frames": int(k), "size": [int(w), int(h)]}
    if t + b >= h or l + r >= w:
        out.update(top=0.0, bottom=0.0, left=0.0, right=0.0, aspect=round(w / h, 4), bars=False,
                   reason="the sampled frames are dark everywhere: no matte can be told")
        return out
    fr = {"top": t / h, "bottom": b / h, "left": l / w, "right": r / w}
    fr = {k_: (v if v >= min_bar else 0.0) for k_, v in fr.items()}
    pw, ph = w * (1 - fr["left"] - fr["right"]), h * (1 - fr["top"] - fr["bottom"])
    out.update({k_: round(v, 4) for k_, v in fr.items()})
    out["aspect"] = round(pw / ph, 3)
    out["bars"] = any(v > 0 for v in fr.values())
    return out


def declared_bars(declared, frame_aspect: float) -> dict | None:
    """Bar fractions implied by a declaration {aspect} (centred; letterbox when the picture is
    wider than the frame, pillarbox when narrower); None for `none` / no declaration."""
    if not isinstance(declared, dict):
        return None
    a = float(declared["aspect"])
    if a >= frame_aspect:
        v = (1.0 - frame_aspect / a) / 2.0
        return {"top": v, "bottom": v, "left": 0.0, "right": 0.0}
    v = (1.0 - a / frame_aspect) / 2.0
    return {"top": 0.0, "bottom": 0.0, "left": v, "right": v}


def compare(det: dict, declared, tolerance=ASPECT_TOLERANCE) -> tuple[str, str]:
    """('ok' | 'mismatch' | 'undeclared' | 'unknown', message) for a detection vs the
    declaration (None = not declared, "none", or {aspect})."""
    fa = det["frame_aspect"]
    what = (f"a {det['aspect']:.2f} picture in {_kind(det)} (bars top {det['top'] * 100:.1f} %, "
            f"bottom {det['bottom'] * 100:.1f} %, left {det['left'] * 100:.1f} %, right "
            f"{det['right'] * 100:.1f} %)" if det["bars"] else
            f"no matte (picture fills the {fa:.2f} frame)")
    if det.get("reason"):
        return "unknown", f"offline matte not measurable: {det['reason']}"
    if declared is None:
        hint = (f"add inputs.offline.matte: {{aspect: {nearest_common(det['aspect'])}}}" if det["bars"]
                else "add inputs.offline.matte: none")
        return "undeclared", f"offline matte not declared; detected {what}: {hint}"
    if declared == "none":
        if det["bars"]:
            return "mismatch", f"offline matte declared none but detected {what}"
        return "ok", f"offline has no matte, as declared ({what})"
    want = float(declared["aspect"])
    if not det["bars"]:
        return "mismatch", f"offline matte declared {want:.2f} but the bars are missing: {what}"
    if abs(det["aspect"] - want) > tolerance * want:
        return "mismatch", f"offline matte declared {want:.2f} but detected {what}"
    return "ok", f"offline matte {want:.2f} as declared: {what}"


def _kind(det) -> str:
    lb = det["top"] > 0 or det["bottom"] > 0
    pb = det["left"] > 0 or det["right"] > 0
    return "a letterbox and pillarbox" if lb and pb else "a letterbox" if lb else "a pillarbox"


def exclusion_mask(size, det: dict | None, declared=None, ignore_regions=None,
                   margin=MARGIN) -> np.ndarray:
    """bool [h, w] (True = leave out) at `size` (w, h): detected bars, declared bars and the
    ignore regions (frame fractions {x0, y0, x1, y1}), bars grown by `margin` x h."""
    w, h = size
    m = np.zeros((h, w), bool)
    fa = w / h
    grow = int(np.ceil(margin * h))
    for bars in (det if det and det.get("bars") else None, declared_bars(declared, fa)):
        if not bars:
            continue
        t, b = int(np.ceil(bars["top"] * h)), int(np.ceil(bars["bottom"] * h))
        l, r = int(np.ceil(bars["left"] * w)), int(np.ceil(bars["right"] * w))
        if t:
            m[:t + grow] = True
        if b:
            m[max(0, h - b - grow):] = True
        if l:
            m[:, :l + grow] = True
        if r:
            m[:, max(0, w - r - grow):] = True
    for reg in ignore_regions or []:
        x0, y0 = int(reg["x0"] * w), int(reg["y0"] * h)
        x1, y1 = int(np.ceil(reg["x1"] * w)), int(np.ceil(reg["y1"] * h))
        m[y0:y1, x0:x1] = True
    return m


# --- reading the offline ----------------------------------------------------------------------
def sample_lumas(off: dict, width: int, k=SAMPLE_FRAMES, ffmpeg="ffmpeg", ffprobe="ffprobe"):
    """[K, h, w] luma code values of K frames evenly over the offline (`inputs.offline`):
    image sequences read frame by frame (OpenCV; EXR through OpenImageIO, clipped 0..1),
    movies through akcommon decode."""
    if off.get("sequence"):
        from ...sequence import IMAGE_EXTS, open_sequence
        seq = open_sequence(off["file"], read_headers=False, exts=IMAGE_EXTS)
        nums = list(seq.frames)
        pick = [nums[round(i * (len(nums) - 1) / max(1, k - 1))] for i in range(min(k, len(nums)))]
        out = []
        for n in sorted(set(pick)):
            out.append(_shrink_luma(_read_image(seq.path(n)), width))
        return np.stack(out)
    from akcommon.editorial import decode
    info = decode.probe(off["file"], ffprobe=ffprobe)
    n = info.nb_frames or 0
    starts = sorted({round(i * (n - 1) / max(1, k - 1)) for i in range(min(k, n))}) if n else [0]
    out = []
    for s in starts:
        r = decode.FrameReader(info, width=width, hwaccel="none", start=s or None, count=1,
                               ffmpeg=ffmpeg)
        b = next(iter(r.batches(1)), None)
        if b is not None and len(b):
            out.append(b[0] @ Y709)
    if not out:
        raise RuntimeError("no offline frame decoded")
    return np.stack(out).astype(np.float32)


def _read_image(path: Path):
    import cv2
    if Path(path).suffix.lower() == ".exr":
        from ...analysis import read_exr
        return np.clip(read_exr(path, ("R", "G", "B")), 0.0, 1.0)
    a = cv2.imread(str(path), cv2.IMREAD_UNCHANGED | cv2.IMREAD_ANYDEPTH)
    if a is None:
        raise OSError(f"cannot read {Path(path).name}")
    scale = 65535.0 if a.dtype == np.uint16 else 255.0
    a = a.astype(np.float32) / scale
    if a.ndim == 2:
        return np.repeat(a[..., None], 3, axis=-1)
    return a[..., 2::-1][..., :3] if a.shape[-1] >= 3 else np.repeat(a[..., :1], 3, axis=-1)


def _shrink_luma(rgb, width):
    import cv2
    h, w = rgb.shape[:2]
    if width and w > width:
        rgb = cv2.resize(rgb, (width, max(2, int(round(h * width / w / 2)) * 2)),
                         interpolation=cv2.INTER_AREA)
    return (rgb[..., :3] @ Y709).astype(np.float32)


_CACHE: dict = {}


def detect_offline(off: dict, width: int, ffmpeg="ffmpeg", ffprobe="ffprobe", **kw) -> dict:
    """detect() on the job offline, cached per run (file, width): offline.matte, offline.colour
    and offline.content share one detection."""
    import os
    f = off["file"]
    key = (f, os.stat(f).st_mtime_ns if os.path.exists(f) else None, width,
           tuple(sorted(kw.items())))
    if key not in _CACHE:
        _CACHE.clear()
        _CACHE[key] = detect(sample_lumas(off, width, ffmpeg=ffmpeg, ffprobe=ffprobe), **kw)
    return _CACHE[key]
