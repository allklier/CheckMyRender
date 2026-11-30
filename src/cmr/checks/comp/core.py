"""Comp edge detectors (D37): the array code, independent of the check plumbing so that the
surrogate validation (tests/comp) runs the same functions. numpy + OpenCV only; imported
lazily by the checks (analysis tier). Detail and measurements: CLAUDE.md in this folder.

Measuring domain: every detector works on LINEAR luminance in log2 stops (`stops()`):
EXR = as stored (scene-linear), movie frames = linearised with a fixed transfer (`transfer`
param, default bt1886 = 2.4 gamma; slog3, srgb and linear selectable). A local extremum ("a dip
below both sides") is the same under any monotone transform, so detection does not depend on
the transfer; depths in stops do (the double-premultiply depth cap assumes linear light).
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

LUMA = np.array([0.2126, 0.7152, 0.0722], np.float32)
LOG_FLOOR = 2.0 ** -9          # linear floor before log2 (about 0.002: shadows compress)
# double premultiply C = a^2 F + (1 - a) B dips at most 25 % below the lower side in linear
# light (F = B, a = 0.5): log2(1 / 0.75) = 0.415 stop. Deeper dips are not this defect.
DOUBLE_PREMULT_MAX_STOPS = float(np.log2(4.0 / 3.0))


# --- encoding ------------------------------------------------------------------------------
def to_linear(rgb, transfer: str):
    """Encoded RGB -> linear RGB (float32). transfer: linear | bt1886 | srgb | slog3."""
    x = np.asarray(rgb, np.float32)
    if transfer == "linear":
        return x
    if transfer == "bt1886":
        return np.clip(x, 0, None) ** 2.4
    if transfer == "srgb":
        x = np.clip(x, 0, None)
        return np.where(x <= 0.04045, x / 12.92, ((x + 0.055) / 1.055) ** 2.4).astype(np.float32)
    if transfer == "slog3":
        c = x * 1023.0
        hi = (10.0 ** ((c - 420.0) / 261.5)) * 0.19 - 0.01
        lo = (c - 95.0) * 0.01125 / (171.2102946929 - 95.0)
        return np.where(c >= 171.2102946929, hi, lo).astype(np.float32)
    raise ValueError(f"unknown transfer {transfer!r}")


def stops(rgb_linear):
    """Linear RGB -> log2 luminance (float32 [h, w]); NaN/Inf -> floor."""
    y = np.asarray(rgb_linear, np.float32)[..., :3] @ LUMA
    y = np.nan_to_num(y, nan=0.0, posinf=0.0, neginf=0.0)
    return np.log2(np.maximum(y, 0) + LOG_FLOOR).astype(np.float32)


def noise_sigma(L, bins: int = 8):
    """Per-pixel noise estimate in stops: robust sigma (1.4826 x MAD) of a 3x3 high-pass,
    per luminance level (quantile bins; log noise grows in the shadows). Returns an array
    shaped like L (the bin's sigma at each pixel), floored at 0.004 stop."""
    import cv2
    hp = L - cv2.blur(L, (3, 3))
    edges = np.quantile(L[::4, ::4], np.linspace(0, 1, bins + 1)[1:-1])
    idx = np.digitize(L, edges)
    sig = np.empty(bins, np.float32)
    sub_idx, sub_hp = idx[::2, ::2].ravel(), np.abs(hp[::2, ::2]).ravel()
    for b in range(bins):
        v = sub_hp[sub_idx == b]
        sig[b] = 1.4826 * np.median(v) * 1.5 if v.size else 0.02   # 1.5: 3x3 high-pass gain
    return np.maximum(sig, 0.004)[idx]


# --- regions -------------------------------------------------------------------------------
@dataclass
class Region:
    frame: int
    bbox: list               # [x, y, w, h] native pixels
    npx: int
    score: float             # final score (raw x factors)
    raw: float               # score before the context factors
    features: dict = field(default_factory=dict)
    factors: dict = field(default_factory=dict)
    ys: object = None         # pixel rows/cols (for the red matte), int32
    xs: object = None


MAX_BOX = 256      # px: a component larger than this is cut into tiles (one local box each)


def hysteresis(weak, strong):
    """Pixels of the 8-connected components of `weak` that contain a `strong` pixel."""
    import cv2
    n, lab = cv2.connectedComponents(weak.astype(np.uint8), connectivity=8)
    keep = np.zeros(n, bool)
    keep[np.unique(lab[strong & weak])] = True
    keep[0] = False
    return keep[lab]


def components(mask, min_px: int, bridge: int = 3, max_box: int = MAX_BOX):
    """Connected components of a bool mask after closing gaps of `bridge` px (8-connected);
    components wider or taller than `max_box` are cut into max_box tiles so that every region
    has a local box. Yields (bbox, bool mask of the ORIGINAL pixels inside the box, npx)."""
    import cv2
    m8 = mask.astype(np.uint8)
    joined = cv2.morphologyEx(m8, cv2.MORPH_CLOSE, np.ones((bridge, bridge), np.uint8)) \
        if bridge > 1 else m8
    n, lab, stats, _ = cv2.connectedComponentsWithStats(joined, connectivity=8)
    for k in range(1, n):
        x, y, w, h, _a = (int(v) for v in stats[k])
        sub = (lab[y:y + h, x:x + w] == k) & mask[y:y + h, x:x + w]
        for ty in range(0, h, max_box):
            for tx in range(0, w, max_box):
                t = sub[ty:ty + max_box, tx:tx + max_box]
                npx = int(t.sum())
                if npx < min_px:
                    continue
                ys, xs = np.nonzero(t)
                y0, y1, x0, x1 = ys.min(), ys.max() + 1, xs.min(), xs.max() + 1
                yield (x + tx + int(x0), y + ty + int(y0), int(x1 - x0), int(y1 - y0)), \
                    t[y0:y1, x0:x1], npx


# --- dark / bright fringe -------------------------------------------------------------------
@dataclass
class FringeCfg:
    kernel: int = 7            # closing/opening diameter: fringes narrower than this (px)
    z: float = 4.0             # pixel: dip depth / noise sigma (seed)
    presmooth: float = 0.0     # px Gaussian before the top-hats (off: line_sigma does it)
    line_sigma: float = 1.2    # px Gaussian over the top-hat response before the z
    z_low: float = 2.0         # pixel: hysteresis, weaker pixels joined to a seed (continuity)
    min_stops: float = 0.04    # pixel: absolute depth floor
    overshoot_ratio: float = 0.5   # opposite top-hat within 2 px vs depth: sharpening when
    #                                the region's median ratio >= 1.5 x this (factor 0.05), clean
    #                                below 0.5 x this (factor 1), linear between
    min_px: int = 40           # region size floor (fringes are long lines)
    clutter_win: int = 31
    clutter_ref: float = 0.12  # candidate density of an isolated 3 px line in the window
    z_cap: float = 10.0        # region strength saturates: a very clean deep line is no likelier
    bridge: int = 5            # fragments closer than this (px) form one region
    depth_slack: float = 0.06  # stops allowed above the physical depth limit (noise, sampling)
    size_cap_px: int = 2048    # size term saturates (a 256 px tile of a 4-8 px wide line)


def premult_depth_limit(q, sign):
    """Largest dip (sign -1) or bump (+1) in stops that a premultiply error can make between
    two sides whose linear ratio is q >= 1 (higher / lower side). Dark, C = a^2 F + (1 - a) B:
    the dip below the lower side is deepest with the element on the brighter side, 1 / (4 q)
    relative (q = 1: 25 % = 0.415 stop). Bright, C = F + (1 - a) B on the matte's support:
    up to F + B, i.e. log2(1 + 1 / q) above the higher side (q = 1: 1 stop)."""
    q = np.maximum(np.asarray(q, np.float32), 1.0)
    if sign < 0:
        return -np.log2(1.0 - 1.0 / (4.0 * q))
    return np.log2(1.0 + 1.0 / q)


def null_z(x, L, bins: int = 8):
    """Self-calibrated z of a response map x: per luminance level (quantile bins of L),
    (x - median) / (1.4826 MAD) over the whole frame; most pixels are no defect, so the frame
    itself is the null distribution (grain and texture included)."""
    edges = np.quantile(L[::4, ::4], np.linspace(0, 1, bins + 1)[1:-1])
    idx = np.digitize(L, edges)
    si, sx = idx[::2, ::2].ravel(), x[::2, ::2].ravel()
    med = np.zeros(bins, np.float32)
    sd = np.ones(bins, np.float32)
    for b in range(bins):
        v = sx[si == b]
        if v.size:
            med[b] = np.median(v)
            sd[b] = max(1.4826 * float(np.median(np.abs(v - med[b]))), 1e-3)
    return ((x - med[idx]) / sd[idx]).astype(np.float32)


def fringe_regions(frame: int, L, sign: int, cfg: FringeCfg, sigma=None, band_dist=None):
    """Thin extrema along edges. sign -1 = dark fringe (black top-hat: dip below both sides),
    +1 = bright fringe (white top-hat). The top-hat is averaged over `line_sigma` (a line
    gains, grain does not) and turned into a z against the frame's own distribution.
    Returns (regions, pixel score map z)."""
    import cv2
    if cfg.presmooth > 0:
        L = cv2.GaussianBlur(L, (0, 0), cfg.presmooth)
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (cfg.kernel, cfg.kernel))
    closed = cv2.morphologyEx(L, cv2.MORPH_CLOSE, k)
    opened = cv2.morphologyEx(L, cv2.MORPH_OPEN, k)
    bt, wt = closed - L, L - opened            # dark dip depth, bright bump height (stops)
    depth, other = (bt, wt) if sign < 0 else (wt, bt)
    ds = cv2.GaussianBlur(depth, (0, 0), cfg.line_sigma)
    os_ = cv2.GaussianBlur(other, (0, 0), cfg.line_sigma)
    z = null_z(ds, L)
    q = np.exp2(cv2.dilate(L, k) - closed) if sign < 0 else np.exp2(opened - cv2.erode(L, k))
    near_other = cv2.dilate(os_, np.ones((5, 5), np.uint8))
    ok = ds >= cfg.min_stops
    cand = hysteresis(ok & (z >= cfg.z_low), ok & (z >= cfg.z))
    zmap = np.where(near_other >= cfg.overshoot_ratio * ds, 0, z).astype(np.float32)
    dens = cv2.blur(cand.astype(np.float32), (cfg.clutter_win, cfg.clutter_win))
    out = []
    for (x, y, w, h), sub, npx in components(cand, cfg.min_px, cfg.bridge):
        zz = np.minimum(z[y:y + h, x:x + w][sub], cfg.z_cap)
        dd = depth[y:y + h, x:x + w][sub]
        lim = premult_depth_limit(q[y:y + h, x:x + w][sub], sign)
        clutter = float(dens[y:y + h, x:x + w][sub].mean())
        dsr = ds[y:y + h, x:x + w][sub]
        core_px = dsr >= np.percentile(dsr, 50)            # the line's core, not its flanks
        over_ratio = float(np.median(near_other[y:y + h, x:x + w][sub][core_px])) / \
            max(float(np.median(dsr[core_px])), 1e-6)
        f = {"z_median": round(float(np.median(zz)), 3), "depth_stops": round(float(np.median(dd)), 4),
             "depth_p90": round(float(np.percentile(dd, 90)), 4), "px": npx,
             "clutter": round(clutter, 4), "limit_stops": round(float(np.median(lim)), 4),
             "overshoot_ratio": round(over_ratio, 3)}
        raw = float(np.median(zz)) * np.sqrt(min(npx, cfg.size_cap_px) / cfg.min_px)
        fac = {"clutter": round(1.0 / (1.0 + (max(0.0, clutter - cfg.clutter_ref) / cfg.clutter_ref) ** 2), 4),
               "overshoot": round(float(np.clip(1.0 - (over_ratio - cfg.overshoot_ratio / 2)
                                                / cfg.overshoot_ratio, 0.05, 1.0)), 4)}
        over = float(np.median(np.maximum(0.0, dd - lim - cfg.depth_slack)))
        fac["depth"] = round(float(np.exp(-(over / 0.1) ** 2)), 4)
        if band_dist is not None:
            md = float(np.median(band_dist[y:y + h, x:x + w][sub]))
            f["matte_dist_px"] = round(md, 2)
            fac["matte"] = round(matte_factor(md), 4)
        score = raw * float(np.prod(list(fac.values())))
        ys, xs = np.nonzero(sub)
        out.append(Region(frame, [int(x), int(y), int(w), int(h)], npx, round(score, 3),
                          round(raw, 3), f, fac, (ys + y).astype(np.int32), (xs + x).astype(np.int32)))
    return out, zmap


