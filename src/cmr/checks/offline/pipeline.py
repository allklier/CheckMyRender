"""offline.colour media pipeline (D36): shots, mapping, alignment, samples, fits, verdicts.

Roles (akcommon.editorial conventions): the OFFLINE is the record side (reference geometry; its
burn-ins are held out there), the FINAL is the source side. Steps:
1. Offline: akcommon `analyze_stringout` (cuts, dissolves, overlay holdouts), or the offline's
   edit for the cuts when given. Final: the job `edit` cuts when given, else the same stringout
   analysis on a small lossless copy of the final (converted to the offline's code values).
2. `match.map_shots` on rank-equalised luma at MATCH_WIDTH (structure only, colour-blind).
3. Per mapped shot, `frames_per_shot` frame pairs: `align.shot.align_frames` (final -> offline
   pixels), samples where the offline is valid, not held out, not residual (VFX the offline lacks)
   and not clipped; both sides box-blurred first (compression noise, sub-pixel misregistration).
4. fit.ShotFit per shot (reference domain = linear light in the offline's primaries), noise floor
   (akcommon `noise.shot_floor`, DE76 of the offline vs the shot's own fit, pairs of equal final
   values), the neighbour rule along the cut, plain-terms description, confusion naming.
Everything here needs the analysis tier (numpy, OpenCV, torch, akcommon); imported lazily by
check.py.
"""
from __future__ import annotations

import math
import os
import subprocess
import tempfile
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

import numpy as np

from . import colourspace as cs
from . import fit as F
from ... import log

LOG = log.get("check.offline.colour")
MATCH_WIDTH = 256           # decode width for cuts and shot mapping (akcommon default analysis)
BLUR = 5                    # box blur (px at analysis width) before sampling
SAMPLES_PER_FRAME = 6000
FLOOR_CELL = 1.0 / 255.0    # "same final value" cell for the noise floor (8-bit step)
TEXTURE_MAX = 0.03          # offline luma std (code values) in the BLUR window: above = edge or
                            # fine detail, where sub-pixel misregistration mixes colours
STATIC_OVERLAY_MAX = 0.25   # a static-overlay holdout covering more of the shot is taken for
                            # static picture (locked-off shot), not a logo: not held out


class ShotSkip(Exception):
    """A shot that cannot be judged (reason in the message)."""


@dataclass
class ShotResult:
    index: int                      # position in the cut (offline order)
    offline: tuple[int, int]        # offline frames [in, out)
    final: tuple[int, int] | None   # final FILE frames [in, out) of the mapped part
    fit: F.ShotFit | None = None
    skip: str | None = None
    align: dict = field(default_factory=dict)
    samples: int = 0


# --- frames --------------------------------------------------------------------------------
def _reader(path, width, start, count, ffmpeg, ffprobe):
    from akcommon.editorial import decode
    info = decode.probe(path, ffprobe=ffprobe)
    return decode.FrameReader(info, width=width, hwaccel="none", start=start or None,
                              count=count, ffmpeg=ffmpeg)


def offline_frames(path, width, start, count, ffmpeg, ffprobe) -> np.ndarray:
    parts = list(_reader(path, width, start, count, ffmpeg, ffprobe).batches(16))
    return np.concatenate(parts) if parts else np.zeros((0, 2, 2, 3), np.float32)


def final_view(transform: cs.Transform, arr) -> np.ndarray:
    """Final frame -> the offline's code values (for structure: mapping, alignment)."""
    ref = transform.final_to_ref(np.nan_to_num(arr[..., :3], nan=0.0, posinf=0.0, neginf=0.0))
    return np.clip(transform.ref_to_offline_code(ref), 0.0, 1.0).astype(np.float32)


