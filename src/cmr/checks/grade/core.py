"""grade.flicker array code: per-tile grade relationship render vs edit reference, and the
run-against-both-anchors flicker test. numpy only; independent of the check plumbing so the
surrogate validation (tests/grade) runs the same functions. Detail: CLAUDE.md in this folder.

Grade value g[tile, channel] = ln(mean render / mean reference) over the tile's usable pixels
(reference not too dark, neither picture clipped). Render and reference show the same picture,
so g follows the grade, not the content, and moves smoothly with motion; a key that flickers
makes g jump for 1..max_run frames against BOTH anchors (the frames before and after the run).
The per-frame median of g over all tiles (the global grade) is taken out before the local test,
so a grade animation or a whole-frame jump is not local flicker; the global series gets the same
test (kind `global`). A tile whose REFERENCE itself jumps over the run (a light, a fast mover)
is not judged: what the reference shows is source content, not the grade.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

LUMA = np.array([0.2126, 0.7152, 0.0722], np.float32)
EPS = 1e-4


@dataclass
class GradeCfg:
    tile: int = 32               # working pixels
    lo: float = 0.03             # reference luma below = too dark to judge (display code values)
    hi: float = 0.97             # any channel at/above = clipped (render or reference)
    min_valid: float = 0.5       # share of usable pixels a tile needs
    max_run: int = 3
    thresholds: dict = field(default_factory=lambda: {"local": 0.02, "global": 0.015})
    ref_guard: float = 0.03      # reference tile beyond its own anchors by more (ln) = not judged
    valid_guard: float = 0.05    # usable-pixel share beyond its anchors by more = not judged
    motion_k: float = 0.2        # local limit + motion_k x reference content change (ln)
    min_tiles: int = 1


def tile_stats(render, ref, cfg: GradeCfg):
    """render, ref: float32 [h, w, 3] display RGB 0..1, same size. -> dict of tile arrays
    g [ty, tx, 3] (NaN = not usable), le [ty, tx] (ln reference luma mean, all pixels),
    ls [ty, tx] (ln reference luma std + floor: structure/motion guard)."""
    t = cfg.tile
    h, w = ref.shape[:2]
    ty, tx = h // t, w // t
    R = np.asarray(render[:ty * t, :tx * t, :3], np.float32)
    E = np.asarray(ref[:ty * t, :tx * t, :3], np.float32)
    R = np.nan_to_num(R)
    E = np.nan_to_num(E)
    ye = E @ LUMA
    ok = (ye >= cfg.lo) & (E.max(-1) < cfg.hi) & (R.max(-1) < cfg.hi)

    def tsum(x):                     # [ty*t, tx*t, ...] -> [ty, tx, ...]
        return x.reshape(ty, t, tx, t, *x.shape[2:]).sum(axis=(1, 3))
    n = tsum(ok.astype(np.float32))
    okf = ok[..., None].astype(np.float32)
    sr = tsum(R * okf)
    se = tsum(E * okf)
    good = (n >= cfg.min_valid * t * t)[..., None] & (sr > EPS * t) & (se > EPS * t)
    g = np.where(good, np.log(np.maximum(sr, EPS) / np.maximum(se, EPS)), np.nan)
    m1 = tsum(ye) / (t * t)
    m2 = tsum(ye * ye) / (t * t)
    sd = np.sqrt(np.maximum(m2 - m1 * m1, 0))
    return {"g": g.astype(np.float32), "nv": (n / (t * t)).astype(np.float32),
            "lm": (tsum(np.log(ye + 0.01)) / (t * t)).astype(np.float32),
            "lc": np.log(tsum(E) / (t * t) + 0.01).astype(np.float32), "le": np.log(m1 + 0.01).astype(np.float32),
            "ls": np.log(sd + 0.01).astype(np.float32)}


def beyond(x, a, b):
    """x [k, ...] run values, a/b anchors [...]: signed excess of the WHOLE run beyond the
    anchors' envelope (positive = above both, negative = below both, 0 = inside or mixed)."""
    hi = np.maximum(a, b)
    lo = np.minimum(a, b)
    up = np.min(x - hi, axis=0)
    dn = np.min(lo - x, axis=0)
    return np.where(up > 0, up, np.where(dn > 0, -dn, 0.0))