# --- premultiply model (needs the element's matte) ------------------------------------------
@dataclass
class ModelCfg:
    sigma: float = 4.0         # px: side levels F (a > 0.98) and B (a < 0.02) by normalised blur
    block: int = 32            # px: blocks along the band
    min_band_px: int = 20      # band pixels per block
    k_min: float = 0.35        # |median k| a block needs (clean ~0, double premult -1)
    min_px: int = 40
    bridge: int = 9
    z_cap: float = 10.0


def premult_k(rgb_linear, alpha, sigma=4.0):
    """Per-pixel premultiply factor k on the matte's band (0.1 < a < 0.9): with F, B the
    final's luminance just inside (a > 0.98) and just outside (a < 0.02) the element,
    k = (C - a F - (1 - a) B) / (a (1 - a) F). A correct premultiplied over gives k ~ 0, a
    doubled premultiply (C = a^2 F + (1 - a) B) k = -1, a missing premultiply (C = F + (1 - a) B)
    k = 1 / a >= 1. Returns (k, valid band mask)."""
    import cv2
    a = np.asarray(alpha, np.float32)
    if a.ndim == 3:
        a = a[..., 0]
    Y = np.nan_to_num(np.asarray(rgb_linear, np.float32)[..., :3] @ LUMA)
    mi, mo = (a > 0.98).astype(np.float32), (a < 0.02).astype(np.float32)
    wi, wo = cv2.GaussianBlur(mi, (0, 0), sigma), cv2.GaussianBlur(mo, (0, 0), sigma)
    F = cv2.GaussianBlur(Y * mi, (0, 0), sigma) / np.maximum(wi, 1e-6)
    B = cv2.GaussianBlur(Y * mo, (0, 0), sigma) / np.maximum(wo, 1e-6)
    band = (a > 0.1) & (a < 0.9) & (wi > 0.02) & (wo > 0.02)
    den = a * (1 - a) * np.maximum(F, LOG_FLOOR * 4)
    k = np.where(band, (Y - a * F - (1 - a) * B) / np.maximum(den, 1e-9), 0).astype(np.float32)
    return k, band