def offline_copy(off: dict, tmpdir: Path, fps, ffmpeg, ffprobe, max_width: int) -> tuple[str, int, dict]:
    """The offline as something akcommon's decoder can open: (path, first frame number,
    info). A movie is used as it is (first = 0: its frame numbers are file frame indices).
    An image sequence (D38 addendum; akcommon decode opens one path with `-i` and has no
    image2 options) becomes a lossless FFV1 copy in `tmpdir`: numbered links 0..N-1 (a missing
    number holds the previous frame, so frame k of the copy = number first + k), read by the
    image2 demuxer (`-framerate FPS -start_number 0`), at most `max_width` wide (area
    reduction), gbrp (8-bit sources) or gbrp16le. JPEG = BT.601 full-range Y'CbCr: ffmpeg's
    swscale converts it with that matrix (verified exact on 6.1.1 and 7.1.1: a cv2 JPEG of
    RGB 180/200/40 decodes to 180/200/40). Code values are kept as stored: the offline's
    `colour` declares what they mean (an 8-bit JPEG declared `lin_*` = linear code values,
    quantised in 1/255 steps). EXR frames: values clipped to 0..1 (16-bit)."""
    if not off.get("sequence"):
        return off["file"], 0, {"kind": "file"}
    from akcommon.editorial import decode
    from ...sequence import IMAGE_EXTS, open_sequence
    seq = open_sequence(off["file"], read_headers=False, exts=IMAGE_EXTS)
    links = tmpdir / "offline_links"
    links.mkdir()
    have, cur = set(seq.frames), seq.first
    for k in range(seq.length):
        n = seq.first + k
        cur = n if n in have else cur
        os.symlink(seq.path(cur).resolve(), links / f"f{k:08d}{seq.suffix}")
    first_link = links / f"f{0:08d}{seq.suffix}"
    info = decode.probe(first_link, ffprobe=ffprobe)
    w, h = info.width, info.height
    if w > max_width:
        w, h = max_width, max(2, int(round(info.height * max_width / info.width / 2)) * 2)
    pix = "gbrp" if info.bit_depth <= 8 and seq.suffix.lower() != ".exr" else "gbrp16le"
    out = tmpdir / "offline_copy.mkv"
    rate = f"{Fraction(fps).numerator}/{Fraction(fps).denominator}"
    cmd = [ffmpeg, "-v", "error", "-nostdin", "-y", "-framerate", rate, "-start_number", "0",
           "-i", str(links / f"f%08d{seq.suffix}"),
           "-vf", f"scale={w}:{h}:flags=area,format={pix}", "-c:v", "ffv1", str(out)]
    p = subprocess.run(cmd, capture_output=True)
    if p.returncode:
        raise RuntimeError("ffmpeg could not read the offline image sequence: "
                           + p.stderr.decode(errors="replace").strip()[-300:])
    return str(out), seq.first, {"kind": "sequence", "pattern": seq.display, "first": seq.first,
                                 "last": seq.last, "missing": len(seq.missing),
                                 "size": [info.width, info.height], "copy_size": [w, h],
                                 "pix_fmt": pix}


def measured_offsets(maps, off_first: int, final_first: int) -> list[dict]:
    """Per mapped offline shot: the measured frame offset in NUMBER terms (render frame =
    offline frame + offset), from the mapping's index offset (final index - offline index)."""
    return [{"shot": k + 1, "offset": int(m.offset) - off_first + final_first,
             "confident": bool(m.confident)}
            for k, m in enumerate(maps) if m.offset is not None]


def offset_verdict(measured: list[dict], configured: int | None) -> dict | None:
    """{configured, measured (one value or None), per_shot, agrees}: the offline's offset as the
    pictures show it. One value when every mapped shot shows the same offset (a single shot, or
    an offline that runs in sync with the render); per-shot values otherwise (a stringout with
    handles: an offset is then not one number). Only CONFIDENT mappings (akcommon: found by
    picture with a clear offset, in order, at speed 1) count; the others stay in per_shot."""
    sure = [x for x in measured if x["confident"]]   # an unconfident mapping is not evidence
    if not sure:
        return None if not measured else {"configured": configured, "measured": None,
                                           "per_shot": measured}
    vals = sorted({x["offset"] for x in sure})
    one = vals[0] if len(vals) == 1 else None
    out = {"configured": configured, "measured": one, "per_shot": measured}
    if configured is not None:
        out["agrees"] = [x["shot"] for x in sure if x["offset"] == configured]
        out["disagrees"] = [x["shot"] for x in sure if x["offset"] != configured]
    return out


def place_by_offset(maps, configured: int, off_first: int, final_first: int, n_final: int) -> int:
    """Mapping prior: offline shots the pictures did not place are put where the configured
    offset says (index offset = offset + offline first - final first), when that lies inside
    the final; noted on the map. Returns how many."""
    e = configured + off_first - final_first
    placed = 0
    for m in maps:
        if m.offset is None and 0 <= m.rec_in + e < n_final:
            m.offset, m.speed = e, 1.0
            m.notes.append("placed by the configured offset (not found in the pictures)")
            placed += 1
    return placed


# --- step 1: cuts --------------------------------------------------------------------------
def stringout(path, ffmpeg, ffprobe, threads, holdout=True) -> dict:
    import torch
    from akcommon.editorial.stringout import StringoutParams, analyze_stringout
    return analyze_stringout(str(path), StringoutParams(holdout=holdout, sha1=False),
                             device=torch.device("cpu"), workers=threads or 2, ffmpeg=ffmpeg,
                             ffprobe=ffprobe)


def final_shots_from_cuts(cuts, n) -> list[tuple[int, int]]:
    pts = [0] + [c for c in sorted(set(cuts)) if 0 < c < n] + [n]
    return [(a, b) for a, b in zip(pts, pts[1:]) if b > a]


