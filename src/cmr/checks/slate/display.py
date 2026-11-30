"""Slate frames of an EXR sequence for OCR (D27 addendum): scene-linear float -> display-referred
8-bit gray PNG.

A slate rendered into a scene-linear EXR (values up to ~12 in bright graphics, white text near
1.0) cannot go to tesseract as stored. Conversion, with the offline check's cited transforms
(checks/offline/colourspace.py; sources and verification there):
1. decode: `ffmpeg -i FRAME.exr -f rawvideo -pix_fmt gbrpf32le -` (the EXR decoder's own output
   format, src/cmr/CLAUDE.md "Image sequences": gbrpf32le for half and float; no `-apply_trc`:
   values as stored). Planes come G, B, R.
2. the final's working space (spec `video.working_space`, default `acescg` for an EXR sequence
   as for offline.colour): its transfer decoded to linear light (`to_linear`), then its
   primaries -> Rec.709 (`rgb_to_rgb`, CAT02 between different whites).
3. Reinhard tone map L / (1 + L) per channel (`tone`; negatives 0), BT.1886 inverse EOTF
   (`from_linear(.., "bt1886")`, V = L^(1/2.4)). A display-referred working space (`rec709`)
   skips steps 2-3 (code values used as they are, clipped).
4. BT.709 luma weights -> 8-bit gray (rounded); template `ignore_regions` filled with the
   background level (median of the rest of the frame); written as PNG by ffmpeg (`-f rawvideo -pix_fmt
   gray`), the format the movie path already gives tesseract (reader.py).
Not a grading transform: only legibility matters (white text 1.0 -> code 191, black 0.005 ->
code 28). Processed in bands of rows (a 4096x2304 frame in float64 would need ~1 GB at once).
Needs numpy (the analysis tier or the demo extras); without it the slate checks are SKIPPED on
EXR sequences."""
from __future__ import annotations

import subprocess
from pathlib import Path

from cmr.engine import Skip

DEFAULT_SPACE = "acescg"      # as offline.colour's default for an EXR sequence (D36)
BAND = 256                    # rows converted at a time
LUMA = (0.2126, 0.7152, 0.0722)


def working_space(spec: dict | None) -> tuple[str, str]:
    ws = ((spec or {}).get("video") or {}).get("working_space")
    return (ws, "spec video.working_space") if ws else (DEFAULT_SPACE, "default for an EXR sequence")


def to_gray(rgb, space_name: str):
    """float32 [h, w, 3] in `space_name` -> uint8 [h, w] display gray."""
    import numpy as np
    from cmr.checks.offline import colourspace as cs
    sp = cs.parse(space_name)
    M = None if sp.display else cs.rgb_to_rgb(sp.primaries, "bt709")
    out = np.empty(rgb.shape[:2], np.uint8)
    w = np.array(LUMA)
    for y in range(0, rgb.shape[0], BAND):
        band = np.nan_to_num(rgb[y:y + BAND].astype(np.float64), nan=0.0, posinf=1e4, neginf=0.0)
        if M is None:
            disp = np.clip(band, 0.0, 1.0)
        else:
            lin = cs.to_linear(band, sp.transfer) @ M.T
            disp = cs.from_linear(cs.tone(lin), "bt1886")
        out[y:y + BAND] = np.clip(np.rint(disp @ w * 255.0), 0, 255).astype(np.uint8)
    return out


def decode_exr(path: Path, width: int, height: int, ffmpeg_bin: str, run):
    """One EXR frame as float32 [h, w, 3] RGB, as stored. `run(args) -> bytes` = reader.ffmpeg."""
    import numpy as np
    raw = run(["-i", str(path), "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gbrpf32le", "-"])
    n = width * height
    if len(raw) != 3 * 4 * n:
        raise RuntimeError(f"EXR slate frame decoded to {len(raw)} bytes, expected {12 * n} "
                           f"for {width}x{height}")
    g, b, r = np.frombuffer(raw, "<f4").reshape(3, height, width)
    return np.stack([r, g, b], axis=-1)


def slate_png(ctx, frame: int, out: Path, run, boxes=()) -> dict:
    """Write the display gray PNG of file frame `frame` of ctx's EXR sequence to `out`, the
    pixel `boxes` (x, y, w, h; reader.pixel_boxes) filled with the background level.
    Returns {number, path, space, space_from} for the log. Skip without numpy; RuntimeError
    when the frame is missing or does not decode."""
    from cmr.analysis import missing_modules
    if missing_modules(("numpy",)):
        raise Skip("reading a slate from an EXR sequence needs numpy (not installed): install the "
                   "analysis tier: install.sh --with-analysis")
    seq = ctx.media.sequence
    n = seq.first + frame
    if n not in seq.names:
        raise RuntimeError(f"slate frame {n} is missing from the sequence")
    path = seq.path(n)
    v = ctx.media.video[0]
    w, h = int(v["width"]), int(v["height"])
    name, src = working_space(ctx.spec)
    from cmr.checks.offline import colourspace as cs
    try:
        cs.parse(name)
    except cs.ColourSpaceError as e:
        raise RuntimeError(f"configuration error: {e}") from None
    gray = to_gray(decode_exr(path, w, h, ctx.ffmpeg_bin, run), name)
    if boxes:
        import numpy as np
        keep = np.ones(gray.shape, bool)
        for x, y, bw, bh in boxes:
            keep[y:y + bh, x:x + bw] = False
        # filled with the background (median of the rest), not black: a black box next to a
        # near-black background moved tesseract's threshold below the background and nothing
        # was read (synthetic slate, 2026-11-30)
        fill = np.uint8(np.median(gray[keep])) if keep.any() else 0
        gray[~keep] = fill
    p = subprocess.run([ctx.ffmpeg_bin or "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y",
                        "-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{w}x{h}", "-i", "-",
                        str(out)], input=gray.tobytes(), capture_output=True)
    if p.returncode:
        raise RuntimeError("ffmpeg could not write the slate PNG: "
                           + p.stderr.decode(errors="replace").strip()[-300:])
    return {"number": n, "path": str(path), "space": name, "space_from": src}