def model_regions(frame: int, rgb_linear, alpha, sign: int, cfg: ModelCfg):
    """Band stretches whose premultiply factor k is off (dark: median k <= -k_min, bright:
    >= +k_min): `band_stat_regions` on `premult_k`."""
    k, band = premult_k(rgb_linear, alpha, cfg.sigma)
    return band_stat_regions(frame, k, band, sign, cfg, "k")


def band_stat_regions(frame: int, stat, band, sign: int, cfg: ModelCfg, name: str):
    """Matte-model regions: blocks of the band whose median statistic is >= k_min in the
    `sign` direction, joined into regions. Score = min(t, z_cap) x sqrt(px / min_px) x the
    matte's near gain (on the band by construction); t = |median| over its robust standard
    error (MAD, effective n = px / 4 for neighbour correlation)."""
    H, W = band.shape
    mask = np.zeros_like(band)
    b = cfg.block
    for y in range(0, H, b):
        for x in range(0, W, b):
            m = band[y:y + b, x:x + b]
            if m.sum() < cfg.min_band_px:
                continue
            if sign * float(np.median(stat[y:y + b, x:x + b][m])) >= cfg.k_min:
                mask[y:y + b, x:x + b] |= m
    out = []
    for (x, y, w, h), sub, npx in components(mask, cfg.min_px, cfg.bridge):
        kk = stat[y:y + h, x:x + w][sub]
        med = float(np.median(kk))
        se = 1.4826 * float(np.median(np.abs(kk - med))) / np.sqrt(max(npx / 4.0, 1.0)) + 0.02
        t = abs(med) / se
        raw = min(t, cfg.z_cap) * float(np.sqrt(npx / cfg.min_px))
        f = {"source": "matte_model", f"{name}_median": round(med, 3), "t": round(t, 2), "px": npx}
        fac = {"matte": MATTE_NEAR_GAIN}
        ys, xs = np.nonzero(sub)
        out.append(Region(frame, [int(x), int(y), int(w), int(h)], npx, round(raw * MATTE_NEAR_GAIN, 3),
                          round(raw, 3), f, fac, (ys + y).astype(np.int32), (xs + x).astype(np.int32)))
    return out


def fringe_frame(frame: int, rgb_linear, sign: int, cfg: FringeCfg, mcfg: ModelCfg,
                 alphas=None):
    """All fringe regions of one frame: dips/bumps from the picture alone (with the mattes'
    distance factor when mattes are given) plus, per matte, the premultiply-model regions;
    merged where they touch. `alphas`: list of [h, w] mattes (or None / [])."""
    L = stops(rgb_linear)
    dist = band_distance(alphas)
    dip, _ = fringe_regions(frame, L, sign, cfg, band_dist=dist)
    if not alphas:
        return dip
    model = []
    for a in alphas:
        k, band = premult_k(rgb_linear, a, mcfg.sigma)
        model += band_stat_regions(frame, k, band, sign, mcfg, "k")
        for r in dip:          # the model on the region's own band pixels confirms or vetoes
            on = band[r.ys, r.xs]
            if r.factors.get("matte", 0) > 1.0 and on.sum() >= 10:
                kmed = float(np.median(k[r.ys, r.xs][on]))
                r.features["k_on_region"] = round(kmed, 3)
                if sign * kmed < mcfg.k_min / 2:
                    r.factors["matte"] = MODEL_VETO
                    r.score = round(r.raw * float(np.prod(list(r.factors.values()))), 3)
    return merge_sources(dip, model)


def band_distance(alphas):
    """Distance to the nearest partial-alpha band over several mattes (None without mattes)."""
    if not alphas:
        return None
    d = matte_distance(alphas[0])
    for a in alphas[1:]:
        d = np.minimum(d, matte_distance(a))
    return d


def merge_sources(dip, model, pad: int = 4):
    """One frame: a model region absorbs the dip regions whose boxes touch it (pixels joined,
    score = the higher, the other source's score kept in the features)."""
    rest = list(dip)
    out = []
    for m in model:
        absorbed = [d for d in rest if _near(m.bbox, d.bbox, pad)]
        for d in absorbed:
            rest.remove(d)
        if absorbed:
            best = max(absorbed, key=lambda d: d.score)
            m.features["dip_score"] = best.score
            m.features["dip_depth_stops"] = best.features.get("depth_stops")
            ys = np.concatenate([m.ys] + [d.ys for d in absorbed])
            xs = np.concatenate([m.xs] + [d.xs for d in absorbed])
            m.ys, m.xs = ys, xs
            x0, y0, x1, y1 = int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1
            m.bbox, m.npx = [x0, y0, x1 - x0, y1 - y0], int(len(ys))
            m.score = max(m.score, best.score)
        out.append(m)
    return out + rest


# --- spill -------------------------------------------------------------------------------
SPILL_HUES = {"green": ("g", 1), "magenta": ("g", -1), "blue": ("b", 1)}