def offline_shots_from_job_edit(cuts, n, off_first, final_first, offset, exclude) -> list[dict]:
    """Offline shots from the JOB edit's cuts (render file frames): offline copy frame =
    render frame + final_first - offset - off_first. `exclude` (stringout overlay ranges, offline
    frames) is given to every shot (akcommon usable_frames clips them to the shot)."""
    shift = final_first - offset - off_first
    pts = [0] + sorted({c + shift for c in cuts if 0 < c + shift < n}) + [n]
    return [{"id": f"E{k + 1:04d}", "rec_in": a, "rec_out": b, "exclude": [list(x) for x in exclude]}
            for k, (a, b) in enumerate(zip(pts, pts[1:])) if b > a]


def offline_shots_from_edit(edit, n) -> list[dict]:
    """Offline shots from its edit (top track wins where events overlap); edit frame 0 = offline
    file frame 0 (UNVERIFIED on real exports: an offline that does not start at the edit's first
    record frame needs the stringout cuts instead)."""
    owner = np.full(n, -1)
    track = np.full(n, -10**6)
    for k, e in enumerate(edit.events):
        a, b = max(0, int(e.rec_in)), min(n, int(e.rec_out))
        if b > a:
            sel = np.arange(a, b)
            win = track[sel] <= e.track
            owner[sel[win]] = k
            track[sel[win]] = e.track
    shots, i = [], 0
    while i < n:
        j = i
        while j < n and owner[j] == owner[i]:
            j += 1
        if owner[i] >= 0:
            shots.append({"id": f"E{len(shots) + 1:04d}", "rec_in": i, "rec_out": j, "exclude": []})
        i = j
    return shots


def final_luma_and_copy(frames, transform, tmpdir: Path, ffmpeg, fps) -> tuple[np.ndarray, Path]:
    """All final frames at MATCH_WIDTH as offline code values: uint8 luma [N, h, w] for the
    mapping and a lossless FFV1 copy for the stringout analysis (missing frames = black)."""
    from akcommon.editorial.features import rgb_to_luma_u8
    if not frames.available:
        raise RuntimeError("the final has no readable frame")
    first = final_view(transform, frames.read(frames.available[0], width=MATCH_WIDTH))
    h, w = first.shape[:2]
    path = tmpdir / "final_small.mkv"
    proc = subprocess.Popen(
        [ffmpeg, "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb48le", "-s", f"{w}x{h}",
         "-r", str(fps), "-i", "pipe:0", "-c:v", "ffv1", "-pix_fmt", "gbrp16le", str(path)],
        stdin=subprocess.PIPE)
    have = set(frames.available)
    lumas = []
    for i in range(frames.count):
        v = final_view(transform, frames.read(i, width=MATCH_WIDTH)) if i in have \
            else np.zeros_like(first)
        lumas.append(rgb_to_luma_u8(v))
        proc.stdin.write((v * 65535 + 0.5).astype("<u2").tobytes())
    proc.stdin.close()
    if proc.wait():
        raise RuntimeError("ffmpeg could not write the final's small copy")
    return np.stack(lumas), path


def _fit_size(luma, size) -> np.ndarray:
    import cv2
    w, h = size
    if luma.shape[1:] == (h, w):
        return luma
    return np.stack([cv2.resize(x, (w, h), interpolation=cv2.INTER_AREA) for x in luma])


def fill_gaps(maps, off_shots, off_luma, fin_luma, dev) -> int:
    """Offline shots map_shots left unmapped (two offline shots inside one final 'shot' when a
    cut in the final was not detected, e.g. a jump cut within one take): search the final
    between the neighbours' mapped ranges with akcommon `match.fine_offset` (speed 1 diagonal,
    same score threshold). Returns how many were found."""
    from akcommon.editorial.match import ShotMatchParams, fine_offset
    p = ShotMatchParams()
    found = 0
    for i, (s, m) in enumerate(zip(off_shots, maps)):
        if m.offset is not None:
            continue
        prev = next((maps[j] for j in range(i - 1, -1, -1) if maps[j].offset is not None), None)
        nxt = next((maps[j] for j in range(i + 1, len(maps)) if maps[j].offset is not None), None)
        a = prev.rec_out + prev.offset if prev else 0
        b = nxt.rec_in + nxt.offset if nxt else len(fin_luma)
        if b - a < (s["rec_out"] - s["rec_in"]) // 2:
            continue
        scores, speed, _, _ = fine_offset(off_luma, fin_luma, s, (a, b), p, dev)
        if not scores:
            continue
        o = max(scores, key=scores.get)
        if scores[o] < p.min_score:
            continue
        m.offset, m.score, m.speed = o, scores[o], speed
        m.notes.append("found between its neighbours (no cut detected in the final there)")
        found += 1
    return found


