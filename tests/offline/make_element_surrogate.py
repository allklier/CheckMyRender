"""Surrogate media for GENERIC split screens (D41/D42, 2026-12-01): renders merged from regions of
several plates, as split screens vary in practice:
- actor: plate A full frame, an actor-sized element (irregular, soft edge, moving) from plate B,
  region 5-70 % of the frame;
- refocus: a region from plate B that the comp refocused (rack focus: blurred) and regraded, so
  it no longer matches plate B structurally or in colour;
- three: plate A plus an element from plate B (left) and one from plate C (right).
Offlines are SLAP COMPS of the intended split (hard seam, element 2/1 px off, no refocus), plus
an offline of plate A alone (an offline that does not show the split). Gross faults: the whole
render from another shot (`wrongshot`), the element's plate read as ACEScg (`*_acescg`).

    python tests/offline/make_element_surrogate.py OUTDIR --farm CLIP --other CLIP --city CLIP
        [--width 1920] [--frames 40] [--offline-width 1280] [--finals ...]

`--farm` S-Log3/S-Gamut3.Cine clip (plate A); `--other` a log clip with a detailed foreground
(plate B, decoded as S-Log3); `--city` a display Rec.709 clip (plate C and the wrong shot).
Clips by path; refuses a repo checkout. Needs numpy, OpenCV, OpenImageIO, akcommon.

Writes plates/{A,B,C}/plate?.####.exr (lin S-Gamut3.Cine, 1001..), final_<name>/SH.####.exr
(1000 = slate), ref/<offline>/SH_ref####.jpg (display BT.1886 look, 2.39 bars, burn-in; offline
1001 = render 1009), manifest.yaml (element areas measured).
"""
from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

import numpy as np
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from cmr.checks.offline import colourspace as cs  # noqa: E402
from make_source_surrogate import (FIRST, HANDLES, fit_to, offline_frame, plate_city,  # noqa: E402
                                   plate_farm, write_exr)

FARM0, OTHER0, CITY0 = 20, 0, 10
SLAP_SHIFT = (2, 1)            # px at 1920: the slap comp's element is off by this
ACES = cs.rgb_to_rgb("ap1", "sgamut3cine").T.astype(np.float32)

# a layer: (plate, centre (fx, fy), area, feather px, modifier); modifiers: None | "acescg" |
# "refocus" (Gaussian blur 6 px + 0.4 stop up, R +6 %, B -4 %) | "refocus_acescg"
def actor(area, mod=None, feather=3):
    return [("B", (0.33, 0.60), area, feather, mod)]


REFOCUS = lambda area, mod="refocus": [("B", (0.55, 0.50), area, 6, mod)]
THREE = lambda modc=None: [("B", (0.25, 0.60), 0.12, 3, None), ("C", (0.75, 0.55), 0.12, 3, modc)]
FINALS = {
    **{f"actor_a{a}": actor(a / 100) for a in (5, 12, 25, 50, 70)},
    "actor_refined_a25": actor(0.25, feather=10),
    **{f"actor_acescg_a{a}": actor(a / 100, "acescg") for a in (2, 3, 5, 10, 25)},
    "refocus_a30": REFOCUS(0.30), "refocus_a60": REFOCUS(0.60),
    "refocus_acescg_a60": REFOCUS(0.60, "refocus_acescg"),
    "three": THREE(), "three_c_acescg": THREE("acescg"),
    "wrongshot": "wrongshot",
}
# offline name -> layers of the slap comp (no refocus: the editor's slap comp), None = plate A only
OFFLINES = {**{f"slap_actor_a{a}": actor(a / 100) for a in (5, 12, 25, 50, 70)},
            "slap_refocus_a30": REFOCUS(0.30, None), "slap_refocus_a60": REFOCUS(0.60, None),
            "slap_three": THREE(), "plateA_only": []}


def shape(w, h, k, centre, area):
    """Binary region [h, w] of about `area` of the frame: a radial blob r(t) = R (1 + 0.25
    sin(3t + p) + 0.15 sin(5t + q)), slowly deforming, moving right 2 px/frame (at 1920)."""
    s = w / 1920.0
    p, q = 0.6 + 0.02 * k, 1.9 - 0.015 * k
    t = np.linspace(0, 2 * np.pi, 720, endpoint=False)
    f = 1 + 0.25 * np.sin(3 * t + p) + 0.15 * np.sin(5 * t + q)
    R = math.sqrt(area * w * h / (0.5 * float(np.mean(f * f)) * 2 * np.pi))
    cx, cy = centre[0] * w + 2 * s * k, centre[1] * h
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    ang = np.arctan2(yy - cy, xx - cx) % (2 * np.pi)
    rlim = R * (1 + 0.25 * np.sin(3 * ang + p) + 0.15 * np.sin(5 * ang + q))
    return (np.hypot(xx - cx, yy - cy) <= rlim).astype(np.float32)