@dataclass
class SpillCfg:
    kernel: int = 9            # px: spill bands narrower than this
    line_sigma: float = 1.2
    z: float = 4.0
    z_low: float = 2.0
    min_stops: float = 0.03    # smoothed chroma excess floor (stops)
    min_px: int = 60
    bridge: int = 5
    z_cap: float = 10.0
    edge_stops_px: float = 0.08    # luminance gradient that counts as an edge (stops / px)
    clutter_win: int = 31
    clutter_ref: float = 0.15
    k_min: float = 0.08        # matte model: chroma residual a block needs (stops)
    size_cap_px: int = 2048
    pair_ratio: float = 0.5    # complementary ridge within 3 px vs this one: factor 1 below
    #                            0.25, 0.05 above 0.75 (chromatic aberration, sharpening)


def chroma(rgb_linear):
    """(green excess, blue excess) in stops: log2 G - mean(log2 R, log2 B) and
    log2 B - mean(log2 R, log2 G)."""
    x = np.log2(np.maximum(np.nan_to_num(np.asarray(rgb_linear, np.float32)[..., :3]), 0) + LOG_FLOOR)
    r, g, b = x[..., 0], x[..., 1], x[..., 2]
    return g - 0.5 * (r + b), b - 0.5 * (r + g)


def spill_regions(frame: int, rgb_linear, cfg: SpillCfg, hues=("green", "blue", "magenta"),
                  alphas=None):
    """Thin chroma ridges toward a spill hue that sit on a luminance edge. Per hue: white
    (green, blue) or black (magenta) top-hat of the chroma-excess map, line-averaged, z
    against the frame per luminance level, hysteresis, regions; factors: edge (share of the
    region next to a luminance edge), clutter, matte distance. With mattes also the model
    (band chroma vs the mix of the two sides, `spill_residual`)."""
    import cv2
    L = stops(rgb_linear)
    gx, bx = chroma(rgb_linear)
    maps = {"g": gx, "b": bx}
    gl = cv2.GaussianBlur(L, (0, 0), 1.0)
    grad = np.hypot(cv2.Sobel(gl, cv2.CV_32F, 1, 0, ksize=3), cv2.Sobel(gl, cv2.CV_32F, 0, 1, ksize=3)) / 8.0
    near_edge = cv2.dilate((grad >= cfg.edge_stops_px).astype(np.uint8), np.ones((7, 7), np.uint8)) > 0
    dist = band_distance(alphas)
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (cfg.kernel, cfg.kernel))
    out = []
    for hue in hues:
        ch, sign = SPILL_HUES[hue]
        c = maps[ch]
        wt = c - cv2.morphologyEx(c, cv2.MORPH_OPEN, k)
        bt = cv2.morphologyEx(c, cv2.MORPH_CLOSE, k) - c
        th, opp = (wt, bt) if sign > 0 else (bt, wt)
        ds = cv2.GaussianBlur(th, (0, 0), cfg.line_sigma)
        # chromatic aberration and sharpening of a coloured edge put the complementary hue
        # right next to it (green/magenta, blue/yellow); spill is one-sided
        near_opp = cv2.dilate(cv2.GaussianBlur(opp, (0, 0), cfg.line_sigma), np.ones((7, 7), np.uint8))
        z = null_z(ds, L)
        ok = ds >= cfg.min_stops
        cand = hysteresis(ok & (z >= cfg.z_low), ok & (z >= cfg.z))
        dens = cv2.blur(cand.astype(np.float32), (cfg.clutter_win, cfg.clutter_win))
        for (x, y, w, h), sub, npx in components(cand, cfg.min_px, cfg.bridge):
            sl = (slice(y, y + h), slice(x, x + w))
            zz = np.minimum(z[sl][sub], cfg.z_cap)
            clutter = float(dens[sl][sub].mean())
            edge = float(near_edge[sl][sub].mean())
            dsr = ds[sl][sub]
            core_px = dsr >= np.percentile(dsr, 50)
            pair = float(np.median(near_opp[sl][sub][core_px])) / max(float(np.median(dsr[core_px])), 1e-6)
            f = {"hue": hue, "z_median": round(float(np.median(zz)), 3), "pair_ratio": round(pair, 3),
                 "shift_stops": round(float(np.median(th[sl][sub])), 4), "px": npx,
                 "clutter": round(clutter, 4), "edge_share": round(edge, 3)}
            raw = float(np.median(zz)) * np.sqrt(min(npx, cfg.size_cap_px) / cfg.min_px)
            fac = {"clutter": round(1.0 / (1.0 + (max(0.0, clutter - cfg.clutter_ref) / cfg.clutter_ref) ** 2), 4),
                   "edge": round(min(1.0, edge / 0.6) ** 2, 4),
                   "pair": round(float(np.clip(1.0 - (pair - cfg.pair_ratio / 2) / cfg.pair_ratio, 0.05, 1.0)), 4)}
            if dist is not None:
                md = float(np.median(dist[sl][sub]))
                f["matte_dist_px"] = round(md, 2)
                fac["matte"] = round(matte_factor(md), 4)
            ys, xs = np.nonzero(sub)
            out.append(Region(frame, [int(x), int(y), int(w), int(h)], npx,
                              round(raw * float(np.prod(list(fac.values()))), 3), round(raw, 3), f, fac,
                              (ys + y).astype(np.int32), (xs + x).astype(np.int32)))
    if alphas:
        mcfg = ModelCfg(k_min=cfg.k_min, min_px=cfg.min_px)
        model = []
        for a in alphas:
            res, band = spill_residual(rgb_linear, a, mcfg.sigma)
            for hue in hues:
                ch, sign = SPILL_HUES[hue]
                for r in band_stat_regions(frame, res[ch], band, sign, mcfg, "chroma"):
                    r.features["hue"] = hue
                    model.append(r)
        out = [r for hue in hues for r in merge_sources(
            [q for q in out if q.features["hue"] == hue], [m for m in model if m.features["hue"] == hue])]
    return out