# --- step 3: samples per shot ---------------------------------------------------------------
def holdout_at(res: dict, frame: int, size) -> np.ndarray:
    """Offline overlay mask (True = exclude) at a record frame, resized to size (w, h): text and
    burn-ins always; static overlays only while they cover at most STATIC_OVERLAY_MAX of the
    frame (akcommon marks a locked-off shot's static picture as a static overlay; a real logo
    or bug is small, and anything the final lacks is also caught by the alignment residual)."""
    from akcommon.editorial.holdout import resize_mask
    w, h = size
    for s in res.get("shots", []):
        if s["rec_in"] <= frame < s["rec_out"]:
            ho = (res.get("holdouts") or {}).get(s["id"])
            if ho is None:
                break
            m = ho.mask(frame, sources=("text", "burn_in"))
            st = ho.mask(frame, sources=("static_overlay",))
            if st.mean() <= STATIC_OVERLAY_MAX:
                m = m | st
            return resize_mask(m, (w, h))
    return np.zeros((h, w), bool)


def pick_frames(rec_in, rec_out, exclude, k, margin=2) -> list[int]:
    from akcommon.editorial.match import usable_frames
    ok = usable_frames(rec_in + margin, max(rec_in + margin + 1, rec_out - margin), exclude)
    if not len(ok):
        ok = np.arange(rec_in, rec_out)
    if len(ok) <= k:
        return [int(x) for x in ok]
    return [int(ok[i]) for i in np.linspace(0, len(ok) - 1, k).round().astype(int)]


def shot_pairs(ctx, frames, transform, prep, idx, rec_list, m, width) -> dict:
    """Decoded and aligned frame pairs of one mapped shot (cached on `prep`: offline.colour and
    offline.content share them): {off [K, oh, ow, 3] offline codes, fin_ref [K, ...] reference
    domain, fin_view (offline codes), hold [K, oh, ow] (overlays + matte + ignore regions,
    True = leave out), al (akcommon ShotAlignment), rec_list}. ShotSkip when it cannot be had."""
    key = (idx, tuple(rec_list), width)
    if key in prep.pairs:
        got = prep.pairs[key]
        if isinstance(got, ShotSkip):
            raise got
        return got
    try:
        prep.pairs[key] = _shot_pairs(ctx, frames, transform, prep, rec_list, m, width)
    except ShotSkip as e:
        prep.pairs[key] = e
        raise
    return prep.pairs[key]


def _shot_pairs(ctx, frames, transform, prep, rec_list, m, width) -> dict:
    from akcommon.editorial.align.shot import AlignParams, align_frames
    from . import matte as Mt
    off_path = prep.off_path
    off = []
    for r in rec_list:
        a = offline_frames(off_path, width, r, 1, ctx.ffmpeg_bin, ctx.ffprobe_bin)
        if not len(a):
            raise ShotSkip(f"offline frame {r} did not decode")
        off.append(a[0])
    off = np.stack(off)
    oh, ow = off.shape[1:3]
    fw = int(min(frames.width, round(width * frames.width / max(1, _off_native_width(off_path, ctx)))))
    fw = max(width, min(fw, 2 * width))
    fin_ref, fin_view = [], []
    for r in rec_list:
        i = m.del_frame(r)
        try:
            arr = frames.read(i, width=fw)
        except LookupError as e:
            raise ShotSkip(f"final frame {i}: {e}")
        ref = transform.final_to_ref(np.nan_to_num(arr[..., :3], nan=0.0, posinf=0.0, neginf=0.0))
        fin_ref.append(ref.astype(np.float32))
        fin_view.append(np.clip(transform.ref_to_offline_code(ref), 0, 1).astype(np.float32))
    fin_ref, fin_view = np.stack(fin_ref), np.stack(fin_view)
    excl = Mt.exclusion_mask((ow, oh), prep.matte, prep.declared, prep.ignore)
    hold = np.stack([holdout_at(prep.res, r, (ow, oh)) | excl for r in rec_list])
    al = align_frames(fin_view, off, holdout=hold, params=AlignParams(), device="cpu")
    return {"off": off, "fin_ref": fin_ref, "fin_view": fin_view, "hold": hold, "al": al,
            "rec_list": list(rec_list), "excluded_share": round(float(excl.mean()), 4)}


