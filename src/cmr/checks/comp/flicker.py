"""Matte flicker measures for `inputs.matte_stability` (D43): numpy + OpenCV array code on the
job's matte alone (no cmr imports beyond comp.core helpers, so the validator runs the same
functions). Detail and validation: CLAUDE.md in this folder, "inputs.matte_stability".

Every frame of a run of 1..`max_run` consecutive frames is compared with the run's two ANCHORS
(the frame before and the frame after the run), both warped onto it with the matte's own DIS flow
anchor -> anchor (the run frames are not used for the flow: a flicker cannot bend it), placed
at the frame's fraction of the way (linear motion over the run assumed). A pixel flickers when it
lies above BOTH warped anchors or below BOTH (signed distance to the nearer one, `both_sides`); a
run flickers when all its frames deviate in the same direction (the smallest deviation counts).
A monotone change (an element entering or leaving, a fade) lies between its anchors and gives 0.
The references also include the anchors UNMOVED (a held frame, stuttering motion, is not
flicker). Trust is lowered where the flow is unreliable: the warped anchors disagree or the
flow does not reproduce one anchor from the other (`consistency`), content comes from outside
the frame (half a tile at the frame edge is not judged), and areas near fast motion or frames in
turmoil (`motion_frac`, `motion_reach`, `frame_motion_frac`; motion from the anchor flow, which
does not use the frame under test). Frames are compared on a 1 px pre-blurred copy (bilinear
warps blur fine hair detail).

Kinds (one frame/run analysis, four outputs):
  global  - the matte's median opacity ratio against each warped anchor (whole-matte or
            whole-element pulse), percent opacity;
  local   - the signed deviation minus the global part, averaged over about a tile (Gaussian
            sigma = tile / 3.5), percent alpha: a blob or tile that dips/pops on 1-3 frames;
  soft    - mean |deviation| over semi-transparent pixels (0.05 < alpha < 0.95 in the anchors)
            nearby, 1-frame runs, percent alpha: noisy hair, motion blur, soft edges;
  pumping - periodic oscillation of the matte's opacity LEVEL (cumulative motion-compensated
            frame-to-frame opacity ratio, detrended), periods 2..`max_period`, percent amplitude.
And a timing defect, not flicker:
  hold    - a run of 1..`max_hold` frames (near) identical to the frame before it while the
            matte moves clearly before AND after the run in the same direction (a repeated
            frame / stutter: the matte stops following the picture); score = the motion per
            frame that was expected, percent of the width. Pair change, see `hold_candidates`.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from .core import Region, warp

KINDS = ("global", "local", "soft", "pumping")
FINDING_KINDS = KINDS + ("hold",)


@dataclass
class FlickerCfg:
    max_run: int = 3               # runs of 1..max_run frames against their anchors
    tile: int = 64                 # native px: local averaging scale (Gaussian sigma tile / 3.5)
    scale: float = 1.0             # native px per working px (set by the caller)
    flow_width: int = 960          # px: DIS flow on a box-reduced copy this wide
    flow_preset: int = 2           # cv2.DISOPTICAL_FLOW_PRESET_MEDIUM
    preblur: float = 1.0           # working px: Gaussian on every frame before comparing
    envelope_frac: float = 0.0     # local: anchors' min/max within this x width (0 = pointwise)
    soft_unc: bool = False         # soft: subtract the flow uncertainty (it holds the anchors' own
                                   # noise, so it hides the noise being measured)
    consistency: float = 1.0       # deviation must exceed this x the warped anchors' disagreement
    support: float = 0.1           # alpha: pixels that belong to the matte for the global ratio
    min_support_px: int = 64       # working px: fewer = no global value for that frame
    global_min_tiles: float = 4.0  # global: a matte smaller than this many tiles has no global
                                   # value (an element entering; a small element's pulse is local)
    motion_frac: float = 0.02      # local/soft x 1 / (1 + (m / m0)^4), m0 = this x the matte
                                   # width, m = tile-scale motion to/from the neighbours
    motion_reach: float = 0.08     # the largest motion within this x width counts
    frame_motion_frac: float = 0.04  # x 1 / (1 + (p95 frame motion / (this x width))^4)
    soft_lo: float = 0.05
    soft_hi: float = 0.95
    min_soft_share: float = 0.15   # soft: share of soft pixels near a point to measure it there
    min_region_tiles: float = 0.25  # local/soft regions smaller than this many tiles are dropped
    keep_pixels: bool = False      # region pixel lists in native px (red matte only)
    max_period: int = 24           # pumping: longest period searched (frames)
    min_cycles: float = 3.0        # pumping: at least this many periods inside the window
    window: int = 64               # pumping: analysis window (frames), hop window / 2
    peak_share: float = 0.4        # pumping: the peak's share of the residual power (period band)
    max_hold: int = 4              # hold: longest run of repeated frames (longer = a still matte)
    hold_ratio: float = 0.2        # hold: run change < this x the smaller neighbouring change
    hold_min_change: float = 0.002  # hold: neighbouring changes below this (alpha) = no motion
    hold_min_cos: float = 0.5      # hold: motion before and after must point the same way
    hold_window: int = 8           # hold: pairs each side whose 75th percentile also bounds the
                                   # reference (a flicker next to the run inflates its neighbours)
    thresholds: dict = field(default_factory=lambda: dict(THRESHOLDS))


# Defaults per kind (score units: percent opacity / alpha); set on the surrogate validation
# (CLAUDE.md "inputs.matte_stability").
THRESHOLDS = {"global": 2.0, "local": 6.0, "soft": 5.0, "pumping": 1.5, "hold": 0.1}
# hold: expected motion (the matte's median edge motion before the run, and after it) in percent
# of the matte width per frame (0.1 = 1.9 px at 1920, 4.1 px at 4096)


# --- flow and anchors ----------------------------------------------------------------------
def flow_alpha(a_from, a_to, cfg: FlickerCfg):
    """Dense flow (working px) mapping each pixel of `a_from` to its place in `a_to`: OpenCV DIS
    (calc(I0, I1, flow), 8-bit single channel) on the alpha scaled to its own peak, box-reduced to
    `flow_width`, upsampled."""
    import cv2
    H, W = a_from.shape
    s = min(1.0, cfg.flow_width / W)
    a8 = (np.clip(a_from / _peak(a_from), 0, 1) * 255).astype(np.uint8)
    b8 = (np.clip(a_to / _peak(a_to), 0, 1) * 255).astype(np.uint8)
    if s < 1:
        size = (int(round(W * s)), int(round(H * s)))
        a8 = cv2.resize(a8, size, interpolation=cv2.INTER_AREA)
        b8 = cv2.resize(b8, size, interpolation=cv2.INTER_AREA)
    f = cv2.DISOpticalFlow_create(cfg.flow_preset).calc(a8, b8, None)
    if s < 1:
        f = cv2.resize(f, (W, H), interpolation=cv2.INTER_LINEAR) / s
    return f


def _inside(flow, margin=1):
    """Pixels whose flow target lies inside the frame by `margin` px: content entering across
    the frame edge has no anchor, and DIS is weak at the border."""
    H, W = flow.shape[:2]
    x = np.arange(W, dtype=np.float32)[None, :] + flow[..., 0]
    y = np.arange(H, dtype=np.float32)[:, None] + flow[..., 1]
    return (x >= margin) & (x <= W - 1 - margin) & (y >= margin) & (y <= H - 1 - margin)


def _peak(a):
    """The matte's 99th percentile over its support (min 0.05): each frame is brought to full
    level before the flow, so a fade does not break DIS's brightness constancy."""
    v = a[::4, ::4]
    v = v[v > 0.02]
    return max(float(np.percentile(v, 99)), 0.05) if v.size else 1.0