def spill_residual(rgb_linear, alpha, sigma=4.0):
    """Chroma of the final on the band (0.1 < a < 0.9) minus the chroma of the correct mix
    a F + (1 - a) B of the two sides (per channel, sides by normalised blur as premult_k):
    {"g": green-excess residual, "b": blue-excess residual} (stops) and the band mask."""
    import cv2
    a = np.asarray(alpha, np.float32)
    if a.ndim == 3:
        a = a[..., 0]
    C = np.nan_to_num(np.asarray(rgb_linear, np.float32)[..., :3])
    mi, mo = (a > 0.98).astype(np.float32), (a < 0.02).astype(np.float32)
    wi, wo = cv2.GaussianBlur(mi, (0, 0), sigma), cv2.GaussianBlur(mo, (0, 0), sigma)
    F = cv2.GaussianBlur(C * mi[..., None], (0, 0), sigma) / np.maximum(wi, 1e-6)[..., None]
    B = cv2.GaussianBlur(C * mo[..., None], (0, 0), sigma) / np.maximum(wo, 1e-6)[..., None]
    E = a[..., None] * F + (1 - a[..., None]) * B
    band = (a > 0.1) & (a < 0.9) & (wi > 0.02) & (wo > 0.02)
    g1, b1 = chroma(C)
    g0, b0 = chroma(E)
    return {"g": np.where(band, g1 - g0, 0), "b": np.where(band, b1 - b0, 0)}, band


# --- context factors ----------------------------------------------------------------------
MATTE_NEAR_PX, MATTE_FAR_PX = 3.0, 16.0
MATTE_NEAR_GAIN, MATTE_FAR_GAIN = 2.0, 0.25
MODEL_VETO = 0.5     # a picture region on the band where the premultiply model reads clean


def matte_distance(alpha, lo: float = 0.02, hi: float = 0.98):
    """Distance (px) of every pixel to the matte's partial-alpha band (lo < a < hi)."""
    import cv2
    a = np.asarray(alpha, np.float32)
    if a.ndim == 3:
        a = a[..., 0]
    band = (a > lo) & (a < hi)
    if not band.any():
        return np.full(a.shape, 1e6, np.float32)
    return cv2.distanceTransform((~band).astype(np.uint8), cv2.DIST_L2, 3)


def matte_factor(dist_px: float) -> float:
    """x2 within 3 px of the matte's partial-alpha band, falling linearly to x0.25 at 16 px
    and beyond (D9 refinement: context may raise a detection's score before the threshold)."""
    if dist_px <= MATTE_NEAR_PX:
        return MATTE_NEAR_GAIN
    if dist_px >= MATTE_FAR_PX:
        return MATTE_FAR_GAIN
    t = (dist_px - MATTE_NEAR_PX) / (MATTE_FAR_PX - MATTE_NEAR_PX)
    return MATTE_NEAR_GAIN + t * (MATTE_FAR_GAIN - MATTE_NEAR_GAIN)


# --- tracks (regions linked over frames; never across a cut) -------------------------------
@dataclass
class Track:
    regions: list

    @property
    def first(self):
        return self.regions[0].frame

    @property
    def last(self):
        return self.regions[-1].frame

    @property
    def bbox(self):
        x0 = min(r.bbox[0] for r in self.regions)
        y0 = min(r.bbox[1] for r in self.regions)
        x1 = max(r.bbox[0] + r.bbox[2] for r in self.regions)
        y1 = max(r.bbox[1] + r.bbox[3] for r in self.regions)
        return [x0, y0, x1 - x0, y1 - y0]

    @property
    def score(self):
        return float(np.median([r.score for r in self.regions]))


def _near(a, b, pad):
    return not (a[0] > b[0] + b[2] + pad or b[0] > a[0] + a[2] + pad or
                a[1] > b[1] + b[3] + pad or b[1] > a[1] + a[3] + pad)


def link_tracks(regions, step: int, cuts=(), pad: int = 24, max_extent: float = 3.0):
    """Greedy frame-to-frame linking: a region joins the track whose last region (at most
    `step` frames earlier, same shot) has a box within `pad` px. A track whose union box would
    grow beyond `max_extent` x its largest single box (the defect moved far) is closed and a new
    one starts, so one finding = one box that stays local (spatial-waiver contract)."""
    cuts = sorted(cuts)

    def shot(f):
        import bisect
        return bisect.bisect_right(cuts, f)
    open_, done = [], []
    for f in sorted({r.frame for r in regions}):
        cur = sorted((r for r in regions if r.frame == f), key=lambda r: -r.score)
        still = []
        for t in open_:
            if f - t.last > step or shot(t.last) != shot(f):
                done.append(t)
            else:
                still.append(t)
        open_ = still
        for r in cur:
            best = None
            for t in open_:
                if t.last < f and _near(t.regions[-1].bbox, r.bbox, pad):
                    if best is None or t.regions[-1].score > best.regions[-1].score:
                        best = t
            if best is not None:
                ub = Track(best.regions + [r]).bbox
                big = max(max(q.bbox[2] * q.bbox[3] for q in best.regions), r.bbox[2] * r.bbox[3])
                if ub[2] * ub[3] <= max_extent * big:
                    best.regions.append(r)
                    continue
                open_.remove(best)
                done.append(best)
            open_.append(Track([r]))
    return done + open_


def select(tracks, threshold: float, budget: int, cuts=()):
    """Tracks with score >= threshold, best first, at most `budget` per shot (shots from the
    cut list; no cuts = one shot = the file). Returns (kept sorted by score, over-budget tracks)."""
    import bisect
    cuts = sorted(cuts)
    hits = sorted((t for t in tracks if t.score >= threshold), key=lambda t: -t.score)
    per, kept, over = {}, [], []
    for t in hits:
        s = bisect.bisect_right(cuts, t.first)
        if per.get(s, 0) < budget:
            per[s] = per.get(s, 0) + 1
            kept.append(t)
        else:
            over.append(t)
    return kept, over


def write_red_matte(folder, tracks, frames_of, width, height, first_number: int, name="comp"):
    """Red matte EXR sequence: R = A = 1 on flagged pixels, 0 elsewhere (no picture content),
    one file per frame that has a flagged region, numbered like the render."""
    import OpenImageIO as oiio
    from pathlib import Path
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    per = {}
    for t in tracks:
        for r in t.regions:
            per.setdefault(r.frame, []).append(r)
    written = []
    for f in frames_of:
        img = np.zeros((height, width, 4), np.float32)
        for r in per.get(f, ()):
            img[r.ys, r.xs, 0] = 1.0
            img[r.ys, r.xs, 3] = 1.0
        path = folder / f"{name}.{first_number + f:04d}.exr"
        spec = oiio.ImageSpec(width, height, 4, oiio.HALF)
        spec.channelnames = ("R", "G", "B", "A")
        spec.attribute("compression", "zip")
        o = oiio.ImageOutput.create(str(path))
        o.open(str(path), spec)
        o.write_image(img)
        o.close()
        written.append(path)
    return written