def shot_samples(pairs, transform, seed) -> tuple:
    """Aligned samples of one mapped shot: (f [N, 3] reference domain, o [N, 3] reference
    domain, src [N, 3] final view codes for the noise floor, align metrics)."""
    import cv2
    from akcommon.editorial.align.masks import resize_bool
    from akcommon.editorial.align.solve import footprint, warp_to_record
    off, fin_ref, fin_view, hold, al = (pairs[k] for k in ("off", "fin_ref", "fin_view", "hold", "al"))
    oh, ow = off.shape[1:3]
    if al.failed:
        raise ShotSkip("the final could not be aligned to the offline")
    rng = np.random.default_rng(seed)
    fs, os_, srcs = [], [], []
    k_blur = (BLUR, BLUR)
    src_size = (fin_ref.shape[2], fin_ref.shape[1])
    for k in range(len(off)):
        A = al.affine_px[k]
        if not np.isfinite(A).all():
            continue
        wf = warp_to_record(fin_ref[k], A, (ow, oh))
        wv = warp_to_record(fin_view[k], A, (ow, oh))
        bad = ~footprint(A, src_size, (ow, oh), margin_px=BLUR + 2)
        bad |= ~resize_bool(al.valid[k], (ow, oh)) | hold[k]
        if al.residual is not None:
            bad |= resize_bool(al.residual[k], (ow, oh))
        bad = cv2.dilate(bad.astype(np.uint8), np.ones((BLUR, BLUR), np.uint8)) > 0
        o_code = cv2.blur(off[k], k_blur)
        wf, wv = cv2.blur(wf, k_blur), cv2.blur(wv, k_blur)
        y = off[k] @ np.array([0.2126, 0.7152, 0.0722], np.float32)
        tex = np.sqrt(np.maximum(cv2.blur(y * y, k_blur) - cv2.blur(y, k_blur) ** 2, 0.0))
        ok = ~bad & (tex <= TEXTURE_MAX) & transform.valid_offline(o_code) & np.all(wf > 0, axis=-1)
        idx = np.flatnonzero(ok.ravel())
        if len(idx) > SAMPLES_PER_FRAME:
            idx = rng.choice(idx, SAMPLES_PER_FRAME, replace=False)
        fs.append(wf.reshape(-1, 3)[idx])
        os_.append(transform.offline_to_ref(o_code.reshape(-1, 3)[idx]))
        srcs.append(wv.reshape(-1, 3)[idx])
    if not fs or sum(len(x) for x in fs) < 500:
        raise ShotSkip("too few usable pixels after masking (overlays, matte, VFX, clipping)")
    met = al.metrics
    info = {"frames": len(off), "reg_error_px": met.get("reg_error_px_median"),
            "masked_share": met.get("masked_share"), "residual_share": met.get("residual_share"),
            "excluded_share": pairs["excluded_share"]}
    return np.concatenate(fs), np.concatenate(os_), np.concatenate(srcs), info


def shot_content(pairs, **kw) -> dict:
    """offline.content per shot (D42): edge_match on every aligned frame pair (the final warped
    onto the offline and seen in its code values; matte, overlays, ignore regions and the area
    outside the final's footprint left out) -> {share, frames [{frame, share, energy}], ...}.
    A shot that cannot be aligned has share 0 (nothing of the offline found)."""
    from akcommon.editorial.align.masks import resize_bool
    from akcommon.editorial.align.solve import footprint, warp_to_record
    from . import content as Ct
    off, fin_view, hold, al = (pairs[k] for k in ("off", "fin_view", "hold", "al"))
    oh, ow = off.shape[1:3]
    if al.failed:
        return {"share": 0.0, "aligned": False, "frames": []}
    src_size = (fin_view.shape[2], fin_view.shape[1])
    per = []
    for k in range(len(off)):
        A = al.affine_px[k]
        if not np.isfinite(A).all():
            continue
        wv = warp_to_record(fin_view[k], A, (ow, oh))
        use = footprint(A, src_size, (ow, oh), margin_px=2) & ~hold[k] \
            & resize_bool(al.valid[k], (ow, oh))                  # akcommon's own bars too
        r = Ct.edge_match(off[k], wv, use, **kw)
        r.pop("ncc", None)
        r["frame"] = pairs["rec_list"][k]
        per.append(r)
    share = Ct.shot_share(per)
    return {"share": None if share is None else round(share, 4), "aligned": True,
            "frames": [{"frame": x["frame"], "share": None if x["share"] is None else round(x["share"], 4),
                        "tiles": x["tiles_judged"], "tiles_matching": x["tiles_matching"]} for x in per],
            "reg_error_px": al.metrics.get("reg_error_px_median"),
            "excluded_share": pairs["excluded_share"]}


_OFF_W: dict = {}


def _off_native_width(path, ctx) -> int:
    if path not in _OFF_W:
        from akcommon.editorial import decode
        _OFF_W[path] = decode.probe(path, ffprobe=ctx.ffprobe_bin).width
    return _OFF_W[path]


# --- the run -------------------------------------------------------------------------------
@dataclass
class Settings:
    final_space: cs.Space
    offline_space: cs.Space
    final_space_source: str
    threshold_de: float = 2.5
    threshold_stops: float = 0.3
    spread_factor: float = 3.0
    floor_factor: float = 1.0
    neighbours: int = 2
    frames_per_shot: int = 8
    analysis_width: int = 640
    name_ratio: float = 0.6
    name_max_de: float = 2.0
    named_factor: float = 0.5
    residual_factor: float = 3.0


@dataclass
class Prepared:
    """What offline.colour and offline.content share in one run (cached, see prepare()): the
    offline (a temp copy for image sequences), its stringout analysis and shots, the mapping of
    offline shots onto the final, the matte, and the aligned frame pairs per shot."""
    tmp: object                      # tempfile.TemporaryDirectory holding the offline copy
    off_path: str
    off_first: int
    res: dict
    off_shots: list
    maps: list
    out: dict
    matte: dict | None
    declared: object = None
    ignore: list = field(default_factory=list)
    pairs: dict = field(default_factory=dict)