def analyse_segment(frames, stats, cfg: GradeCfg):
    """frames: render frame indices of one shot (consecutive); stats: list of tile_stats dicts.
    -> {"local": [(frame, run, excess [ty, tx] signed, channel-max), ...] above threshold maps,
        "global": [(frame, run, excess, channel)], "series": {frame: global grade [3]}}"""
    N = len(frames)
    g = np.stack([s["g"] for s in stats])            # [N, ty, tx, 3]
    le = np.stack([s["le"] for s in stats])
    ls = np.stack([s["ls"] for s in stats])
    nv = np.stack([s["nv"] for s in stats])
    lm = np.stack([s["lm"] for s in stats])
    lc = np.stack([s["lc"] for s in stats])                   # [N, ty, tx, 3]
    with np.errstate(all="ignore"):
        G = np.nanmedian(g.reshape(N, -1, 3), axis=1)    # [N, 3]
    r = g - G[:, None, None, :]
    out_l, out_g = [], []
    thr_l, thr_g = cfg.thresholds["local"], cfg.thresholds["global"]
    best = {}                                        # (n) -> best local map over k
    for n in range(1, N - 1):
        for k in range(1, cfg.max_run + 1):
            q = n + k
            if q >= N:
                break
            p = n - 1
            ex = beyond(r[n:q], r[p], r[q])          # [ty, tx, 3]
            ex = np.nan_to_num(ex, nan=0.0)
            ref = np.max(np.abs(np.stack([beyond(le[n:q], le[p], le[q]),
                                          beyond(ls[n:q], ls[p], ls[q]),
                                          beyond(lm[n:q], lm[p], lm[q])])), axis=0)
            # the usable-pixel set changes (pixels crossing the dark/clip limits): not judged
            moved = np.abs(beyond(nv[n:q], nv[p], nv[q])) > cfg.valid_guard
            ch = np.argmax(np.abs(ex), axis=-1)
            e = np.take_along_axis(ex, ch[..., None], -1)[..., 0]
            # content change (reference, ln-luma and per-channel ln tile means) between the run and its anchors:
            # under a nonlinear grade a tile's ratio moves with its content, so the threshold
            # rises with the change (a fast mover is judged against a higher limit)
            chg = np.max(np.maximum(np.abs(lm[n:q] - lm[p]), np.abs(lm[n:q] - lm[q])), axis=0)
            chc = np.max(np.maximum(np.abs(lc[n:q] - lc[p]), np.abs(lc[n:q] - lc[q])), axis=(0, 3))
            chg = np.maximum(chg, chc)       # luma or colour content change
            e = np.where((ref > cfg.ref_guard) | moved |
                         (np.abs(e) < cfg.thresholds["local"] + cfg.motion_k * chg), 0.0, e)
            prev = best.get(n)
            if prev is None:
                best[n] = (k, e, ch)
            else:                                    # keep the run length with more excess
                take = np.abs(e) > np.abs(prev[1])
                best[n] = (np.where(take, k, prev[0]), np.where(take, e, prev[1]),
                           np.where(take, ch, prev[2]))
            # global: whole-frame grade beyond both anchors, unless the reference jumps too
            gx = beyond(G[n:q], G[p], G[q])
            c = int(np.argmax(np.abs(gx)))
            refg = abs(float(beyond(np.median(le[n:q].reshape(k, -1), 1),
                                    np.median(le[p]), np.median(le[q]))))
            if abs(gx[c]) >= thr_g and refg <= cfg.ref_guard:
                out_g.append((frames[n], k, float(gx[c]), c))
    for n, (k, e, ch) in best.items():
        if np.any(np.abs(e) >= thr_l):
            out_l.append((frames[n], k, e, ch))
    # one global event per start frame: the run length with most excess
    gbest = {}
    for f, k, v, c in out_g:
        if f not in gbest or abs(v) > abs(gbest[f][1]):
            gbest[f] = (k, v, c)
    return {"local": out_l, "global": [(f, k, v, c) for f, (k, v, c) in sorted(gbest.items())],
            "series": {frames[i]: [round(float(x), 5) for x in G[i]] for i in range(N)}}


def regions(frame, run, e, ch, cfg: GradeCfg, scale_x, scale_y):
    """Connected tiles (8-neighbour) with |excess| >= the local threshold -> core.Region list
    (bbox in native pixels, score = largest |excess| in %, features)."""
    import cv2
    from ..comp.core import Region
    m = (np.abs(e) >= cfg.thresholds["local"]).astype(np.uint8)
    n, lab = cv2.connectedComponents(m, connectivity=8)
    out = []
    t = cfg.tile
    for i in range(1, n):
        ys, xs = np.nonzero(lab == i)
        if len(ys) < cfg.min_tiles:
            continue
        vals = e[ys, xs]
        j = int(np.argmax(np.abs(vals)))
        x0, x1 = xs.min() * t, (xs.max() + 1) * t
        y0, y1 = ys.min() * t, (ys.max() + 1) * t
        bbox = [int(np.floor(x0 * scale_x)), int(np.floor(y0 * scale_y)),
                int(np.ceil((x1 - x0) * scale_x)), int(np.ceil((y1 - y0) * scale_y))]
        rk = int(run[ys[j], xs[j]]) if np.ndim(run) else int(run)
        score = round(100 * float(abs(vals[j])), 2)
        out.append(Region(frame, bbox, int(len(ys)), score, score, features={
            "kind": "local", "sign": "up" if vals[j] > 0 else "dip", "run_frames": rk,
            "channel": "RGB"[int(ch[ys[j], xs[j]])], "tiles": int(len(ys)),
            "gain_change_pct": round(100 * float(np.expm1(vals[j])), 2)}))
    return out