# --- temporal: motion-compensated residual (matte_chatter, matte_holes) ---------------------
@dataclass
class TemporalCfg:
    flow_width: int = 960      # px: flow is computed on a box-reduced copy this wide
    flow_preset: int = 2       # cv2.DISOPTICAL_FLOW_PRESET_MEDIUM
    line_sigma: float = 1.2
    z: float = 5.0
    z_low: float = 2.5
    min_px: int = 60
    bridge: int = 5
    z_cap: float = 10.0
    size_cap_px: int = 2048
    edge_stops_px: float = 0.08
    consistency: float = 0.5   # neighbours must agree: |Wp - Wn| <= this x |residual|
    clutter_win: int = 31
    clutter_ref: float = 0.15


def _to8(L, lo, hi):
    return np.clip((L - lo) * (255.0 / max(hi - lo, 1e-6)), 0, 255).astype(np.uint8)


def flow_to(L_from, L_to, cfg: TemporalCfg):
    """Dense flow (px, full resolution) mapping each pixel of `L_from` to its place in `L_to`
    (OpenCV DIS on 8-bit copies of the log luminance, box-reduced to `flow_width`, upsampled)."""
    import cv2
    H, W = L_from.shape
    s = min(1.0, cfg.flow_width / W)
    lo, hi = np.percentile(L_from[::8, ::8], [1, 99])
    a, b = _to8(L_from, lo, hi), _to8(L_to, lo, hi)
    if s < 1:
        size = (int(round(W * s)), int(round(H * s)))
        a = cv2.resize(a, size, interpolation=cv2.INTER_AREA)
        b = cv2.resize(b, size, interpolation=cv2.INTER_AREA)
    dis = cv2.DISOpticalFlow_create(cfg.flow_preset)
    f = dis.calc(a, b, None)
    if s < 1:
        f = cv2.resize(f, (W, H), interpolation=cv2.INTER_LINEAR) / s
    return f


def warp(img, flow):
    """img sampled at (x + flow_x, y + flow_y): brings the other frame onto this frame's grid."""
    import cv2
    H, W = flow.shape[:2]
    gx, gy = np.meshgrid(np.arange(W, dtype=np.float32), np.arange(H, dtype=np.float32))
    return cv2.remap(img, gx + flow[..., 0], gy + flow[..., 1], cv2.INTER_LINEAR,
                     borderMode=cv2.BORDER_REPLICATE)


def mid_flows(Lp, Ln, cfg):
    """Flows from the MIDDLE frame to its neighbours without looking at the middle frame (a
    defect in it cannot bend the flow): half of the prev -> next flow, both ways (linear motion
    over two frames assumed)."""
    f = flow_to(Lp, Ln, cfg)
    return -0.5 * f, 0.5 * f


def novelty(L, Wp, Wn):
    """Temporal novelty of each pixel of L: distance to the NEARER of the two motion-compensated
    neighbours (stops). An occlusion at a moving edge is seen in one neighbour (small); a
    transient (hole, jittering edge) is in neither."""
    return np.minimum(np.abs(L - Wp), np.abs(L - Wn))


def _grad(L, sigma=1.0):
    import cv2
    g = cv2.GaussianBlur(L, (0, 0), sigma) if sigma > 0 else L
    return np.hypot(cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3), cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3)) / 8.0


def _regions_from(frame, cand, z, cfg, feats, factors, band_dist=None):
    """Regions of a candidate mask with raw = median z (capped) x sqrt(min(px, cap) / min_px);
    feats(sl, sub) -> dict, factors(sl, sub, f) -> dict."""
    import cv2
    dens = cv2.blur(cand.astype(np.float32), (cfg.clutter_win, cfg.clutter_win))
    out = []
    for (x, y, w, h), sub, npx in components(cand, cfg.min_px, cfg.bridge):
        sl = (slice(y, y + h), slice(x, x + w))
        zz = np.minimum(z[sl][sub], cfg.z_cap)
        clutter = float(dens[sl][sub].mean())
        f = {"z_median": round(float(np.median(zz)), 3), "px": npx, "clutter": round(clutter, 4)}
        f.update(feats(sl, sub))
        raw = float(np.median(zz)) * np.sqrt(min(npx, cfg.size_cap_px) / cfg.min_px)
        fac = {"clutter": round(1.0 / (1.0 + (max(0.0, clutter - cfg.clutter_ref) / cfg.clutter_ref) ** 2), 4)}
        fac.update(factors(sl, sub, f))
        if band_dist is not None:
            md = float(np.median(band_dist[sl][sub]))
            f["matte_dist_px"] = round(md, 2)
            fac["matte"] = round(matte_factor(md), 4)
        ys, xs = np.nonzero(sub)
        out.append(Region(frame, [int(x), int(y), int(w), int(h)], npx,
                          round(raw * float(np.prod(list(fac.values()))), 3), round(raw, 3), f, fac,
                          (ys + y).astype(np.int32), (xs + x).astype(np.int32)))
    return out


@dataclass
class ChatterCfg(TemporalCfg):
    edge_min: float = 0.1      # stops / px: edges whose position is measured
    k_min: float = 0.35        # matte model: median edge displacement (px) a block needs
    min_px: int = 80


def chatter_regions(frame, prev, cur, nxt, cfg: ChatterCfg):
    """Edges whose position in this frame is in neither motion-compensated neighbour: novelty
    / local gradient = edge displacement (px), averaged along the edge, z against the frame's
    edges. With mattes: the alpha's own displacement on the band (the matte is clean, so this is
    the direct measure) + distance factor. prev/cur/nxt = (index, linear RGB, [alpha])."""
    import cv2
    Lp, L, Ln = stops(prev[1]), stops(cur[1]), stops(nxt[1])
    alphas = cur[2]
    extra = [(p_, c_, n_) for p_, c_, n_ in zip(prev[2], cur[2], nxt[2])] if alphas and \
        len(prev[2]) == len(cur[2]) == len(nxt[2]) else []
    fp, fn = mid_flows(Lp, Ln, cfg)
    Wp, Wn = warp(Lp, fp), warp(Ln, fn)
    g = _grad(L)
    edge = g >= cfg.edge_min
    nov = novelty(L, Wp, Wn)
    sig = noise_sigma(L)
    ew = np.maximum(cv2.GaussianBlur(edge.astype(np.float32), (0, 0), 2.0), 1e-3)

    def along(x):      # average over the edge pixels around (2 px)
        return cv2.GaussianBlur(np.where(edge, x, 0).astype(np.float32), (0, 0), 2.0) / ew
    dsm = along(nov / np.maximum(g, cfg.edge_min))           # edge displacement, px
    z = np.where(edge, along(nov / sig), 0).astype(np.float32)   # novelty in grain units
    cand = hysteresis(edge & (z >= cfg.z_low), edge & (z >= cfg.z))
    dist = band_distance(alphas)
    out = _regions_from(frame, cand, z, cfg,
                        lambda sl, sub: {"disp_px": round(float(np.median(dsm[sl][sub])), 3)},
                        lambda sl, sub, f: {}, dist)
    if extra:
        model = []
        for p_, c_, n_ in extra:
            # the matte's own motion (prev -> next, middle frame unused): the final's flow mixes
            # element and background motion on the very edge being measured
            mp, mn = mid_flows(p_, n_, cfg)
            ap, an = warp(p_, mp), warp(n_, mn)
            ga = _grad(c_, 0.0)
            band = (c_ > 0.1) & (c_ < 0.9) & (ga > 0.02)
            da = np.where(band, novelty(c_, ap, an) / np.maximum(ga, 0.02), 0).astype(np.float32)
            mc = ModelCfg(k_min=cfg.k_min, min_px=cfg.min_px)
            model += band_stat_regions(frame, da, band, 1, mc, "alpha_disp_px")
        out = merge_sources(out, model)
    return out


