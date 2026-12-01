"""4K comp-job test set for run-time measurements (cleared stock clips only; never production
material). Streams frame by frame, so memory stays small at any size.

    python tests/perf/make_perf_set.py OUTDIR --farm CLIP --city CLIP [--width 4096]
        [--frames 151]

`--farm`: an S-Log3/S-Gamut3.Cine clip (>= 20 + frames); `--city`: a display Rec.709 clip
(scaled to --width; played forward, then backward for up to 31 frames when it runs out, so the render has no cut).
Writes (scene-linear S-Gamut3.Cine EXR, half, ZIP), laid out like a real comp shot:
  render/SH_v001/SH_v001.1000.exr        slate (black), 1001.. picture (N frames)
  plates/A/plateA.####.exr, plates/B/plateB.####.exr   1001.. (offset 0)
  matte/comp_matte_v01.######.exr        R=G=B alpha of plate B, 001000.. (offset +1)
  ref/SH_ref####.jpg                     display offline 1280x720, 2.39 letterbox, burn-in,
                                         1001.. = render 1009.. (8-frame handles, offset +8)
Render = plate A over plate B through a slowly moving soft seam (the matte) plus a CG stripe
element. Refuses to write inside a repo checkout. Needs numpy, OpenCV, OpenImageIO, akcommon.
"""
from __future__ import annotations

import argparse
import math
import sys
from collections import deque
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "src"))
sys.path.insert(0, str(HERE.parent / "offline"))
from cmr.checks.offline import colourspace as cs  # noqa: E402
from make_source_surrogate import cg, offline_frame  # noqa: E402
from make_surrogate import write_exr  # noqa: E402

FIRST, HANDLES, FARM0, SEAM = 1001, 8, 20, 0.04


def frames(clip, start, n, width, kind, ffmpeg, ffprobe):
    """Scene-linear S-Gamut3.Cine frames of a clip, one at a time; a clip that runs out is
    played backward (ping-pong, so no cut)."""
    from akcommon.editorial import decode as dec
    info = dec.probe(clip, ffprobe=ffprobe)
    r = dec.FrameReader(info, width=width, hwaccel="none", start=start or None, count=n,
                        ffmpeg=ffmpeg)
    back, k = deque(maxlen=32), 0
    for batch in r.batches(8):
        for code in batch:
            if kind == "slog3":
                lin = cs.to_linear(code, "slog3")
            else:
                lin = cs.untone(cs.to_linear(code, "bt1886")) @ cs.rgb_to_rgb("bt709", "sgamut3cine").T
            lin = lin.astype(np.float32)
            back.append(lin)
            yield lin
            k += 1
            if k == n:
                return
    if k < n:                          # ping-pong: the last frame is not repeated
        back.pop()
    while k < n:
        if not back:
            raise SystemExit(f"{clip}: too short for {n} frames")
        yield back.pop()
        k += 1


def matte(w, h, k, n):
    x = (np.arange(w) + 0.5) / w
    x0 = 0.5 + 0.08 * math.sin(2 * math.pi * k / n)
    t = np.clip((x - x0) / SEAM + 0.5, 0.0, 1.0)
    return np.broadcast_to((t * t * (3 - 2 * t)).astype(np.float32)[None, :, None], (h, w, 1))


def main(argv=None):
    import cv2
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("outdir")
    ap.add_argument("--farm", required=True)
    ap.add_argument("--city", required=True)
    ap.add_argument("--width", type=int, default=4096)
    ap.add_argument("--frames", type=int, default=151)
    ap.add_argument("--ffmpeg", default="ffmpeg")
    ap.add_argument("--ffprobe", default="ffprobe")
    a = ap.parse_args(argv)
    out = Path(a.outdir).resolve()
    if any((p / "pyproject.toml").exists() and (p / "src" / "cmr").exists() for p in [out, *out.parents]):
        sys.exit("refusing to write inside a repo checkout")
    n, w = a.frames, a.width
    h = int(round(w * 9 / 16 / 2)) * 2
    dirs = {k: out / k for k in ("render/SH_v001", "plates/A", "plates/B", "matte", "ref")}
    for d in dirs.values():
        d.mkdir(parents=True, exist_ok=True)
    write_exr(dirs["render/SH_v001"] / f"SH_v001.{FIRST - 1:04d}.exr", np.zeros((h, w, 3), np.float32))
    ow, oh = 1280, 720
    A = frames(a.farm, FARM0, n, w, "slog3", a.ffmpeg, a.ffprobe)
    B = frames(a.city, 0, n, w, "bt1886", a.ffmpeg, a.ffprobe)
    for k, (pa, pb) in enumerate(zip(A, B)):
        pa, pb = (x if x.shape[:2] == (h, w) else
                  cv2.resize(x, (w, h), interpolation=cv2.INTER_LINEAR) for x in (pa, pb))
        m = matte(w, h, k, n)
        render = cg(pa * (1 - m) + pb * m, k).astype(np.float32)
        write_exr(dirs["plates/A"] / f"plateA.{FIRST + k:04d}.exr", pa)
        write_exr(dirs["plates/B"] / f"plateB.{FIRST + k:04d}.exr", pb)
        write_exr(dirs["render/SH_v001"] / f"SH_v001.{FIRST + k:04d}.exr", render)
        write_exr(dirs["matte"] / f"comp_matte_v01.{FIRST - 1 + k:06d}.exr",
                  np.repeat(m, 3, axis=2))
        if HANDLES <= k < n - HANDLES:
            num = FIRST + k - HANDLES
            img = offline_frame(render, ow, oh, 2.39, f"SH_ref {num}  TC 01:00:{k // 24:02d}:{k % 24:02d}")
            cv2.imwrite(str(dirs["ref"] / f"SH_ref{num}.jpg"), img, [cv2.IMWRITE_JPEG_QUALITY, 90])
        if k % 10 == 0:
            print(f"frame {k + 1} of {n}", flush=True)
    print(f"done: {w}x{h} x {n} frames in {out}", flush=True)


if __name__ == "__main__":
    main()