def anchors_at(a_p, a_n, flow, tau):
    """The two anchors warped onto the frame at fraction tau (0 < tau < 1) between them."""
    return warp(a_p, -tau * flow), warp(a_n, (1.0 - tau) * flow)


def both_sides(a, *refs):
    """Signed distance of `a` to the nearest of the reference values when it lies above all of
    them (+) or below all (-); 0 when it lies between (a monotone change)."""
    lo = np.minimum.reduce(refs)
    hi = np.maximum.reduce(refs)
    return np.where(a < lo, a - lo, np.where(a > hi, a - hi, 0.0)).astype(np.float32)


def beyond_envelope(a, wp, wn, cfg: FlickerCfg):
    """Like both_sides, against each anchor's local ENVELOPE (min / max within a square of
    radius `envelope_frac` x width): a dip must lie below every value either anchor has nearby,
    a pop above. A fast small object (a car, a hand) that the flow missed is then explained by
    its own value a few px away; a dip inside a solid area is not."""
    import cv2
    r = max(1, int(round(cfg.envelope_frac * a.shape[1])))
    ker = np.ones((2 * r + 1, 2 * r + 1), np.uint8)
    lo = np.minimum(cv2.erode(wp, ker), cv2.erode(wn, ker))
    hi = np.maximum(cv2.dilate(wp, ker), cv2.dilate(wn, ker))
    return np.where(a < lo, a - lo, np.where(a > hi, a - hi, 0.0)).astype(np.float32)


