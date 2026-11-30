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
        raw = float(np.median(zz)) * np.sqrt(npx / cfg.min_px)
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
    model = [r for a in alphas for r in model_regions(frame, rgb_linear, a, sign, mcfg)]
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
        th = c - cv2.morphologyEx(c, cv2.MORPH_OPEN, k) if sign > 0 else \
            cv2.morphologyEx(c, cv2.MORPH_CLOSE, k) - c
        ds = cv2.GaussianBlur(th, (0, 0), cfg.line_sigma)
        z = null_z(ds, L)
        ok = ds >= cfg.min_stops
        cand = hysteresis(ok & (z >= cfg.z_low), ok & (z >= cfg.z))
        dens = cv2.blur(cand.astype(np.float32), (cfg.clutter_win, cfg.clutter_win))
        for (x, y, w, h), sub, npx in components(cand, cfg.min_px, cfg.bridge):
            sl = (slice(y, y + h), slice(x, x + w))
            zz = np.minimum(z[sl][sub], cfg.z_cap)
            clutter = float(dens[sl][sub].mean())
            edge = float(near_edge[sl][sub].mean())
            f = {"hue": hue, "z_median": round(float(np.median(zz)), 3),
                 "shift_stops": round(float(np.median(th[sl][sub])), 4), "px": npx,
                 "clutter": round(clutter, 4), "edge_share": round(edge, 3)}
            raw = float(np.median(zz)) * np.sqrt(npx / cfg.min_px)
            fac = {"clutter": round(1.0 / (1.0 + (max(0.0, clutter - cfg.clutter_ref) / cfg.clutter_ref) ** 2), 4),
                   "edge": round(min(1.0, edge / 0.6) ** 2, 4)}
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