@dataclass
class HolesCfg(TemporalCfg):
    min_px: int = 60
    clutter_win: int = 61      # a hole is a filled blob: only crowding around it counts
    clutter_ref: float = 0.5
    edge_min: float = 0.1
    alpha_drop: float = 0.15   # matte model: alpha below both neighbours by this inside the element


def holes_regions(frame, prev, cur, nxt, cfg: HolesCfg):
    """Brief local changes inside a picture: pixels whose value is in neither motion-compensated
    neighbour (novelty, z against the frame per luminance level) forming compact blobs away
    from edges (edge share lowers the score). With mattes: the matte dropping below both warped
    neighbours inside the element (a > 0.9 around), + distance factor (holes lie INSIDE, so the
    factor is not applied: the model is the matte's contribution)."""
    import cv2
    Lp, L, Ln = stops(prev[1]), stops(cur[1]), stops(nxt[1])
    fp, fn = mid_flows(Lp, Ln, cfg)
    Wp, Wn = warp(Lp, fp), warp(Ln, fn)
    nov = cv2.GaussianBlur(novelty(L, Wp, Wn), (0, 0), cfg.line_sigma)
    z = (nov / noise_sigma(L)).astype(np.float32)
    cand = hysteresis(z >= cfg.z_low, z >= cfg.z)
    edge = _grad(L) >= cfg.edge_min

    def feats(sl, sub):
        hh, ww = sub.shape
        return {"novelty_stops": round(float(np.median(nov[sl][sub])), 4),
                "edge_share": round(float(edge[sl][sub].mean()), 3),
                "fill": round(float(sub.sum()) / max(hh * ww, 1), 3)}

    def factors(sl, sub, f):
        return {"edge": round(float(np.clip(1.0 - (f["edge_share"] - 0.3) / 0.5, 0.1, 1.0)), 4),
                "compact": round(float(np.clip(f["fill"] / 0.3, 0.2, 1.0)), 4)}
    out = _regions_from(frame, cand, z, cfg, feats, factors)
    alphas = cur[2]
    if alphas and len(prev[2]) == len(alphas) == len(nxt[2]):
        model = []
        for p_, c_, n_ in zip(prev[2], alphas, nxt[2]):
            ap, an = warp(p_, fp), warp(n_, fn)
            inside = np.minimum(ap, an) > 0.9
            drop = np.where(inside, np.minimum(ap, an) - c_, 0).astype(np.float32)
            mc = ModelCfg(k_min=cfg.alpha_drop, min_px=cfg.min_px, block=16, min_band_px=8)
            model += band_stat_regions(frame, drop, inside, 1, mc, "alpha_drop")
        out = merge_sources(out, model)
    return out


# --- edge sharpness ------------------------------------------------------------------------
@dataclass
class SharpCfg:
    edge_min: float = 0.12     # stops / px at the edge's steepest point
    contrast_min: float = 0.5  # stops across the edge (15 px window)
    contrast_win: int = 15
    block: int = 64            # px: reference blocks (median edge width per block)
    ref_blocks: int = 5        # reference = median over ref_blocks x ref_blocks blocks around
    r_min: float = 0.8         # |log2(width / reference)| a pixel needs (x1.7)
    r_seed: float = 1.2
    min_px: int = 40
    bridge: int = 7
    z_cap: float = 10.0
    size_cap_px: int = 1024
    r_unit: float = 0.25       # score unit of |log2 ratio|
    clutter_win: int = 31
    clutter_ref: float = 0.5
    k_min: float = 0.8         # matte model: |log2(matte width / picture reference)|


def edge_width(L, cfg: SharpCfg):
    """Per-pixel edge width sigma (px) of an erf-shaped step: contrast / (sqrt(2 pi) x peak
    slope), on edge pixels (slope >= edge_min, contrast >= contrast_min, local slope maximum);
    unsmoothed central differences (pre-smoothing would widen hard edges). Returns (width,
    edge mask)."""
    import cv2
    gx = cv2.Sobel(L, cv2.CV_32F, 1, 0, ksize=1) / 2.0
    gy = cv2.Sobel(L, cv2.CV_32F, 0, 1, ksize=1) / 2.0
    g = np.hypot(gx, gy)
    k = np.ones((cfg.contrast_win, cfg.contrast_win), np.uint8)
    c = cv2.dilate(L, k) - cv2.erode(L, k)
    peak = g >= cv2.dilate(g, np.ones((3, 3), np.uint8)) - 1e-6
    edge = peak & (g >= cfg.edge_min) & (c >= cfg.contrast_min)
    width = np.where(edge, c / (np.sqrt(2 * np.pi) * np.maximum(g, 1e-6)), 0).astype(np.float32)
    return width, edge


def width_reference(width, edge, cfg: SharpCfg, exclude=None):
    """Local reference edge width: median per block, then the median of the block medians in a
    ref_blocks x ref_blocks neighbourhood (blocks without edges ignored). `exclude` = pixels
    not used as reference (e.g. the matte band). Returns a per-pixel map (0 = no reference)."""
    import cv2
    H, W = width.shape
    b = cfg.block
    nb_y, nb_x = (H + b - 1) // b, (W + b - 1) // b
    med = np.full((nb_y, nb_x), np.nan, np.float32)
    use = edge if exclude is None else edge & ~exclude
    for by in range(nb_y):
        for bx in range(nb_x):
            v = width[by * b:(by + 1) * b, bx * b:(bx + 1) * b][use[by * b:(by + 1) * b, bx * b:(bx + 1) * b]]
            if v.size >= 8:
                med[by, bx] = np.median(v)
    r = cfg.ref_blocks // 2
    ref = np.zeros_like(med)
    for by in range(nb_y):
        for bx in range(nb_x):
            v = med[max(0, by - r):by + r + 1, max(0, bx - r):bx + r + 1]
            v = v[np.isfinite(v)]
            ref[by, bx] = np.median(v) if v.size >= 3 else 0
    return cv2.resize(ref, (nb_x * b, nb_y * b), interpolation=cv2.INTER_NEAREST)[:H, :W]