def shrink_by(d, unc):
    """Signed deviation reduced by an uncertainty (never past 0)."""
    return (np.sign(d) * np.maximum(np.abs(d) - unc, 0.0)).astype(np.float32)


def run_min(maps):
    """Combine the per-frame signed deviations of one run: the run counts only where every frame
    deviates in the same direction; magnitude = the smallest."""
    if len(maps) == 1:
        return maps[0]
    st = np.stack(maps)
    pos, neg = (st > 0).all(0), (st < 0).all(0)
    mag = np.abs(st).min(0)
    return np.where(pos, mag, np.where(neg, -mag, 0.0)).astype(np.float32)


def global_ratio(a, wp, wn, unc, cfg: FlickerCfg):
    """(signed both-sides global opacity deviation, ratio to the previous anchor, ratio to the
    next anchor): medians of a / anchor over the matte's support where the flow is trusted (both
    anchors > `support`, uncertainty < 0.05). Nones when that area is too small."""
    sup = (np.minimum(wp, wn) > cfg.support) & (unc < 0.05)
    if int(sup.sum()) < max(cfg.min_support_px, cfg.global_min_tiles * (cfg.tile / cfg.scale) ** 2):
        # too small for a global verdict; the ratios still serve the soft level matching (a
        # faint element early in a fade) when there are some pixels
        sup = (np.minimum(wp, wn) > 0.02) & (unc < 0.05)
        if int(sup.sum()) < cfg.min_support_px:
            return None, None, None
        return None, float(np.median(a[sup] / wp[sup])), float(np.median(a[sup] / wn[sup]))
    rp = float(np.median(a[sup] / wp[sup]))
    rn = float(np.median(a[sup] / wn[sup]))
    gp, gn = rp - 1.0, rn - 1.0
    g = np.sign(gp) * min(abs(gp), abs(gn)) if gp * gn > 0 else 0.0
    return float(g), rp, rn


def level_ratio(x, y, cfg: FlickerCfg) -> float:
    """Median x / y over pixels where both are > `support` (1.0 when there are too few): the
    global opacity ratio between two aligned mattes, divided out before they are compared (so a
    fade is not read as a flow failure)."""
    lo = min(cfg.support, 0.5 * _peak(x), 0.5 * _peak(y))      # faint mattes (early in a fade)
    m = (x > lo) & (y > lo)
    if int(m.sum()) < cfg.min_support_px:
        return 1.0
    return float(np.median(x[m] / y[m]))


