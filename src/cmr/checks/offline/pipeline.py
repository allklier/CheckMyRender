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


# --- OpenCV < 5 compatibility -------------------------------------------------------------
def ecc_compat() -> bool:
    """akcommon v0.1.1 align (solve.py:176, `ecc_refine`) calls cv2.findTransformECCWithMask(
    template, input, templateMask, inputMask, warp, motion, criteria, gaussFiltSize), which
    OpenCV 4.12 (the version cmr's conda env pins) does not have: it only has findTransformECC(
    template, input, warp, motion, criteria, inputMask, gaussFiltSize) whose mask is in INPUT
    coordinates (`help(cv2.findTransformECC)` on 4.12.0). When the function is missing, install
    a stand-in that maps the template (record) mask into input coordinates with the warm-start
    warp (ECC's warp maps template points to input points; cv2.warpAffine without
    WARP_INVERSE_MAP computes dst(x') = src(W^-1 x')) and passes it as inputMask. Approximate (the
    mask follows the start estimate, not each iteration); holdouts carry a margin. Remove when
    akcommon supports OpenCV 4 (akcommon candidate). Returns True when the stand-in is active."""
    import cv2
    if hasattr(cv2, "findTransformECCWithMask"):
        return False

    def find_ecc_with_mask(template, inp, template_mask, input_mask, warp, motion, criteria,
                           gauss=5):
        h, w = inp.shape[:2]
        mask = input_mask
        if template_mask is not None:
            m = cv2.warpAffine(template_mask, np.asarray(warp, np.float32)[:2], (w, h),
                               flags=cv2.INTER_NEAREST, borderMode=cv2.BORDER_CONSTANT,
                               borderValue=0)
            mask = m if mask is None else cv2.bitwise_and(m, mask)
        return cv2.findTransformECC(template, inp, warp, motion, criteria, mask, gauss)

    cv2.findTransformECCWithMask = find_ecc_with_mask
    LOG.info("OpenCV %s has no findTransformECCWithMask: using cmr's stand-in", cv2.__version__)
    return True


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


def shot_samples(ctx, frames, transform, off_path, res, rec_list, m, width, seed) -> tuple:
    """Aligned samples of one mapped shot: (f [N, 3] reference domain, o [N, 3] reference
    domain, src [N, 3] final view codes for the noise floor, align metrics)."""
    import cv2
    from akcommon.editorial.align.masks import resize_bool
    from akcommon.editorial.align.shot import AlignParams, align_frames
    from akcommon.editorial.align.solve import footprint, warp_to_record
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
    hold = np.stack([holdout_at(res, r, (ow, oh)) for r in rec_list])
    al = align_frames(fin_view, off, holdout=hold, params=AlignParams(), device="cpu")
    if al.failed:
        raise ShotSkip("the final could not be aligned to the offline")
    rng = np.random.default_rng(seed)
    fs, os_, srcs = [], [], []
    k_blur = (BLUR, BLUR)
    src_size = (fin_ref.shape[2], fin_ref.shape[1])
    for k in range(len(rec_list)):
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
        raise ShotSkip("too few usable pixels after masking (overlays, VFX, clipping)")
    met = al.metrics
    info = {"frames": len(rec_list), "reg_error_px": met.get("reg_error_px_median"),
            "masked_share": met.get("masked_share"), "residual_share": met.get("residual_share")}
    return np.concatenate(fs), np.concatenate(os_), np.concatenate(srcs), info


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


def run(ctx, frames, st: Settings) -> dict:
    """The whole analysis; returns {shots: [ShotResult], verdicts..., job...} for check.py."""
    from akcommon.editorial.match import map_shots
    from akcommon.editorial.noise import combine_floors, shot_floor
    import torch
    # one torch thread: torch 2.8 (conda-forge CPU build) hit an INTERNAL ASSERT in boolean-mask
    # indexing (TensorAdvancedIndexing.cpp, thread_count_nonzero) inside akcommon's residual
    # masks on 2 of 8 surrogate runs with more threads; torch's share of the run is small
    torch.set_num_threads(1)
    compat = ecc_compat()
    transform = cs.Transform(st.final_space, st.offline_space)
    off = ctx.inputs.offline
    off_path = off["file"]
    tl = ctx.timeline
    out: dict = {"transform": {"final": st.final_space.name, "final_from": st.final_space_source,
                               "offline": st.offline_space.name}, "ecc_compat": compat}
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
    out["mapping"] = {"offline_shots": len(off_shots), "final_shots": len(fin_shots),
                      "order_violations": len(minfo["order_violations"]), "found_between": gaps,
                      "final_shots_not_found": [list(fin_shots[j]) for j in minfo["extra_del_shots"]]}
    results: list[ShotResult] = []
    k = st.frames_per_shot
    for idx, (s, m) in enumerate(zip(off_shots, maps)):
        r = ShotResult(idx, (s["rec_in"], s["rec_out"]), None)
        results.append(r)
        if m.offset is None:
            r.skip = "not found in the final"
            continue
        a = max(0, s["rec_in"] + m.offset)
        b = min(frames.count, s["rec_out"] + m.offset)
        r.final = (a, b)
        if b <= a:
            r.skip = "maps outside the final"
            continue
        if not m.confident:
            r.align["mapping_notes"] = list(m.notes) + ["mapping not confident"]
        recs = [x for x in pick_frames(s["rec_in"], s["rec_out"], s["exclude"], k)
                if 0 <= x + m.offset < frames.count]
        try:
            with log.phase(LOG, f"shot {idx + 1} samples"):
                f, o, src, info = shot_samples(ctx, frames, transform, off_path, res, recs, m,
                                               st.analysis_width, seed=idx)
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
    if good:          # whole job against the declared spaces (identity relationship expected)
        pool_f = np.concatenate([r.fit.f[:: max(1, len(r.fit.f) // 4000)] for r in good])
        Mc = F.consensus(r.fit.M for r in good)
        ident = np.concatenate([np.eye(3), np.zeros((3, 1))], axis=1)
        ex = F.explain(transform, work, pool_f, Mc, ident)
        # named only against a scene-referred offline: a display offline's editorial look
        # (and our stand-in tone map) dominates the absolute relationship (surrogate: the
        # planted whole-job confusion ranked 4th of 18 candidates, offline/CLAUDE.md)
        named = None if st.offline_space.display else \
            F.name_confusion(ex, st.name_ratio, st.name_max_de)
        out["job"] = {"consensus": np.round(Mc, 4).tolist(), "explain": ex, "named": named,
                      "describe": F.describe(transform, pool_f, Mc, ident)}
    return out