_PREP: dict = {}


def prepare(ctx, frames, transform: cs.Transform, analysis_width: int) -> Prepared:
    """The shared first steps (offline copy, matte, cuts, final scan, shot mapping), computed
    once per (final, offline, colour spaces, width) and kept for the other offline check of the
    same run (one entry; a new key releases the old one and its temp folder)."""
    off = ctx.inputs.offline
    key = (str(ctx.media.path), off["file"], off.get("offset"), off.get("edit"),
           ctx.inputs.edit, transform.final.name, transform.offline.name, analysis_width,
           repr(off.get("matte")), repr(off.get("ignore_regions")))
    if key in _PREP:
        return _PREP[key]
    for old in _PREP.values():
        old.tmp.cleanup()
    _PREP.clear()
    keep = tempfile.TemporaryDirectory(prefix="cmr_offline_src_")
    try:
        prep = _prepare(ctx, frames, transform, analysis_width, off, keep)
    except BaseException:
        keep.cleanup()
        raise
    _PREP[key] = prep
    return prep


def _prepare(ctx, frames, transform, analysis_width, off, keep) -> Prepared:
    from akcommon.editorial.match import map_shots
    from . import matte as Mt
    import torch
    # one torch thread: torch 2.8 (conda-forge CPU build) hit an INTERNAL ASSERT in boolean-mask
    # indexing (TensorAdvancedIndexing.cpp, thread_count_nonzero) inside akcommon's residual
    # masks on 2 of 8 surrogate runs with more threads; torch's share of the run is small
    torch.set_num_threads(1)
    tl = ctx.timeline
    out: dict = {"transform": {"final": transform.final.name, "offline": transform.offline.name}}
    with log.phase(LOG, "offline source"):
        off_path, off_first, out["offline_source"] = offline_copy(
            off, Path(keep.name), tl.fps, ctx.ffmpeg_bin, ctx.ffprobe_bin,
            max(2 * analysis_width, MATCH_WIDTH))
    with log.phase(LOG, "offline matte"):
        try:
            matte = Mt.detect_offline(off, analysis_width, ctx.ffmpeg_bin, ctx.ffprobe_bin)
        except Exception as e:       # no detection: declared bars and regions still apply
            LOG.warning("offline matte not detected: %s", e)
            matte = None
    out["matte"] = {"detected": matte, "declared": off.get("matte"),
                    "ignore_regions": off.get("ignore_regions") or []}
    with log.phase(LOG, "offline stringout"):
        res = stringout(off_path, ctx.ffmpeg_bin, ctx.ffprobe_bin, ctx.threads)
    n_off = int(res["frames"])
    off_shots = [{"id": s["id"], "rec_in": int(s["rec_in"]), "rec_out": int(s["rec_out"]),
                  "exclude": [list(x) for x in s.get("exclude") or []]} for s in res["shots"]]
    out["offline_cuts_from"] = "stringout"
    if off.get("edit"):
        try:
            shots = offline_shots_from_edit(ctx.inputs.read_edit("offline", tl.fps), n_off)
            if shots:
                off_shots, out["offline_cuts_from"] = shots, "offline edit"
        except Exception as e:     # an unreadable edit falls back to the picture cuts
            LOG.warning("offline edit not used: %s", e)
            out["offline_edit_error"] = str(e)
    elif ctx.inputs.edit and off.get("offset") is not None:
        # no edit of its own: the offline runs on the job edit's timeline (render frame number =
        # offline frame number + offset), so the job edit's cuts are its cuts too (the picture
        # stringout found extra cuts on a real offline: 28 shots where the edit has 20). Only
        # with a CONFIGURED offset: an assumed 0 places the cuts wrongly on an offline numbered
        # differently, and the stringout is what measures the offset then
        try:
            off_shots = offline_shots_from_job_edit(
                ctx.inputs.cuts(tl), n_off, off_first,
                ctx.media.sequence.first if ctx.media.kind == "sequence" else 0,
                off.get("offset") or 0, [x for s in off_shots for x in s["exclude"]])
            out["offline_cuts_from"] = "job edit"
        except Exception as e:     # an unusable edit falls back to the picture cuts
            LOG.warning("job edit not used for the offline cuts: %s", e)
            out["offline_edit_error"] = str(e)
    with tempfile.TemporaryDirectory(prefix="cmr_offline_") as tmp, log.phase(LOG, "final scan"):
        fin_luma, small = final_luma_and_copy(frames, transform, Path(tmp), ctx.ffmpeg_bin, tl.fps)
        if ctx.inputs.edit:
            fin_shots = final_shots_from_cuts(ctx.inputs.cuts(tl), frames.count)
            out["final_cuts_from"] = "job edit"
        else:
            r2 = stringout(small, ctx.ffmpeg_bin, ctx.ffprobe_bin, ctx.threads, holdout=False)
            fin_shots = [(int(s["rec_in"]), int(s["rec_out"])) for s in r2["shots"]]
            out["final_cuts_from"] = "stringout"
    off_luma = []
    for b in _reader(off_path, MATCH_WIDTH, None, None, ctx.ffmpeg_bin, ctx.ffprobe_bin).batches(32):
        from akcommon.editorial.features import rgb_to_luma_u8
        off_luma.append(rgb_to_luma_u8(b))
    off_luma = np.concatenate(off_luma)
    h, w = off_luma.shape[1:]
    fin_luma = _fit_size(fin_luma, (w, h))
    maps, minfo = map_shots(off_luma, fin_luma, off_shots, fin_shots, dev=torch.device("cpu"))
    gaps = fill_gaps(maps, off_shots, off_luma, fin_luma, torch.device("cpu"))
    final_first = ctx.media.sequence.first if ctx.media.kind == "sequence" else 0
    cfg = off.get("offset")
    out["offset"] = offset_verdict(measured_offsets(maps, off_first, final_first), cfg)
    placed = place_by_offset(maps, cfg, off_first, final_first, frames.count) if cfg is not None else 0
    out["mapping"] = {"offline_shots": len(off_shots), "final_shots": len(fin_shots),
                      "order_violations": len(minfo["order_violations"]), "found_between": gaps,
                      "placed_by_offset": placed,
                      "final_shots_not_found": [list(fin_shots[j]) for j in minfo["extra_del_shots"]]}
    return Prepared(keep, off_path, off_first, res, off_shots, maps, out, matte,
                    off.get("matte"), off.get("ignore_regions") or [])