# --- per run ------------------------------------------------------------------------------
def analyse_run(alphas, cfg: FlickerCfg, flow=None):
    """alphas = [anchor p, run frame 1..w, anchor n] (working res, float32). -> dict with
    `g` (run global deviation, signed fraction; every run frame must deviate the same way),
    `maps` [w signed local deviations of the frame with the global part divided out, reduced by
    the uncertainty], `soft` (1-frame runs: (distance to the nearer anchor - uncertainty, soft mask);
    each anchor scaled to this frame's opacity level first),
    `ratio` (median ratio of the first run frame to anchor p, for the level series).
    Uncertainty = `consistency` x (|warped anchors' difference| + the round-trip error of the
    flow: anchor n brought back onto anchor p, moved to this frame; both after dividing out the
    anchors' global opacity ratio, so a fade is not uncertain): where the flow failed
    (motion too large or not linear, occlusion) the expectation is weak."""
    a_p, a_n = alphas[0], alphas[-1]
    run = alphas[1:-1]
    w = len(run)
    if flow is None:
        flow = flow_alpha(a_p, a_n, cfg)
    back = warp(a_n, flow)
    k = level_ratio(a_p, back, cfg)                 # anchors' opacity ratio (a fade: != 1)
    rt = np.abs(a_p - k * back)
    edge = max(1, int(round(0.5 * cfg.tile / cfg.scale)))      # half a tile at the frame edge
    per, gs, ratio = [], [], None
    for j, a in enumerate(run):
        tau = (j + 1) / (w + 1)
        wp, wn = anchors_at(a_p, a_n, flow, tau)
        unc = cfg.consistency * (np.abs(wp - k * wn) + warp(rt, -tau * flow))
        # content that comes from outside the frame (entering across the edge) has no anchor
        ins = _inside(-tau * flow, edge) & _inside((1.0 - tau) * flow, edge)
        unc = np.where(ins, unc, 1.0)
        g, rp, rn = global_ratio(a, wp, wn, unc, cfg)
        gs.append(g)
        if j == 0:
            ratio = rp
        per.append((a, wp, wn, unc, tau, rp or 1.0, rn or 1.0, ins))
    if any(g is None for g in gs) or not (all(g > 0 for g in gs) or all(g < 0 for g in gs)):
        g_run = 0.0
    else:
        g_run = float(np.sign(gs[0]) * min(abs(g) for g in gs))
    devs, soft = [], None
    for a, wp, wn, unc, tau, rp, rn, ins in per:
        ac = a / (1.0 + g_run)                     # the global part divided out
        if cfg.envelope_frac > 0:
            devs.append(shrink_by(beyond_envelope(ac, wp, wn, cfg), unc))
        else:
            # references: both warped anchors AND both anchors as they are (unmoved): a frame
            # that holds (a duplicate, stuttering motion) equals an unmoved anchor and is not
            # flicker even though linear motion would have moved it
            devs.append(shrink_by(both_sides(ac, wp, wn, a_p, a_n), unc))
        if w == 1:
            # shape residual: each anchor brought to THIS frame's opacity level first (a fade
            # or this frame's own global change does not count), distance to the NEARER one
            # (a flickering neighbour does not count); the unmoved anchors count too (holds)
            d = np.minimum.reduce([np.abs(a - wp * rp), np.abs(a - wn * rn),
                                   np.abs(a - a_p * rp), np.abs(a - a_n * rn)])   # + holds
            mask = (np.minimum(wp, wn) > cfg.soft_lo) & (np.maximum(wp, wn) < cfg.soft_hi) & ins
            soft = (np.maximum(d - (unc if cfg.soft_unc else 0.0), 0.0).astype(np.float32), mask)
    S = run_min(devs)
    return {"g": g_run, "maps": [S] * w, "soft": soft, "ratio": ratio, "w": w, "flow": flow}


def smooth(x, cfg: FlickerCfg):
    import cv2
    sig = max(0.8, cfg.tile / cfg.scale / 3.5)
    return cv2.GaussianBlur(x.astype(np.float32), (0, 0), sig)


def local_map(S, cfg):
    """Tile-scale mean of the signed deviation (alpha units)."""
    return smooth(S, cfg)


def soft_map(res, softmask, cfg):
    """Mean residual (|a - expectation| - uncertainty) over the soft pixels near each point
    (alpha units); 0 where fewer than `min_soft_share` of the pixels nearby are soft."""
    sm = smooth(softmask.astype(np.float32), cfg)
    q = smooth(res * softmask, cfg) / np.maximum(sm, 1e-6)
    return np.where(sm >= cfg.min_soft_share, q, 0.0).astype(np.float32)


# --- regions --------------------------------------------------------------------------------
def regions_of(frame, m, thr_alpha, kind, cfg: FlickerCfg, feats=None, signed=True):
    """Regions of a tile-scale map: seeds |m| >= thr, grown to |m| >= thr / 2 (hysteresis, one
    sign per region when signed), boxes in NATIVE px. score = 100 x peak |m| (percent alpha)."""
    import cv2
    from .core import hysteresis
    out = []
    mags = [(1, m), (-1, -m)] if signed else [(0, m)]
    tile_px = (cfg.tile / cfg.scale) ** 2
    for sign, v in mags:
        cand = hysteresis(v >= thr_alpha / 2, v >= thr_alpha)
        if not cand.any():
            continue
        n, lab, stats, _ = cv2.connectedComponentsWithStats(cand.astype(np.uint8), connectivity=8)
        for k in range(1, n):
            x, y, w, h, npx = (int(q) for q in stats[k])
            if npx < cfg.min_region_tiles * tile_px:
                continue
            sub = lab[y:y + h, x:x + w] == k
            peak = float(v[y:y + h, x:x + w][sub].max())
            s = cfg.scale
            bbox = [int(np.floor(x * s)), int(np.floor(y * s)), int(np.ceil(w * s)), int(np.ceil(h * s))]
            f = {"sign": "dip" if sign < 0 else ("pop" if sign > 0 else "noise"),
                 "peak_alpha": round(peak, 4), "area_tiles": round(npx / tile_px, 2)}
            if feats:
                f.update(feats)
            ys = xs = None
            if cfg.keep_pixels:
                ys, xs = _native_pixels(sub, x, y, s)
            out.append(Region(frame, bbox, int(round(npx * s * s)), round(100 * peak, 3),
                              round(100 * peak, 3), {"kind": kind, **f}, {}, ys, xs))
    return out