def sharpness_regions(frame, rgb_linear, cfg: SharpCfg, alphas=None):
    """Edges much harder (`hard`) or softer (`soft`) than the edges around them: log2 of the
    edge width over the local reference; edge pixels beyond r_min grouped along the edge.
    With mattes: the matte's own edge width on its band vs the picture's reference away from
    the band (model) + distance factor."""
    import cv2
    L = stops(rgb_linear)
    width, edge = edge_width(L, cfg)
    dist = band_distance(alphas)
    excl = dist <= 3 if dist is not None else None
    ref = width_reference(width, edge, cfg, exclude=excl)
    r = np.where(edge & (ref > 0), np.log2(np.maximum(width, 1e-3) / np.maximum(ref, 1e-3)), 0).astype(np.float32)
    out = []
    for kind, sgn in (("hard", -1), ("soft", 1)):
        rr = sgn * r
        cand = hysteresis(cv2.dilate((edge & (rr >= cfg.r_min)).astype(np.uint8), np.ones((3, 3), np.uint8)) > 0,
                          edge & (rr >= cfg.r_seed))
        z = rr / cfg.r_unit
        zd = cv2.dilate(z, np.ones((3, 3), np.uint8))
        regs = _regions_from(frame, cand & (zd > 0), zd, cfg,
                             lambda sl, sub: {"width_px": round(float(np.median(width[sl][sub & edge[sl]])) if (sub & edge[sl]).any() else 0, 3),
                                              "ref_px": round(float(np.median(ref[sl][sub])), 3)},
                             lambda sl, sub, f: {}, dist)
        for q in regs:
            q.features["edge"] = kind
        out += regs
    if alphas:
        model = []
        for a in alphas:
            ga = np.hypot(cv2.Sobel(a, cv2.CV_32F, 1, 0, ksize=1), cv2.Sobel(a, cv2.CV_32F, 0, 1, ksize=1)) / 2.0
            band = (a > 0.3) & (a < 0.7) & (ga > 0.02) & (ref > 0)
            wa = 1.0 / (np.sqrt(2 * np.pi) * np.maximum(ga, 1e-3))
            ra = np.where(band, np.log2(wa / np.maximum(ref, 1e-3)), 0).astype(np.float32)
            mc = ModelCfg(k_min=cfg.k_min, min_px=cfg.min_px)
            for kind, sgn in (("hard", -1), ("soft", 1)):
                for q in band_stat_regions(frame, ra, band, sgn, mc, "log2_width_ratio"):
                    q.features["edge"] = kind
                    model.append(q)
        out = [q for kind in ("hard", "soft") for q in merge_sources(
            [x for x in out if x.features["edge"] == kind], [m for m in model if m.features["edge"] == kind])]
    return out


# --- grain mismatch ------------------------------------------------------------------------
@dataclass
class GrainCfg:
    hp_sigma: float = 1.0      # px: high-pass = L - Gaussian(L, hp_sigma) (grain band)
    energy_sigma: float = 6.0  # px: local RMS window
    r_min: float = 0.8         # log2(local energy / expected at this level) <= -r_min (x0.57)
    r_seed: float = 1.2
    r_unit: float = 0.2
    min_px: int = 1500         # elements are large; tiny smooth spots are not this defect
    bridge: int = 9
    z_cap: float = 10.0
    size_cap_px: int = 20000
    clip_margin: float = 0.25  # stops: ignore the top of the frame's range (clipped, no grain)
    clutter_win: int = 31
    clutter_ref: float = 2.0   # off: regions are areas


def grain_energy(L, cfg: GrainCfg):
    """(log2 local grain RMS, log2 expected RMS for the pixel's level): the frame's median per
    luminance level (16 quantile bins) is the expectation (most of a frame carries the
    plate's grain)."""
    import cv2
    hp = L - cv2.GaussianBlur(L, (0, 0), cfg.hp_sigma)
    e = np.log2(np.sqrt(cv2.GaussianBlur(hp * hp, (0, 0), cfg.energy_sigma)) + 1e-5)
    Ls = cv2.GaussianBlur(L, (0, 0), cfg.energy_sigma)
    bins = 16
    edges = np.quantile(Ls[::4, ::4], np.linspace(0, 1, bins + 1)[1:-1])
    idx = np.digitize(Ls, edges)
    si, se = idx[::4, ::4].ravel(), e[::4, ::4].ravel()
    exp = np.array([np.median(se[si == b]) if (si == b).any() else 0 for b in range(bins)], np.float32)
    return e.astype(np.float32), exp[idx], Ls


def grain_regions(frame, rgb_linear, cfg: GrainCfg, alphas=None):
    """Areas with much less fine-scale noise than the frame has at that level (a grainless or
    denoised element over grainy plates). Clipped highlights and the floor are excluded. With
    mattes: x2 for a region inside an element (median distance to the band <= 40 px or inside
    a > 0.5), x0.25 elsewhere. No inside/outside model: two plates' native grain differs
    legitimately (measured: 0.6 false regions per clean frame)."""
    import cv2
    L = stops(rgb_linear)
    e, exp, Ls = grain_energy(L, cfg)
    r = e - exp
    hi = np.percentile(Ls[::4, ::4], 99.5) - cfg.clip_margin
    valid = (Ls < hi) & (Ls > np.log2(LOG_FLOOR) + 1.0)
    d = -r
    cand = hysteresis(valid & (d >= cfg.r_min), valid & (d >= cfg.r_seed))
    z = d / cfg.r_unit
    dist = band_distance(alphas)
    out = _regions_from(frame, cand, z, cfg,
                        lambda sl, sub: {"log2_energy_ratio": round(float(np.median(r[sl][sub])), 3)},
                        lambda sl, sub, f: {}, None)
    for q in out:
        q.features["direction"] = "less"
        if dist is not None:
            md = float(np.median(dist[q.ys, q.xs]))
            q.features["matte_dist_px"] = round(md, 2)
            inside = md <= 40 or any(float(np.median(a[q.ys, q.xs])) > 0.5 for a in alphas)
            q.factors["matte"] = MATTE_NEAR_GAIN if inside else MATTE_FAR_GAIN
            q.score = round(q.raw * float(np.prod(list(q.factors.values()))), 3)
    return out
