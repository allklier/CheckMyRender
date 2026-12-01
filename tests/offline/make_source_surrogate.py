"""Surrogate media for source.colour (D41), offline.content (D42) and offline.matte (D36
addendum): two source plates, split-screen and plain renders with planted defects, and display
offlines with a letterbox matte and a burn-in, all from cleared stock clips.

    python tests/offline/make_source_surrogate.py OUTDIR --farm CLIP --city CLIP
        --other CLIP [--width 1920] [--frames 48] [--offline-width 1280] [--variants ...]
        [--offlines ...]

`--farm`: an S-Log3/S-Gamut3.Cine clip (>= 200 frames from frame 20); `--city`: a display
Rec.709 clip (>= 130 frames); `--other`: any log clip of other content (>= 50 frames; decoded
as S-Log3, only its structure matters) for the wrong-take variants. Clips are given by path; nothing about them is stored here.
Refuses to write inside a repo checkout. Needs numpy, OpenCV, OpenImageIO, akcommon.

Writes (all scene-linear S-Gamut3.Cine EXR, half, ZIP; picture frames 1001..1000+N):
  plates/A/plateA.####.exr       take A (farm clip)
  plates/B/plateB.####.exr       take B (city clip, display Rec.709 -> inverse tone map)
  plates/A2, plates/B2           the same clips later (similar view: "other time" variants)
  plates/C                       another clip ("wrong take" variants)
  final_<variant>/SH.####.exr    1000 = slate (black), 1001.. picture
  ref/<offline>/SH_ref####.jpg   display BT.1886 JPEG offlines, numbered 1001.. = render 1009..
                                 (8-frame handles, offset +8)
  manifest.yaml
Split renders: left = A, right = B, soft seam (4 % of the width) at the centre, plus a CG element
(synthetic stripes) no plate explains. Offlines: built from a clean render (or from plate A
alone: the editor's temp without the split), +15 % saturation, x1.2, slight warm balance,
Reinhard tone map, BT.1886, 2.39 letterbox (or 1.85 / none) with a frame-number burn-in in the
bottom bar.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from cmr.checks.offline import colourspace as cs  # noqa: E402
from make_surrogate import decode, write_exr  # noqa: E402

FIRST = 1001
HANDLES = 8
FARM0, FARM_OTHER = 20, 150      # first frame of take A and of the other take A2
CITY0, CITY_OTHER = 10, 70
SEAM = 0.04
CG_BOX = (0.06, 0.15, 0.22, 0.35)          # x0, y0, x1, y1 (fractions)
SPLIT_MISSING = (0.60, 0.30, 0.85, 0.70)   # element blurred away on B's side (10 % of the frame)
# elements blurred away on the plain shot (farm: post at x ~0.12-0.24, grass from y ~0.55)
PLAIN_MISSING = {"plain_missing_small": (0.11, 0.28, 0.25, 0.87),   # the post, 8 % of the frame
                 "plain_missing": (0.05, 0.45, 0.45, 0.87),         # 17 %
                 "plain_missing_big": (0.00, 0.40, 0.75, 0.87)}     # 35 %
SPLIT_VARIANTS = ("split_clean", "split_b_acescg", "split_b_ap0", "split_b_logaslin",
                  "split_b_grade", "split_b_bigshift", "split_b_shifted", "split_othertime",
                  "split_wrongtake", "split_missing", "split_clean_grain", "split_b_acescg_grain")
PLAIN_VARIANTS = ("plain_clean", *PLAIN_MISSING, "plain_othertime", "plain_wrongtake")
OFFLINES = {"split_239": ("split_clean", 2.39), "split_185": ("split_clean", 1.85),
            "split_none": ("split_clean", None), "split_takeA": ("plateA", 2.39),
            "plain_239": ("plain_clean", 2.39)}
SG3C_Y = cs.npm("sgamut3cine")[1]


def plate_farm(clip, start, n, width, ff, fp):
    return cs.to_linear(decode(clip, start, n, width, ff, fp), "slog3").astype(np.float32)


def plate_city(clip, start, n, width, ff, fp):
    lin = cs.untone(cs.to_linear(decode(clip, start, n, width, ff, fp), "bt1886"))
    return (lin @ cs.rgb_to_rgb("bt709", "sgamut3cine").T).astype(np.float32)


def fit_to(arr, h, w):
    """Frames [n, h', w', 3] -> [n, h, w, 3] (centre crop to the aspect, then area resize)."""
    import cv2
    n, ih, iw = arr.shape[:3]
    if iw / ih > w / h:
        cw = int(round(ih * w / h))
        arr = arr[:, :, (iw - cw) // 2:(iw - cw) // 2 + cw]
    else:
        ch = int(round(iw * h / w))
        arr = arr[:, (ih - ch) // 2:(ih - ch) // 2 + ch]
    return np.stack([cv2.resize(f, (w, h), interpolation=cv2.INTER_AREA) for f in arr])


def seam(w):
    x = (np.arange(w) + 0.5) / w
    t = np.clip((x - 0.5) / SEAM + 0.5, 0.0, 1.0)
    return (t * t * (3 - 2 * t)).astype(np.float32)[None, :, None]


def cg(frame, k):
    """A CG element no plate explains: moving diagonal stripes in two saturated colours."""
    h, w = frame.shape[:2]
    x0, y0, x1, y1 = (int(CG_BOX[0] * w), int(CG_BOX[1] * h), int(CG_BOX[2] * w), int(CG_BOX[3] * h))
    yy, xx = np.mgrid[y0:y1, x0:x1]
    s = (np.sin((xx + yy + 3 * k) / 7.0) > 0)[..., None]
    out = frame.copy()
    out[y0:y1, x0:x1] = np.where(s, [0.6, 0.12, 0.05], [0.05, 0.25, 0.5]).astype(np.float32)
    return out


def blur_region(frame, box):
    import cv2
    h, w = frame.shape[:2]
    x0, y0, x1, y1 = int(box[0] * w), int(box[1] * h), int(box[2] * w), int(box[3] * h)
    out = frame.copy()
    big = cv2.GaussianBlur(frame, (0, 0), 0.03 * w)
    out[y0:y1, x0:x1] = big[y0:y1, x0:x1]
    return out


def sat(lin, s):
    y = (lin @ SG3C_Y)[..., None]
    return (y + s * (lin - y)).astype(np.float32)


def b_variant(v, b, k):
    import cv2
    if v == "split_b_acescg":       # B read as ACEScg: converted AP1 -> S-Gamut3.Cine
        return (b @ cs.rgb_to_rgb("ap1", "sgamut3cine").T).astype(np.float32)
    if v == "split_b_ap0":          # B read as ACES2065-1
        return (b @ cs.rgb_to_rgb("ap0", "sgamut3cine").T).astype(np.float32)
    if v == "split_b_logaslin":     # B's S-Log3 code values used as linear
        return cs.from_linear(np.maximum(b, 0), "slog3").astype(np.float32)
    if v == "split_b_grade":        # moderate plate grade: +0.25 stop, R +4 %, B -3 %, sat +8 %
        return sat(b * np.array([1.04, 1.0, 0.97], np.float32) * 2 ** 0.25, 1.08)
    if v == "split_b_bigshift":     # large unnamed shift: +1.3 stops, R +20 %, B -15 %
        return (b * np.array([1.2, 1.0, 0.85], np.float32) * 2 ** 1.3).astype(np.float32)
    if v == "split_b_shifted":      # plate repositioned in the comp: x1.05, +40/+24 px (HD)
        h, w = b.shape[:2]
        A = cv2.getRotationMatrix2D((w / 2, h / 2), 0.0, 1.05)
        A[:, 2] += (40 * w / 1920, 24 * w / 1920)
        return cv2.warpAffine(b, A, (w, h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)
    return b


def render(v, k, A, B, A2, B2, Cc):
    if v.startswith("plain"):
        if v == "plain_othertime":
            return A2[k]
        if v == "plain_wrongtake":
            return Cc[k]
        return blur_region(A[k], PLAIN_MISSING[v]) if v in PLAIN_MISSING else A[k]
    grain = v.endswith("_grain")
    v = v[:-len("_grain")] if grain else v
    b = B2[k] if v == "split_othertime" else Cc[k] if v == "split_wrongtake" else b_variant(v, B[k], k)
    w = seam(A.shape[2])
    out = cg(A[k] * (1 - w) + b * w, k)
    if v == "split_missing":
        out = blur_region(out, SPLIT_MISSING)
    if grain:                     # re-grained comp: 4 % multiplicative grain, 1 px correlated
        import cv2
        g = np.random.default_rng(1000 + k).normal(0, 1, out.shape).astype(np.float32)
        g = cv2.GaussianBlur(g, (0, 0), 0.7)
        out = out * (1 + 0.04 * g / max(float(g.std()), 1e-6))
    return out.astype(np.float32)


def offline_frame(lin, ow, oh, aspect, label):
    """Display offline frame (uint8 BGR) from a scene-linear S-Gamut3.Cine picture."""
    import cv2
    x = lin @ cs.rgb_to_rgb("sgamut3cine", "bt709").T
    y = (x @ np.array([0.2126, 0.7152, 0.0722]))[..., None]
    x = (y + 1.15 * (x - y)) * 1.2 * np.array([1.03, 1.0, 0.97])
    code = np.clip(cs.from_linear(cs.tone(x), "bt1886"), 0, 1).astype(np.float32)
    code = cv2.resize(code, (ow, oh), interpolation=cv2.INTER_AREA)
    img = (code[..., ::-1] * 255 + 0.5).astype(np.uint8)
    bar = 0
    if aspect:
        bar = int(round((1 - (ow / oh) / aspect) / 2 * oh)) if aspect > ow / oh else 0
        img[:bar] = 0
        img[oh - bar:] = 0
    fs = oh / 1080 * 1.1
    by = oh - bar // 2 + int(10 * fs) if bar else oh - int(30 * fs)
    cv2.putText(img, label, (int(0.36 * ow), by), cv2.FONT_HERSHEY_SIMPLEX, fs, (235, 235, 235),
                max(1, int(2 * fs)), cv2.LINE_AA)
    return img


def main(argv=None):
    import cv2
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("outdir")
    ap.add_argument("--farm", required=True)
    ap.add_argument("--city", required=True)
    ap.add_argument("--other", required=True)
    ap.add_argument("--width", type=int, default=1920)
    ap.add_argument("--frames", type=int, default=48)
    ap.add_argument("--offline-width", type=int, default=1280)
    ap.add_argument("--variants", nargs="*", default=[*SPLIT_VARIANTS, *PLAIN_VARIANTS])
    ap.add_argument("--offlines", nargs="*", default=list(OFFLINES))
    ap.add_argument("--ffmpeg", default="ffmpeg")
    ap.add_argument("--ffprobe", default="ffprobe")
    a = ap.parse_args(argv)
    out = Path(a.outdir).resolve()
    if any((p / "pyproject.toml").exists() and (p / "src" / "cmr").exists() for p in [out, *out.parents]):
        sys.exit("refusing to write inside a repo checkout")
    out.mkdir(parents=True, exist_ok=True)
    n, w = a.frames, a.width
    h = int(round(w * 9 / 16 / 2)) * 2
    ff = (a.ffmpeg, a.ffprobe)
    A = fit_to(plate_farm(a.farm, FARM0, n, w, *ff), h, w)
    B = fit_to(plate_city(a.city, CITY0, n, w, *ff), h, w)
    A2 = fit_to(plate_farm(a.farm, FARM_OTHER, n, w, *ff), h, w)
    B2 = fit_to(plate_city(a.city, CITY_OTHER, n, w, *ff), h, w)
    Cc = fit_to(plate_farm(a.other, 0, n, w, *ff), h, w)
    for name, arr in (("A", A), ("B", B), ("A2", A2), ("B2", B2), ("C", Cc)):
        d = out / "plates" / name
        if d.is_dir() and len(list(d.glob("*.exr"))) == n:
            continue                       # plates are deterministic: keep an earlier build
        d.mkdir(parents=True, exist_ok=True)
        for k in range(n):
            write_exr(d / f"plate{name}.{FIRST + k:04d}.exr", arr[k])
    print(f"plates {w}x{h} x {n} written", flush=True)
    for v in a.variants:
        d = out / f"final_{v}"
        d.mkdir(exist_ok=True)
        write_exr(d / f"SH.{FIRST - 1:04d}.exr", np.zeros((h, w, 3), np.float32))   # slate
        for k in range(n):
            write_exr(d / f"SH.{FIRST + k:04d}.exr", render(v, k, A, B, A2, B2, Cc))
        print(f"final {v} written", flush=True)
    ow = a.offline_width
    oh = int(round(ow * 9 / 16 / 2)) * 2
    for name in a.offlines:
        src, aspect = OFFLINES[name]
        d = out / "ref" / name
        d.mkdir(parents=True, exist_ok=True)
        for k in range(HANDLES, n - HANDLES):
            lin = A[k] if src == "plateA" else render(src, k, A, B, A2, B2, Cc)
            num = FIRST + k - HANDLES
            img = offline_frame(lin, ow, oh, aspect, f"SH_ref {num}  TC 01:00:{k // 24:02d}:{k % 24:02d}")
            cv2.imwrite(str(d / f"SH_ref{num}.jpg"), img, [cv2.IMWRITE_JPEG_QUALITY, 90])
        print(f"offline {name} written", flush=True)
    (out / "manifest.yaml").write_text(yaml.safe_dump({
        "first": FIRST, "frames": n, "size": [w, h], "offline_size": [ow, oh],
        "offline_offset": HANDLES, "seam": SEAM, "cg_box": list(CG_BOX),
        "split_missing": list(SPLIT_MISSING), "plain_missing": {k: list(v) for k, v in PLAIN_MISSING.items()},
        "variants": a.variants, "offlines": {k: list(OFFLINES[k]) for k in a.offlines}},
        sort_keys=False))


if __name__ == "__main__":
    main()