def _native_pixels(sub, x, y, s):
    import cv2
    if s == 1:
        ys, xs = np.nonzero(sub)
        return (ys + y).astype(np.int32), (xs + x).astype(np.int32)
    h, w = sub.shape
    big = cv2.resize(sub.astype(np.uint8), (max(1, int(round(w * s))), max(1, int(round(h * s)))),
                     interpolation=cv2.INTER_NEAREST)
    ys, xs = np.nonzero(big)
    return (ys + int(round(y * s))).astype(np.int32), (xs + int(round(x * s))).astype(np.int32)


def support_box(a, cfg: FlickerCfg):
    """Native bbox of the matte's support (alpha > support) or None."""
    ys, xs = np.nonzero(a > cfg.support)
    if not len(ys):
        return None
    s = cfg.scale
    x0, y0 = int(np.floor(xs.min() * s)), int(np.floor(ys.min() * s))
    return [x0, y0, int(np.ceil((xs.max() + 1) * s)) - x0, int(np.ceil((ys.max() + 1) * s)) - y0]


def _preblur(a, cfg: FlickerCfg):
    import cv2
    return cv2.GaussianBlur(a, (0, 0), cfg.preblur) if cfg.preblur > 0 else a


# --- one segment (consecutive frames, one shot, no gap) ---------------------------------------
def analyse_segment(frames, read, cfg: FlickerCfg):
    """frames = consecutive frame numbers of one shot with a matte each; read(f) -> working-res
    alpha (float32, clipped by the caller). -> dict(regions [core.Region per kind], series {frame:
    {coverage, mean, soft, ratio, g, soft_jitter}}, pumping [events]). soft_jitter = mean soft
    residual over all soft pixels of the frame (alpha units). Runs need both anchors inside the
    segment; the first and last frame have no verdict."""
    thr = {k: cfg.thresholds[k] / 100.0 for k in KINDS}
    buf = {}
    series = {}
    best_g = {}                 # frame -> (|g|, g, w)
    best_local = {}             # frame -> (map, w-of-best) signed
    soft = {}                   # frame -> soft map
    supports = {}
    n = len(frames)

    def get(f):
        if f not in buf:
            a = read(f)
            # stats on the matte as read; comparisons on a slightly blurred copy: bilinear warps
            # by sub-pixel shifts blur fine detail (hair strands), which a sharp frame then
            # differs from
            buf[f] = _preblur(a, cfg)
            series[f] = {"coverage": round(float((a > 0.5).mean()), 6),
                         "mean": round(float(a.mean()), 6),
                         "soft": round(float(((a > cfg.soft_lo) & (a < cfg.soft_hi)).mean()), 6)}
            supports[f] = support_box(a, cfg)
        return buf[f]

    regions = []
    mot = {}                    # frame -> motion per frame (working px), from its anchor flow
    change = [None] * n         # change[i] = pair change frames[i - 1] -> frames[i] (hold)
    for i in range(1, n - 1):
        f = frames[i]
        for q in ((i, i + 1) if i == n - 2 else (i,)):
            change[q] = pair_change(get(frames[q - 1]), get(frames[q]), cfg)
            series[frames[q]]["change"] = None if change[q] is None else round(change[q], 6)
        for w in range(1, cfg.max_run + 1):
            if i + w >= n:
                break
            seq = [get(frames[k]) for k in range(i - 1, i + w + 1)]
            res = analyse_run(seq, cfg)
            if w == 1:
                # motion of frame f from the flow f-1 -> f+1 (frame f itself not used: a flicker
                # bends a flow computed through it, DIS "explains" a dip by pulling content in)
                fl = res["flow"]
                mot[f] = (0.5 * np.hypot(fl[..., 0], fl[..., 1])).astype(np.float32)
                series[f]["ratio"] = None if res["ratio"] is None else round(res["ratio"], 6)
                series[f]["g"] = round(res["g"], 6)
                soft[f] = soft_map(*res["soft"], cfg)
                sr, sm = res["soft"]
                series[f]["soft_jitter"] = round(float(sr[sm].mean()), 6) if sm.sum() >= \
                    cfg.min_support_px else None
            for j in range(w):
                fj = frames[i + j]
                if abs(res["g"]) > best_g.get(fj, (0.0,))[0]:
                    best_g[fj] = (abs(res["g"]), res["g"], w)
                lm = local_map(res["maps"][j], cfg)
                if fj in best_local:
                    old, ow = best_local[fj]
                    pick = np.abs(lm) > np.abs(old)
                    best_local[fj] = (np.where(pick, lm, old), np.where(pick, w, ow).astype(np.uint8))
                else:
                    best_local[fj] = (lm, np.full(lm.shape, w, np.uint8))
        # frame f is final once every run containing it has been analysed (runs start <= f)
        regions += _frame_regions(f, best_local.pop(f), soft.pop(f, None), best_g.pop(f, None),
                                  supports, cfg, thr, mot.pop(f))
        buf.pop(frames[i - 1], None)
    pumping = pumping_events(frames, series, supports, cfg)
    holds = []
    for s, k in hold_candidates(change, cfg):
        ev = hold_motion([_preblur(read(frames[q]), cfg) for q in (s - 2, s - 1, s + k - 1, s + k)],
                         cfg)
        if ev is None:
            continue
        ev.update(first=frames[s], last=frames[s + k - 1], held=frames[s - 1], run=k,
                  before=frames[s - 2], after=frames[s + k],
                  change_ratio=round(max(change[s:s + k]) / min(change[s - 1], change[s + k]), 4),
                  bbox=supports.get(frames[s - 1]) or support_box(read(frames[s - 1]), cfg))
        holds.append(ev)
    return {"regions": regions, "series": series, "pumping": pumping, "holds": holds}


