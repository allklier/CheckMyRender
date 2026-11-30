"""Surrogate media for offline.colour (D36): a cut of several shots from cleared stock clips,
the FINAL as scene-linear ACEScg EXR sequences (with handles) and an editorial OFFLINE as a
small H.264 with burn-ins, reframes and a mild temp look; defects are planted per variant.

    python tests/offline/make_surrogate.py OUTDIR --slog3 CLIP --rec709 CLIP --log3g10 CLIP
        [--width 1920] [--variants clean planted wholejob transfer] [--offlines rec709 slog3]

Needs numpy, OpenImageIO, akcommon (the analysis tier) and an ffmpeg with drawtext/libx264.
The clips are given by path (nothing about them is stored here): an S-Log3/S-Gamut3.Cine clip
(>= 380 frames), a display Rec.709 clip (>= 140) and a RED Log3G10/REDWideGamutRGB clip (>= 64).
Refuses to write inside a repo checkout.

Writes OUTDIR/final_<variant>/sh.####.exr (1001..; RGB half, ZIP; unchanged shots of a
variant are symlinks to final_clean), OUTDIR/offline_<kind>.mov and OUTDIR/manifest.yaml
(shots: source, final frames incl. handles, offline frames, reframe, planted defect).
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from cmr.checks.offline import colourspace as cs  # noqa: E402

HANDLES = 6
FPS = "24000/1001"
FIRST = 1001
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
# explicit BT.709 limited-range Y'CbCr: ffmpeg 6.1 would use BT.601 for the untagged RGB input
YUV709 = "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p"
# (source, first, last+1 of the CUT range); the final carries HANDLES more on each side
SHOTS = [("rec709", 12, 62), ("slog3", 12, 62), ("log3g10", 8, 58), ("slog3", 130, 180),
         ("rec709", 82, 132), ("slog3", 235, 285), ("slog3", 320, 370)]
REFRAME = {2: 0.85, 5: 0.85}          # shot index -> crop share (centre, slightly offset)
TEMP_TEXT = (1, 2, 3)                 # shots with a "TEMP" overlay in the offline
# planted defects, variant "planted": shot index -> (kind, D) with final_bad = D^-1 . good
PLANTED = {1: "sgamut3cine_as_ap1", 3: "ap0_as_ap1", 5: "exposure_balance"}
SOURCE_SPACE = {"slog3": ("slog3", "sgamut3cine"), "log3g10": ("log3g10", "rwg"),
                "rec709": ("bt1886", "bt709")}


TRANSFER_SHOT = {3: "slog3_code_as_linear"}   # variant "transfer": encoded plate used as linear


def defect_apply(kind: str, good_ap1: np.ndarray) -> np.ndarray:
    """The bad final for one planted defect from the good final (AP1 linear)."""
    if kind == "slog3_code_as_linear":     # S-Log3 code values of the S-Gamut3.Cine plate
        return cs.from_linear(good_ap1 @ cs.rgb_to_rgb("ap1", "sgamut3cine").T, "slog3")
    return good_ap1 @ np.linalg.inv(defect_matrix(kind)).T


def defect_matrix(kind: str) -> np.ndarray:
    """D with final_bad = D^-1 . final_good (fit.Confusion convention: D maps bad -> good)."""
    if kind == "exposure_balance":                  # final +0.5 stop, R +8 %, B -6 % (AP1)
        return np.linalg.inv(np.diag([1.08, 1.0, 0.94]) * 2 ** 0.5)
    other, work = kind.split("_as_")
    return cs.rgb_to_rgb(other, work)


def decode(path, start, count, width, ffmpeg, ffprobe):
    from akcommon.editorial import decode as dec
    info = dec.probe(path, ffprobe=ffprobe)
    r = dec.FrameReader(info, width=width, hwaccel="none", start=start or None, count=count,
                        ffmpeg=ffmpeg)
    return np.concatenate(list(r.batches(16)))


def to_ap1(code, src):
    """Source code values -> scene-linear ACEScg (display Rec.709 sources: BT.1886 EOTF then
    the inverse tone map, i.e. treated as a graded plate)."""
    tr, prim = SOURCE_SPACE[src]
    lin = cs.to_linear(code, tr)
    if tr == "bt1886":
        lin = cs.untone(lin)
    return (lin @ cs.rgb_to_rgb(prim, "ap1").T).astype(np.float32)


def write_exr(path, arr):
    import OpenImageIO as oiio
    h, w, c = arr.shape
    spec = oiio.ImageSpec(w, h, c, oiio.HALF)
    spec.attribute("compression", "zip")
    spec.channelnames = ("R", "G", "B")
    o = oiio.ImageOutput.create(str(path))
    if o is None or not o.open(str(path), spec):
        raise OSError(f"cannot write {path}")
    o.write_image(np.ascontiguousarray(arr, np.float32))
    o.close()


def crop(img, share, dx=0.04, dy=-0.03):
    """Centre crop of `share` (slightly off-centre), scaled back to the full size."""
    import cv2
    h, w = img.shape[:2]
    cw, ch = int(w * share), int(h * share)
    x0 = int((w - cw) / 2 + dx * w)
    y0 = int((h - ch) / 2 + dy * h)
    return cv2.resize(img[y0:y0 + ch, x0:x0 + cw], (w, h), interpolation=cv2.INTER_AREA)


def offline_frame(good_ap1, kind, look):
    """One offline frame (full raster, float code values 0..1) from the GOOD final."""
    if kind == "rec709":       # display: Rec.709 primaries, temp look, tone map, BT.1886
        lin = good_ap1 @ cs.rgb_to_rgb("ap1", "bt709").T
        y = lin @ np.array([0.2126, 0.7152, 0.0722])
        lin = y[..., None] + 1.15 * (lin - y[..., None])          # +15 % saturation
        lin = lin * look[None, None, :] * 1.2                     # brighter, per-shot balance
        return cs.from_linear(cs.tone(lin), "bt1886")
    if kind == "slog3":        # ungraded camera log: S-Gamut3.Cine / S-Log3, no look
        lin = good_ap1 @ cs.rgb_to_rgb("ap1", "sgamut3cine").T
        return cs.from_linear(lin, "slog3")
    raise ValueError(kind)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("outdir")
    ap.add_argument("--slog3", required=True)
    ap.add_argument("--rec709", required=True)
    ap.add_argument("--log3g10", required=True)
    ap.add_argument("--width", type=int, default=1920)
    ap.add_argument("--offline-width", type=int, default=960)
    ap.add_argument("--variants", nargs="+", default=["clean", "planted", "wholejob"])
    ap.add_argument("--offlines", nargs="*", default=["rec709", "slog3"])
    ap.add_argument("--ffmpeg", default="ffmpeg")
    ap.add_argument("--ffprobe", default="ffprobe")
    a = ap.parse_args(argv)
    out = Path(a.outdir).resolve()
    if any((p / "pyproject.toml").exists() and (p / "src" / "cmr").exists() for p in [out, *out.parents]):
        sys.exit("refusing to write inside a repo checkout")
    out.mkdir(parents=True, exist_ok=True)
    clips = {"slog3": a.slog3, "rec709": a.rec709, "log3g10": a.log3g10}
    rng = np.random.default_rng(36)
    looks = [2 ** rng.normal(0, 0.08) * np.array([1 + rng.normal(0, 0.02), 1.0,
                                                  1 + rng.normal(0, 0.02)]) for _ in SHOTS]

    off_pipes = {}
    ow = a.offline_width
    oh = int(round(ow * 9 / 16 / 2)) * 2
    n_off = sum(e - s for _, s, e in SHOTS)
    for k in a.offlines:
        vf = [f"drawtext=fontfile={FONT}:timecode='01\\:00\\:00\\:00':rate={FPS}:fontsize=26:"
              "fontcolor=white:box=1:boxcolor=black@0.6:boxborderw=6:x=(w-tw)/2:y=h-th-24"]
        pos = 0
        for i, (_, s, e) in enumerate(SHOTS):
            if i in TEMP_TEXT:
                vf.append(f"drawtext=fontfile={FONT}:text='TEMP VFX v003':fontsize=40:"
                          "fontcolor=white@0.9:x=30:y=30:"
                          f"enable='between(n,{pos},{pos + e - s - 1})'")
            pos += e - s
        cmd = [a.ffmpeg, "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb48le", "-s",
               f"{ow}x{oh}", "-r", FPS, "-i", "pipe:0", "-vf", ",".join(vf + [YUV709]), "-c:v", "libx264",
               "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p", "-colorspace", "bt709",
               "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv",
               "-frames:v", str(n_off), str(out / f"offline_{k}.mov")]
        off_pipes[k] = subprocess.Popen(cmd, stdin=subprocess.PIPE)

    folders = {v: out / f"final_{v}" for v in a.variants}
    for f in folders.values():
        f.mkdir(exist_ok=True)
    manifest = {"fps": FPS, "first": FIRST, "handles": HANDLES, "shots": [],
                "variants": {"clean": {}, "planted": PLANTED, "transfer": TRANSFER_SHOT,
                             "wholejob": {i: "sgamut3cine_as_ap1" for i in range(len(SHOTS))}}}
    fno, off_pos = FIRST, 0
    import cv2
    for i, (src, s, e) in enumerate(SHOTS):
        a0, a1 = s - HANDLES, e + HANDLES
        code = decode(clips[src], a0, a1 - a0, a.width, a.ffmpeg, a.ffprobe)
        if len(code) != a1 - a0:
            sys.exit(f"shot {i}: decoded {len(code)} of {a1 - a0} frames")
        good = to_ap1(code, src)
        for v, folder in folders.items():
            kind = manifest["variants"][v].get(i)
            for k, fr in enumerate(good):
                p = folder / f"sh.{fno + k:04d}.exr"
                if p.exists() or p.is_symlink():
                    p.unlink()
                if kind is None and v != "clean" and (out / "final_clean").is_dir():
                    p.symlink_to(Path("..") / "final_clean" / p.name)
                    continue
                img = fr if kind is None else defect_apply(kind, fr)
                write_exr(p, img)
        for k in range(HANDLES, HANDLES + e - s):           # the offline has the cut range only
            g = good[k]
            for kind, pipe in off_pipes.items():
                img = offline_frame(g, kind, looks[i])
                if i in REFRAME:
                    img = crop(img.astype(np.float32), REFRAME[i])
                img = cv2.resize(img.astype(np.float32), (ow, oh), interpolation=cv2.INTER_AREA)
                pipe.stdin.write((np.clip(img, 0, 1) * 65535 + 0.5).astype("<u2").tobytes())
        manifest["shots"].append({
            "index": i, "source": src, "source_frames": [a0, a1],
            "final_frames": [fno - FIRST, fno - FIRST + a1 - a0],      # file frames [in, out)
            "final_cut": [fno - FIRST + HANDLES, fno - FIRST + HANDLES + e - s],
            "offline_frames": [off_pos, off_pos + e - s],
            "reframe": REFRAME.get(i), "temp_text": i in TEMP_TEXT,
            "look_gain": [round(float(x), 4) for x in looks[i]]})
        fno += a1 - a0
        off_pos += e - s
        print(f"shot {i} ({src}) done: final {fno - FIRST} frames, offline {off_pos}", flush=True)
    for pipe in off_pipes.values():
        pipe.stdin.close()
        if pipe.wait():
            sys.exit("ffmpeg failed")
    (out / "manifest.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False))


if __name__ == "__main__":
    main()
