"""Synthetic slated EXR sequence (D27 addendum: slates on EXR sequences; fictional values only).

Mimics a comp slate on frame 1 of a scene-linear EXR render: right-aligned labels (dim grey)
and left-aligned values (white) in the order PROJECT, SHOT NAME, VERSION, FILE NAME, FRAME RANGE,
HANDLES, DATE, DESCRIPTION; a noise "thumbnail" block in the upper right, a footer line of
fictional company/email/web text, a textured grey graphic band in the lower part with values up
to ~12, near-black background. Built in linear Rec.709, stored as S-Gamut3.Cine linear
(`lin_sgamut3cine`), RGB half, ZIP16 (ffmpeg's EXR encoder: `ffmpeg -h encoder=exr` lists
`-format half` and `-compression zip16` on 6.1.1 and 7.1.1). The labels are dim (linear 0.1):
read as stored they would sit at gray code ~25 on a ~1 background; through the display
conversion they read ~94 on ~28 (display.py). Next to the bright graphic band tesseract 5.5.2
read no label at all until the template's ignore_regions (graphic, thumbnail, footer) were
filled with the background level before OCR (reader.pixel_boxes; filling them black made it
read nothing). The picture frames after the slate are flat grey.

    python tests/slate/make_exr_slate.py OUTDIR [--size 4096x2304] [--frames 12]
                                         [--defect NAME ...] [--date YYYY_MM_DD]

Needs numpy, Pillow and ffmpeg (the make_spot.py set). Defects (each changes one slate value):
wrong_version, wrong_range, wrong_handles, wrong_shot (FILE NAME of another shot), old_date.
Writes OUTDIR/<name>/XYZ_010_020_v008.####.exr (name = clean or the defects joined by '+')."""
from __future__ import annotations

import argparse
import datetime
import os
import subprocess
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from make_spot import FONT, FONT_REGULAR   # noqa: E402  (font lookup, $CMR_TEST_FONT*)

SHOT, VERSION, SUFFIX = "XYZ_010_020", 8, "ab"
VALUES = {"PROJECT": "9876_FictionalFilm", "SHOT NAME": SHOT, "VERSION": str(VERSION),
          "FILE NAME": f"{SHOT}_v{VERSION:03d}_{SUFFIX}", "FRAME RANGE": None,   # = picture frames
          "HANDLES": "8/8", "DATE": None, "DESCRIPTION": "fictional test slate for cmr"}
DEFECTS = {"wrong_version": ("VERSION", "7"), "wrong_range": ("FRAME RANGE", "{n_minus_1}"),
           "wrong_handles": ("HANDLES", "8/10"), "wrong_shot": ("FILE NAME", "XYZ_010_030_v008_ab"),
           "old_date": ("DATE", "2025_01_15")}
FOOTER = "Fictional Pictures Ltd  |  qc@example.com  |  www.example.com"
THUMB = (0.72, 0.06, 0.95, 0.36)      # x0, y0, x1, y1 (fractions)
FOOTER_Y = 0.93
LINEAR_BG, LINEAR_LABEL, LINEAR_VALUE = 0.004, 0.1, 1.0
# template ignore_regions that cover the thumbnail and the footer (tests/slate/exr_slate.yaml)
IGNORE = [{"x0": 0.70, "y0": 0.03, "x1": 0.98, "y1": 0.40}, {"x0": 0.0, "y0": 0.89, "x1": 1.0, "y1": 1.0}]


def slate_values(n_picture: int, defects=(), date: str | None = None) -> dict:
    v = dict(VALUES)
    v["FRAME RANGE"] = str(n_picture)
    v["DATE"] = date or datetime.date.today().strftime("%Y_%m_%d")
    for d in defects:
        k, val = DEFECTS[d]
        v[k] = val.format(n_minus_1=n_picture - 1)
    return v