def mapped_shots(frames, prep, k):
    """(index, offline shot, map, final range or None, skip reason or None, picked record
    frames) for every offline shot."""
    for idx, (s, m) in enumerate(zip(prep.off_shots, prep.maps)):
        if m.offset is None:
            yield idx, s, m, None, "not found in the final", []
            continue
        a = max(0, s["rec_in"] + m.offset)
        b = min(frames.count, s["rec_out"] + m.offset)
        if b <= a:
            yield idx, s, m, (a, b), "maps outside the final", []
            continue
        recs = [x for x in pick_frames(s["rec_in"], s["rec_out"], s["exclude"], k)
                if 0 <= x + m.offset < frames.count]
        yield idx, s, m, (a, b), None, recs


def run_content(ctx, frames, st: "Settings", **kw) -> dict:
    """offline.content (D42): per mapped shot the share of the offline's edges the render
    reproduces. -> {shots: [{shot, offline, final, share, ...}], matte, mapping, offset}."""
    transform = cs.Transform(st.final_space, st.offline_space)
    prep = prepare(ctx, frames, transform, st.analysis_width)
    out = {k: prep.out.get(k) for k in ("matte", "mapping", "offset", "transform",
                                        "offline_source", "offline_cuts_from",
                                        "final_cuts_from")}
    shots = []
    for idx, s, m, fin, skip, recs in mapped_shots(frames, prep, st.frames_per_shot):
        r = {"shot": idx + 1, "offline_frames": [s["rec_in"], s["rec_out"]],
             "final_frames": list(fin) if fin else None}
        shots.append(r)
        if skip:
            r["skip"] = skip
            continue
        if not m.confident:
            r["mapping_notes"] = list(m.notes) + ["mapping not confident"]
        try:
            with log.phase(LOG, f"shot {idx + 1} content"):
                r.update(shot_content(shot_pairs(ctx, frames, transform, prep, idx, recs, m,
                                                 st.analysis_width), **kw))
        except ShotSkip as e:
            r["skip"] = str(e)
        except Exception as e:     # one shot must not take the whole check down
            LOG.error("shot %d: content analysis failed", idx + 1, exc_info=True)
            r["skip"] = f"analysis failed: {type(e).__name__} (details in the log)"
    out["shots"] = shots
    return out