def modify(img, mod, w):
    import cv2
    if mod and "refocus" in mod:
        img = cv2.GaussianBlur(img, (0, 0), 6 * w / 1920.0)
        img = img * np.array([1.06, 1.0, 0.96], np.float32) * 2 ** 0.4
    if mod and mod.endswith("acescg"):
        img = img @ ACES
    return img.astype(np.float32)


def composite(k, layers, P, slap=False):
    import cv2
    a = P["A"][k]
    h, w = a.shape[:2]
    out = a.copy()
    for plate, centre, area, feather, mod in layers:
        m = shape(w, h, k, centre, area)
        b = P[plate][k]
        if slap:                    # hard seam, element off by SLAP_SHIFT, no refocus/regrade
            M = np.float32([[1, 0, SLAP_SHIFT[0] * w / 1920], [0, 1, SLAP_SHIFT[1] * w / 1920]])
            m = cv2.warpAffine(m, M, (w, h)) > 0.5
            b = cv2.warpAffine(b, M, (w, h), borderMode=cv2.BORDER_REFLECT)
            out = np.where(m[..., None], b, out)
            continue
        m = cv2.GaussianBlur(m, (0, 0), feather * w / 1920.0)[..., None]
        out = out * (1 - m) + modify(b, mod, w) * m
    return out.astype(np.float32)


def main(argv=None):
    import cv2
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("outdir")
    ap.add_argument("--farm", required=True)
    ap.add_argument("--other", required=True)
    ap.add_argument("--city", required=True)
    ap.add_argument("--width", type=int, default=1920)
    ap.add_argument("--frames", type=int, default=40)
    ap.add_argument("--offline-width", type=int, default=1280)
    ap.add_argument("--finals", nargs="*", default=list(FINALS))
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
    P = {"A": fit_to(plate_farm(a.farm, FARM0, n, w, *ff), h, w),
         "B": fit_to(plate_farm(a.other, OTHER0, n, w, *ff), h, w),
         "C": fit_to(plate_city(a.city, CITY0, n, w, *ff), h, w)}
    for name, arr in P.items():
        d = out / "plates" / name
        d.mkdir(parents=True, exist_ok=True)
        for k in range(n):
            write_exr(d / f"plate{name}.{FIRST + k:04d}.exr", arr[k])
    areas = {}
    for name in a.finals:
        layers = FINALS[name]
        d = out / f"final_{name}"
        d.mkdir(exist_ok=True)
        write_exr(d / f"SH.{FIRST - 1:04d}.exr", np.zeros((h, w, 3), np.float32))
        for k in range(n):
            img = P["C"][k] if layers == "wrongshot" else composite(k, layers, P)
            write_exr(d / f"SH.{FIRST + k:04d}.exr", img)
        if layers != "wrongshot":
            areas[name] = [round(float(shape(w, h, n // 2, c, ar).mean()), 4) for _, c, ar, _, _ in layers]
        print(f"final {name} written", flush=True)
    ow = a.offline_width
    oh = int(round(ow * 9 / 16 / 2)) * 2
    for name in a.offlines:
        d = out / "ref" / name
        d.mkdir(parents=True, exist_ok=True)
        for k in range(HANDLES, n - HANDLES):
            num = FIRST + k - HANDLES
            img = offline_frame(composite(k, OFFLINES[name], P, slap=True), ow, oh, 2.39,
                                f"SH_ref {num}  TC 01:00:{k // 24:02d}:{k % 24:02d}")
            cv2.imwrite(str(d / f"SH_ref{num}.jpg"), img, [cv2.IMWRITE_JPEG_QUALITY, 90])
        print(f"offline {name} written", flush=True)
    (out / "manifest.yaml").write_text(yaml.safe_dump({
        "first": FIRST, "frames": n, "size": [w, h], "offline_size": [ow, oh],
        "offline_offset": HANDLES, "slap_shift_px": list(SLAP_SHIFT),
        "region_area_measured": areas}, sort_keys=False))


if __name__ == "__main__":
    main()