def slate_linear_709(width: int, height: int, values: dict, seed: int = 0) -> np.ndarray:
    """float32 [h, w, 3] scene-linear Rec.709 slate picture."""
    from PIL import Image, ImageDraw, ImageFont
    rng = np.random.default_rng(seed)
    size = max(12, int(height * 0.028))
    bold = ImageFont.truetype(FONT, size)
    reg = ImageFont.truetype(FONT_REGULAR, size)
    small = ImageFont.truetype(FONT_REGULAR, int(size * 0.6))
    lab = Image.new("L", (width, height), 0)
    val = Image.new("L", (width, height), 0)
    dl, dv = ImageDraw.Draw(lab), ImageDraw.Draw(val)
    xr, xv, y = int(width * 0.30), int(width * 0.33), int(height * 0.10)
    for k, (name, text) in enumerate(values.items()):
        yy = y + int(k * height * 0.07)
        dl.text((xr, yy), name, font=bold, fill=255, anchor="ra")
        dv.text((xv, yy), text, font=reg, fill=255, anchor="la")
    dv.text((width // 2, int(height * FOOTER_Y)), FOOTER, font=small, fill=160, anchor="ma")
    a_lab = np.asarray(lab, np.float32)[..., None] / 255
    a_val = np.asarray(val, np.float32)[..., None] / 255
    yy, xx = np.mgrid[0:height, 0:width].astype(np.float32)
    img = np.full((height, width, 3), LINEAR_BG, np.float32) * (1 + 0.3 * xx[..., None] / width)
    # textured grey graphic band (lower part): values up to ~12
    band = (yy > 0.74 * height) & (yy < 0.88 * height)
    tex = 0.5 + 11.5 * (0.5 + 0.5 * np.sin(xx / width * 40) * np.cos(yy / height * 25)) ** 4
    img[band] = (tex[band] * (0.8 + 0.4 * rng.random(band.sum(), np.float32)))[:, None]
    # thumbnail: colourful noise block (no text)
    x0, y0, x1, y1 = (int(THUMB[0] * width), int(THUMB[1] * height), int(THUMB[2] * width),
                      int(THUMB[3] * height))
    img[y0:y1, x0:x1] = rng.random((y1 - y0, x1 - x0, 3), np.float32) * 3.0
    img = img * (1 - a_lab) + LINEAR_LABEL * a_lab
    img = img * (1 - a_val) + LINEAR_VALUE * a_val
    return img.astype(np.float32)


def to_sgamut3cine(lin709: np.ndarray) -> np.ndarray:
    """Linear Rec.709 -> linear S-Gamut3.Cine (cmr's cited matrix, offline/colourspace.py)."""
    from cmr.checks.offline import colourspace as cs
    return (lin709.astype(np.float64) @ cs.rgb_to_rgb("bt709", "sgamut3cine").T).astype(np.float32)


def write_exr(path: Path, rgb: np.ndarray, ffmpeg: str = "ffmpeg") -> None:
    h, w, _ = rgb.shape
    planes = np.stack([rgb[..., 1], rgb[..., 2], rgb[..., 0]]).astype("<f4")   # gbrpf32le
    subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "gbrpf32le", "-s",
                    f"{w}x{h}", "-i", "-", "-c:v", "exr", "-format", "half", "-compression", "zip16",
                    "-frames:v", "1", "-update", "1", str(path)], input=planes.tobytes(), check=True)


def make(outdir: Path, size=(4096, 2304), n_picture: int = 12, defects=(), date=None,
         first: int = 1000, ffmpeg: str = "ffmpeg") -> dict:
    """Write one slated sequence; returns {folder, pattern, values, first, last}."""
    name = "+".join(sorted(defects)) or "clean"
    d = Path(outdir) / name
    d.mkdir(parents=True, exist_ok=True)
    w, h = size
    values = slate_values(n_picture, defects, date)
    pre = f"{SHOT}_v{VERSION:03d}."
    write_exr(d / f"{pre}{first:04d}.exr", to_sgamut3cine(slate_linear_709(w, h, values)), ffmpeg)
    grey = to_sgamut3cine(np.full((h, w, 3), 0.18, np.float32))
    write_exr(d / f"{pre}{first + 1:04d}.exr", grey, ffmpeg)
    for k in range(2, n_picture + 1):       # identical flat frames: hard links of the first
        dst = d / f"{pre}{first + k:04d}.exr"
        if not dst.exists():
            os.link(d / f"{pre}{first + 1:04d}.exr", dst)
    return {"folder": str(d), "pattern": f"{pre}####.exr", "values": values, "first": first,
            "last": first + n_picture}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("outdir")
    ap.add_argument("--size", default="4096x2304")
    ap.add_argument("--frames", type=int, default=12, help="picture frames after the slate")
    ap.add_argument("--defect", action="append", default=[], choices=sorted(DEFECTS))
    ap.add_argument("--date", help="slate DATE (YYYY_MM_DD; default today)")
    a = ap.parse_args(argv)
    w, h = (int(x) for x in a.size.lower().split("x"))
    info = make(Path(a.outdir), (w, h), a.frames, a.defect, a.date)
    print(f"{info['folder']}/{info['pattern']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