def run(ctx, frames, st: Settings) -> dict:
    """offline.colour: the whole analysis; returns {shots: [ShotResult], verdicts..., job...}."""
    import torch
    from akcommon.editorial.noise import combine_floors, shot_floor
    transform = cs.Transform(st.final_space, st.offline_space)
    prep = prepare(ctx, frames, transform, st.analysis_width)
    out = dict(prep.out)
    out["transform"] = {"final": st.final_space.name, "final_from": st.final_space_source,
                        "offline": st.offline_space.name}
    torch.set_num_threads(1)
    results: list[ShotResult] = []
    for idx, s, m, fin, skip, recs in mapped_shots(frames, prep, st.frames_per_shot):
        r = ShotResult(idx, (s["rec_in"], s["rec_out"]), fin)
        results.append(r)
        if skip:
            r.skip = skip
            continue
        if not m.confident:
            r.align["mapping_notes"] = list(m.notes) + ["mapping not confident"]
        try:
            with log.phase(LOG, f"shot {idx + 1} samples"):
                pairs = shot_pairs(ctx, frames, transform, prep, idx, recs, m, st.analysis_width)
                f, o, src, info = shot_samples(pairs, transform, seed=idx)
        except ShotSkip as e:
            r.skip = str(e)
            continue
        except Exception as e:     # one shot must not take the whole check down
            LOG.error("shot %d: analysis failed", idx + 1, exc_info=True)
            r.skip = f"analysis failed: {type(e).__name__} (details in the log)"
            continue
        r.align.update(info)
        r.samples = len(f)
        sf = F.ShotFit(s["id"], f, o).fit(transform)
        resid = transform.view_lab(o) - transform.view_lab(F.predict(sf.M, f))
        sf.floor = shot_floor(np.clip(src, 0, 1), resid, cell=FLOOR_CELL)
        r.fit = sf
    good = [r for r in results if r.fit is not None]
    floor = combine_floors([r.fit.floor for r in good if r.fit.floor])
    out["floor"] = floor.as_dict()
    out["shots"] = results
    nb = F.neighbour_scores(transform, [r.fit for r in good], st.neighbours) if len(good) >= 2 else []
    colours = [x["colour"] for x in nb]
    stops = [abs(x["stops"]) for x in nb]
    resid = [r.fit.residual_de for r in good]
    # robust baselines: the lower quartile, so that up to about half the shots may be bad
    base_c = float(np.percentile(colours, 25)) if colours else 0.0
    base_s = float(np.percentile(stops, 25)) if stops else 0.0
    thr_c = max(st.threshold_de, st.spread_factor * base_c, st.floor_factor * (floor.median or 0.0))
    thr_s = max(st.threshold_stops, st.spread_factor * base_s)
    thr_r = st.residual_factor * float(np.median(resid)) if len(resid) >= 3 else math.inf
    out["thresholds"] = {"colour_de": round(thr_c, 3), "exposure_stops": round(thr_s, 3),
                         "fit_residual_de": None if math.isinf(thr_r) else round(thr_r, 3),
                         "named_colour_de": round(st.named_factor * thr_c, 3)}
    work = st.final_space.primaries
    for r, x in zip(good, nb):
        ref = good[x["ref"]].fit.M
        ex = F.explain(transform, work, r.fit.f, r.fit.M, ref)
        named = F.name_confusion(ex, st.name_ratio, st.name_max_de)
        why = []
        # D9 refinement: a recognised confusion signature raises the detection's confidence,
        # so a named shot is reported from named_factor x the colour limit
        if x["colour"] > thr_c or (named and x["colour"] > st.named_factor * thr_c):
            why.append("colour")
        if abs(x["stops"]) > thr_s:
            why.append("exposure")
        if r.fit.residual_de > thr_r:
            why.append("fit")
        r.align["neighbours"] = {"colour_de": round(x["colour"], 3), "stops": round(x["stops"], 3),
                                 "per": x["per"], "shots": [good[j].index + 1 for j in x["neighbours"]],
                                 "reference_shot": good[x["ref"]].index + 1}
        r.align["breaks"] = why
        r.align["explain"] = ex
        r.align["named"] = named
        r.align["match"] = {"deviation": ex["none"], "balance": ex["balance"],
                            "best": (ex.get("best") or {}).get("key"),
                            "best_error": (ex.get("best") or {}).get("error")}
        if why:
            r.align["describe"] = F.describe(transform, r.fit.f, r.fit.M, ref)
    ident = np.concatenate([np.eye(3), np.zeros((3, 1))], axis=1)
    for r in good:    # informational per shot (D36 addendum): final vs offline as declared
        r.align["vs_offline"] = F.describe(transform, r.fit.f, r.fit.M, ident, view=True,
                                           o=r.fit.o, w=r.fit.weights)
    if good:          # whole job against the declared spaces (identity relationship expected)
        pool_f = np.concatenate([r.fit.f[:: max(1, len(r.fit.f) // 4000)] for r in good])
        pool_o = np.concatenate([r.fit.o[:: max(1, len(r.fit.f) // 4000)] for r in good])
        pool_w = np.concatenate([r.fit.weights[:: max(1, len(r.fit.f) // 4000)] for r in good])
        Mc = F.consensus(r.fit.M for r in good)
        ident = np.concatenate([np.eye(3), np.zeros((3, 1))], axis=1)
        ex = F.explain(transform, work, pool_f, Mc, ident)
        # named only against a scene-referred offline: a display offline's editorial look
        # (and our stand-in tone map) dominates the absolute relationship (surrogate: the
        # planted whole-job confusion ranked 4th of 18 candidates, offline/CLAUDE.md)
        named = None if st.offline_space.display else \
            F.name_confusion(ex, st.name_ratio, st.name_max_de)
        out["job"] = {"consensus": np.round(Mc, 4).tolist(), "explain": ex, "named": named,
                      "describe": F.describe(transform, pool_f, Mc, ident, view=True, o=pool_o,
                                          w=pool_w)}
    return out