def motion_factor(mot, cfg: FlickerCfg):
    """Per pixel 1 / (1 + (m / m0)^4): m = the largest tile-mean motion (native px per frame,
    from the flow previous -> next frame, which does not use the frame itself) within
    `motion_reach` x width, m0 = `motion_frac` x width.
    An area near something that moves fast (an element passing through, a pan, traffic) changes
    in place for reasons the anchor flow cannot follow (DIS on the matte fails beyond a few % of
    the width over 2-4 frames, and where it fails it reports SMALL flow, so the neighbourhood's
    motion counts); flicker is change WITHOUT motion. A whole-frame factor on the frame's 95th
    percentile motion (`frame_motion_frac`) covers frames in turmoil, where DIS fails in large
    parts of the frame."""
    import cv2
    h, w = mot.shape
    t = max(1, int(round(cfg.tile / cfg.scale)))
    bh, bw = -(-h // t), -(-w // t)
    pad = np.zeros((bh * t, bw * t), np.float32)
    pad[:h, :w] = mot
    blocks = pad.reshape(bh, t, bw, t).mean(axis=(1, 3))
    r = max(0, int(round(cfg.motion_reach * w / t)))
    if r:
        blocks = cv2.dilate(blocks, np.ones((2 * r + 1, 2 * r + 1), np.uint8))
    m = np.repeat(np.repeat(blocks, t, 0), t, 1)[:h, :w] * cfg.scale
    m0 = cfg.motion_frac * w * cfg.scale
    # a frame in turmoil (fast pan, a large element rushing through): trusted less everywhere
    mf = float(np.percentile(mot, 95)) * cfg.scale
    ff = 1.0 / (1.0 + (mf / (cfg.frame_motion_frac * w * cfg.scale)) ** 4)
    return (ff / (1.0 + (m / m0) ** 4)).astype(np.float32), m


def _frame_regions(f, local, softm, g, supports, cfg, thr, mot=None):
    out = []
    if g is not None and g[0] >= thr["global"] and supports.get(f):
        out.append(Region(f, supports[f], 0, round(100 * g[0], 3), round(100 * g[0], 3),
                          {"kind": "global", "sign": "dip" if g[1] < 0 else "pop",
                           "opacity_change": round(g[1], 4), "run_frames": int(g[2])}, {}))
    lm, wmap = local
    fac, m = motion_factor(mot, cfg) if mot is not None else (1.0, None)
    loc = regions_of(f, lm * fac, thr["local"], "local", cfg)
    for r in loc:
        x, y, w, h = (int(round(v / cfg.scale)) for v in r.bbox)
        sub = wmap[y:y + max(h, 1), x:x + max(w, 1)]
        r.features["run_frames"] = int(np.bincount(sub.ravel()).argmax()) if sub.size else 1
        if m is not None:
            r.features["motion_px"] = round(float(np.median(m[y:y + max(h, 1), x:x + max(w, 1)])), 2)
    out += loc
    if softm is not None:
        # soft flicker where no local (coherent) flicker was found
        mask = np.abs(lm) >= thr["local"] / 2
        srs = regions_of(f, np.where(mask, 0.0, softm) * fac, thr["soft"], "soft", cfg, signed=False)
        for r in srs:
            if m is not None:
                x, y, w, h = (int(round(v / cfg.scale)) for v in r.bbox)
                r.features["motion_px"] = round(float(np.median(m[y:y + max(h, 1), x:x + max(w, 1)])), 2)
        out += srs
    return out


# --- pumping (periodic opacity level) -----------------------------------------------------------
def level_series(frames, series):
    """Cumulative log2 opacity level from the frame-to-frame ratios (motion-compensated, robust
    median), one value per frame with a ratio; frames without one keep the previous level."""
    lv, cur = [], 0.0
    for f in frames:
        r = series.get(f, {}).get("ratio")
        if r is not None and r > 0:
            cur += float(np.log2(r))
        lv.append(cur)
    return np.array(lv, np.float64)


def periodic_peak(x, max_period, min_cycles):
    """Linear-detrended x: (period, amplitude, share of residual power at that frequency incl. its
    two neighbour bins) of the strongest periodogram peak with 2 <= period <= max_period and at
    least `min_cycles` periods in len(x). None when there is no such bin."""
    n = len(x)
    t = np.arange(n)
    r = x - np.polyval(np.polyfit(t, x, 1), t)
    X = np.fft.rfft(r)
    p = np.abs(X) ** 2
    k = np.arange(len(p))
    with np.errstate(divide="ignore"):
        per = np.where(k > 0, n / np.maximum(k, 1), np.inf)
    ok = (per >= 2) & (per <= max_period) & (k >= min_cycles)
    if not ok.any():
        return None
    kk = int(k[ok][np.argmax(p[ok])])
    total = float(p[1:].sum())
    if total <= 0:
        return None
    share = float(p[max(1, kk - 1):kk + 2].sum()) / total
    amp = 2.0 * abs(X[kk]) / n
    if kk == n / 2:
        amp /= 2
    return n / kk, float(amp), share


def pumping_events(frames, series, supports, cfg: FlickerCfg):
    """Windows of the level series with a periodic opacity oscillation: amplitude (percent
    opacity, from log2 level) >= the pumping threshold and peak share >= `peak_share`.
    Overlapping hit windows with periods within 25 % merge. -> [{first, last, period, amplitude,
    share}]"""
    n = len(frames)
    if n < 8:
        return []
    lv = level_series(frames, series)
    win = min(n, cfg.window)
    starts = list(range(0, max(1, n - win + 1), max(1, win // 2)))
    if starts[-1] + win < n:
        starts.append(n - win)
    hits = []
    for s in starts:
        res = periodic_peak(lv[s:s + win], cfg.max_period, cfg.min_cycles)
        if res is None:
            continue
        period, amp, share = res
        amp_pct = 100 * (2 ** amp - 1)
        if amp_pct >= cfg.thresholds["pumping"] and share >= cfg.peak_share:
            hits.append({"first": frames[s], "last": frames[s + win - 1], "period": round(period, 2),
                         "amplitude": round(amp_pct, 3), "share": round(share, 3)})
    merged = []
    for h in hits:
        m = merged[-1] if merged else None
        if m and h["first"] <= m["last"] and abs(h["period"] - m["period"]) <= 0.25 * m["period"]:
            m["last"] = h["last"]
            if h["amplitude"] > m["amplitude"]:
                m.update(period=h["period"], amplitude=h["amplitude"], share=h["share"])
        else:
            merged.append(dict(h))
    return merged


# --- hold / stutter (a timing defect, not flicker) ----------------------------------------------
def pair_change(x, y, cfg: FlickerCfg):
    """Mean |x - k y| (alpha) over the pixels where either frame is > `soft_lo` (None when fewer
    than `min_support_px`), k = `level_ratio` (an opacity change, a fade, is divided out): how
    much the matte's SHAPE changed from one frame to the next."""
    m = np.maximum(x, y) > cfg.soft_lo
    if int(m.sum()) < cfg.min_support_px:
        return None
    return float(np.abs(x - level_ratio(x, y, cfg) * y)[m].mean())


def hold_candidates(change, cfg: FlickerCfg, ratio=None, min_change=None):
    """Runs of pairs s..s+k-1 (pair q = frame q-1 -> frame q; 1 <= k <= `max_hold`) whose change
    is below `hold_ratio` x the reference = the smaller change of the pairs just before (s-1) and
    after (s+k), both >= `hold_min_change`, and at most the 75th percentile of the pairs within
    `hold_window` around the run (with >= 4 of them; a dip or pop next to the run makes its
    neighbour pairs large, the window shows the shot's usual change); frames s..s+k-1 then
    repeat frame s-1. Only the maximal run
    qualifies (inside a longer run the neighbour pair is itself small). Needs frame s-2 (pair
    s-1). -> [(s, k)] non-overlapping. Also used on the render's own changes (`ratio`)."""
    ratio = cfg.hold_ratio if ratio is None else ratio
    lo = cfg.hold_min_change if min_change is None else min_change
    n = len(change)
    out, s = [], 2
    while s < n - 1:
        hit = None
        for k in range(1, cfg.max_hold + 1):
            if s + k >= n:
                break
            run = change[s:s + k]
            b, a = change[s - 1], change[s + k]
            if any(c is None for c in run) or b is None or a is None:
                break
            ref = min(a, b)
            win = [c for c in change[max(1, s - cfg.hold_window):s] +
                   change[s + k:s + k + cfg.hold_window] if c is not None]
            if len(win) >= 4:
                ref = min(ref, float(np.percentile(win, 75)))
            if min(a, b) >= lo and max(run) < ratio * ref:
                hit = k
                break
            if max(run) >= ratio * b:
                break               # a longer run's reference is <= b: none can qualify
        if hit:
            out.append((s, hit))
            s += hit + 1
        else:
            s += 1
    return out


def hold_motion(quad, cfg: FlickerCfg):
    """quad = [frame s-2, s-1 (the held frame), s+k-1 (its last repeat), s+k] (working res,
    pre-blurred). Velocity before the run = -flow(s-1 -> s-2), after = flow(s+k-1 -> s+k), both on
    the held frame's edge pixels (0.05 < a < 0.95; else its support). A hold needs the matte to
    move clearly before and after (90th percentile of the edge speed >= the `hold` threshold,
    percent of the width: a key or matte with mostly still edges and one moving element still
    counts) in the same direction (median cosine over the edge pixels that move >= the threshold
    both times >= `hold_min_cos`: a reversal of motion, a hand turning back, has a still pair at
    its turning point). -> {expected_pct, expected_px, after_px,
    direction_cos} or None."""
    b2, b1, h, a1 = quad
    vb = -flow_alpha(b1, b2, cfg)
    va = flow_alpha(h, a1, cfg)
    m = (b1 > cfg.soft_lo) & (b1 < cfg.soft_hi)
    if int(m.sum()) < cfg.min_support_px:
        m = b1 > cfg.support
        if int(m.sum()) < cfg.min_support_px:
            return None
    sb = np.hypot(vb[..., 0], vb[..., 1])[m]
    sa = np.hypot(va[..., 0], va[..., 1])[m]
    exp_px = float(np.percentile(sb, 90)) * cfg.scale
    aft_px = float(np.percentile(sa, 90)) * cfg.scale
    thr = cfg.thresholds.get("hold", THRESHOLDS["hold"]) / 100 * b1.shape[1] * cfg.scale
    if exp_px < thr or aft_px < thr:
        return None
    mv = (sb * cfg.scale >= thr) & (sa * cfg.scale >= thr)
    if not mv.any():
        return None
    dot = (vb[..., 0] * va[..., 0] + vb[..., 1] * va[..., 1])[m][mv]
    cos = float(np.median(dot / np.maximum(sb[mv] * sa[mv], 1e-6)))
    if cos < cfg.hold_min_cos:
        return None
    return {"expected_pct": round(100 * exp_px / (b1.shape[1] * cfg.scale), 3),
            "expected_px": round(exp_px, 2), "after_px": round(aft_px, 2),
            "direction_cos": round(cos, 3)}


def picture_change(x, y):
    """Mean |x - y| of two render frames' luminance, compressed v / (1 + |v|) so linear EXR and
    0..1 video both land in 0..1 (render-side test of a matte hold)."""
    return float(np.abs(x - y).mean())


def picture_lum(rgb):
    v = np.nan_to_num(np.asarray(rgb, np.float32)).mean(axis=-1)
    return v / (1.0 + np.abs(v))


def render_state(lums, run, ratio):
    """lums = render luminance (picture_lum) of frames before, held, the run's `run` frames,
    after. "holds" when the render repeats over the same run (the run test of `hold_candidates`
    with `ratio`: the matte then follows the picture), "still" when the render does not change
    at all around the run, else "moves"."""
    ch = [None] + [picture_change(lums[q - 1], lums[q]) for q in range(1, len(lums))]
    if max(ch[1:]) < 1e-6:
        return "still"
    hit = (2, run) in hold_candidates(ch, FlickerCfg(max_hold=run), ratio=ratio, min_change=1e-9)
    return "holds" if hit else "moves"
