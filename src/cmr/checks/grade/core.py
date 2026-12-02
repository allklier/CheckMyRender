"""grade.flicker array code (v3 = v2 + guards: render dark gate, flow-shear mask, per-shot noise
floor): does the grade (render as a function of the edit reference)
of a tile change for 1..max_run frames against BOTH anchor frames? numpy + OpenCV; independent
of the check plumbing so the surrogate validation (tests/grade) runs the same functions.
Detail: CLAUDE.md in this folder.

Per tested frame m and anchor frame a (|a - m| = 1..max_run): the anchor's reference AND render
are warped onto m with DIS flow computed on the REFERENCE (it has no grade flicker, so the flow
is not bent by the defect; m -> a directly). Usable pairs: target inside the frame, motion below
`max_motion`, the warped reference matches m's reference (occlusions, flow failures out),
neither picture clipped, reference not too dark. Per tile a grade curve is fitted on the warped
anchor pairs: render_c = f_c(reference RGB, x, y) (constant, linear, squared terms, and a linear
position term for a window edge inside the tile). The residual of frame m against it is
res[m, a][tile, c] = ln(sum render_m / sum f(reference_m)) over the same pixels (m's pixels whose
reference the warped anchor matches within `match`: the content the anchor shows too). Content change under any smooth grade stays on the
curve; a key that flickers leaves it.

A run m = n..n+k-1 is flicker when every run frame's residual against the anchor before the run
(n-1) AND the one after it (n+k) has the same sign and is at least the threshold (excess = the
smallest). Global: the same test on the per-frame median over tiles; when it fires, the local
test runs on residual - median (a whole-frame grade jump is one `global` finding, not a local
one per tile); otherwise local residuals are absolute (no median shift for a key covering most
of the frame: it then reads as `global`).
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

LUMA = np.array([0.2126, 0.7152, 0.0722], np.float32)


@dataclass
class GradeCfg:
    tile: int = 32               # working pixels
    lo: float = 0.03             # reference luma below = too dark to judge (display code values)
    lo_render: float = 0.05      # v3: render luma below = crushed shadow, not judged (a key
                                 # moving there changes a ratio a lot but is not visible)
    hi: float = 0.97             # any channel at/above = clipped (render or reference)
    match: float = 0.015         # warped anchor reference vs m's reference, max channel abs
    max_motion: float = 0.03     # flow longer than this x width per frame of distance = not used
    min_test: float = 0.3        # share of a tile's pixels the tested frame needs
    floor: float = 0.02          # display code value added to both sums (per pixel): dark floor
    ridge: float = 1e-3
    max_run: int = 3
    thresholds: dict = field(default_factory=lambda: {"local": 0.02, "global": 0.015})
    flow_preset: int = 1         # cv2.DISOPTICAL_FLOW_PRESET_FAST (comp.core uses 2 = MEDIUM)
    min_tiles: int = 1
    # v3 guards (motion blur / non-rigid motion, per-shot noise floor)
    max_shear: float = 0.5       # |flow gradient| (px per px, per frame of distance) above = not used
    shear_grow: int = 3          # working px the shear exclusion is grown by (blur extent)
    noise_k: float = 6.0         # local threshold >= noise_k x robust spread of the shot's residuals


def usable(rgb_ref, rgb_ren, cfg: GradeCfg):
    def mx(a):
        return np.maximum(np.maximum(a[..., 0], a[..., 1]), a[..., 2])
    y = 0.2126 * rgb_ref[..., 0] + 0.7152 * rgb_ref[..., 1] + 0.0722 * rgb_ref[..., 2]
    yr = 0.2126 * rgb_ren[..., 0] + 0.7152 * rgb_ren[..., 1] + 0.0722 * rgb_ren[..., 2]
    return (y >= cfg.lo) & (yr >= cfg.lo_render) & (mx(rgb_ref) < cfg.hi) & (mx(rgb_ren) < cfg.hi)


def flow(ref_from, ref_to, cfg: GradeCfg):
    """DIS flow on the reference's luma (8-bit, gamma-encoded display values): each pixel of
    `ref_from` -> its place in `ref_to` (cv2.DISOpticalFlow_create(preset).calc(I0, I1, None))."""
    import cv2
    a = (np.clip(ref_from @ LUMA, 0, 1) * 255).astype(np.uint8)
    b = (np.clip(ref_to @ LUMA, 0, 1) * 255).astype(np.uint8)
    return cv2.DISOpticalFlow_create(cfg.flow_preset).calc(a, b, None)


def shear(f, d, cfg: GradeCfg):
    """v3 motion-blur guard: pixels near non-rigid motion (motion boundaries, hair, a fast hand
    against the background). The flow's spatial gradient (sum of |d flow / d x|, |d flow / d y|
    per frame of distance) above `max_shear`, grown by `shear_grow` px: motion blur mixes
    colours there non-locally, so a per-tile grade curve does not hold. A uniform pan has no
    gradient and stays judged."""
    import cv2
    g = sum(np.abs(np.diff(f[..., c], axis=ax, append=f[..., c].take([-1], axis=ax)))
            for c in (0, 1) for ax in (0, 1)) / max(d, 1)
    m = (g > cfg.max_shear).astype(np.uint8)
    if cfg.shear_grow and m.any():
        k = 2 * cfg.shear_grow + 1
        m = cv2.dilate(m, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
    return m.astype(bool)


def _tiles(x, t, ty, tx):
    """[ty*t, tx*t, ...] -> [ty*tx, t*t, ...]"""
    s = x.shape[2:]
    return x.reshape(ty, t, tx, t, *s).swapaxes(1, 2).reshape(ty * tx, t * t, *s)


def _features(E, t):
    """[T, P, 3] reference colours -> [T, P, 9] fit features (1, RGB, RGB^2, x, y in the tile)."""
    T, P = E.shape[:2]
    yy, xx = np.divmod(np.arange(P, dtype=np.float32), t)
    pos = np.stack([xx / t - 0.5, yy / t - 0.5], -1)[None].repeat(T, 0)
    return np.concatenate([np.ones((T, P, 1), np.float32), E, E * E, pos], -1)


def residual(ren_m, ref_m, ren_a, ref_a, d, cfg: GradeCfg, aux=None):
    """Residual of frame m against the grade curve fitted on anchor a (d = |a - m| frames):
    [ty, tx, 3] ln ratio (NaN = not judged). `aux` (dict, optional) receives "motion": per-tile
    mean reference flow length as a share of the width per frame of distance (ranking)."""
    from ..comp.core import warp
    from ..comp.flicker import _inside
    t = cfg.tile
    h, w = ref_m.shape[:2]
    ty, tx = h // t, w // t
    H, W = ty * t, tx * t
    f = flow(ref_m[:H, :W], ref_a[:H, :W], cfg)
    if aux is not None:
        aux["motion"] = _tiles(np.hypot(f[..., 0], f[..., 1]) / (W * d), t, ty, tx) \
            .mean(1).reshape(ty, tx)
    wE = warp(np.ascontiguousarray(ref_a[:H, :W]), f)
    wR = warp(np.ascontiguousarray(ren_a[:H, :W]), f)
    Em, Rm = ref_m[:H, :W], ren_m[:H, :W]
    ok = (usable(Em, Rm, cfg) & usable(wE, wR, cfg) & _inside(f) &
          (np.hypot(f[..., 0], f[..., 1]) <= cfg.max_motion * W * d) &
          (np.abs(wE - Em) <= cfg.match).all(-1) & ~shear(f, d, cfg))
    Ea, Ra, wa = _tiles(wE, t, ty, tx), _tiles(wR, t, ty, tx), _tiles(ok, t, ty, tx)
    # tested pixels: m's pixels whose content the anchor shows too (the warped reference matches)
    Et, Rt, wt = _tiles(Em, t, ty, tx), _tiles(Rm, t, ty, tx), _tiles(ok, t, ty, tx)
    X = _features(Ea, t) * wa[..., None]
    Xt = X.transpose(0, 2, 1)
    A = Xt @ X
    n = wa.sum(1).astype(np.float32)
    A += (cfg.ridge * np.maximum(n, 1))[:, None, None] * np.eye(X.shape[-1], dtype=np.float32)
    B = Xt @ (Ra * wa[..., None])
    coef = np.linalg.solve(A.astype(np.float64), B.astype(np.float64)).astype(np.float32)
    pred = _features(Et, t) @ coef
    sr = (Rt * wt[..., None]).sum(1)
    sp = (pred * wt[..., None]).sum(1)
    good = (wt.sum(1) >= cfg.min_test * t * t)[:, None] & \
        (sr > 1e-3) & (sp > 1e-3)
    # relative change with a dark floor: in deep shadows a few code values are a large ratio
    nt = wt.sum(1)[:, None].astype(np.float32)
    with np.errstate(divide="ignore", invalid="ignore"):
        r = np.where(good, np.log((sr + cfg.floor * nt) / (np.maximum(sp, 0) + cfg.floor * nt)),
                     np.nan)
    return r.reshape(ty, tx, 3).astype(np.float32)


def reference_stats(ref_m, ref_p, motion, cfg: GradeCfg):
    """Ranking features per tile of the REFERENCE at frame m (p = the previous frame), [ty, tx, 3]:
    activity = mean |luma m - luma p| (motion AND lighting change, display code values),
    motion = mean flow length (share of the width per frame), texture = mean |luma - luma
    blurred with a 1.5 px Gaussian| (fine detail: hair, foliage)."""
    import cv2
    t = cfg.tile
    h, w = ref_m.shape[:2]
    ty, tx = h // t, w // t
    Ym = np.ascontiguousarray(ref_m[:ty * t, :tx * t] @ LUMA)
    Yp = ref_p[:ty * t, :tx * t] @ LUMA
    act = _tiles(np.abs(Ym - Yp), t, ty, tx).mean(1).reshape(ty, tx)
    tex = _tiles(np.abs(Ym - cv2.GaussianBlur(Ym, (0, 0), 1.5)), t, ty, tx).mean(1).reshape(ty, tx)
    return np.stack([act, motion, tex], -1).astype(np.float32)


RANK = {"weights": {"visibility": 0.5, "isolation": 1.0, "texture": 0.5},
        "activity_scale": 0.02, "motion_scale": 0.005, "texture_scale": 0.01,
        "crowd": 2.0, "margin_scale": 0.5, "ring": 1}


def track_features(frames_hit, run, box_tiles, stats, shot_frames, rp):
    """Raw ranking features of one finding. frames_hit: frames with a region; run: frames of the
    last run; box_tiles: (ty0, ty1, tx0, tx1) tile rows/cols (end exclusive) of the finding's box;
    stats: {frame: [ty, tx, 3]} (reference_stats); shot_frames: frames of the finding's shot.
    Local values: mean over the box grown by `ring` tiles and the frames first-1 .. last+run;
    texture over the box itself; shot values: median over the shot's frames of the frame mean."""
    ty0, ty1, tx0, tx1 = box_tiles
    g = int(rp["ring"])
    fr = [f for f in range(min(frames_hit) - 1, max(frames_hit) + run + 1) if f in stats]
    if not fr:
        return None
    sh = [stats[f] for f in shot_frames if f in stats]
    loc = np.stack([stats[f][max(0, ty0 - g):ty1 + g, max(0, tx0 - g):tx1 + g] for f in fr])
    box = np.stack([stats[f][ty0:ty1, tx0:tx1] for f in fr])
    shot = np.median(np.stack([s.reshape(-1, 3).mean(0) for s in sh]), 0)
    return {"activity_local": float(loc[..., 0].mean()), "motion_local": float(loc[..., 1].mean()),
            "activity_shot": float(shot[0]), "motion_shot": float(shot[1]),
            "texture": float(box[..., 2].mean())}


def confidence(feat, score_pct, shot_threshold, shot_tracks, rp):
    """Confidence 0..1 of one finding = weighted geometric mean of three components (each 0..1):
    visibility = sqrt(vis_local x vis_shot), vis = 1 / (1 + activity/activity_scale +
      motion/motion_scale): a static area in a calm shot -> 1 (user: a mask error is most visible
      there; under strong motion or lighting change small variations are hard to see);
    isolation = sqrt(crowd x margin): crowd = 1 / (1 + (tracks in the shot - 1) / crowd) (a lone
      finding -> 1, a cluster in a noisy shot -> low); margin = 1 - exp(-(score / shot noise
      threshold - 1) / margin_scale) (how far it stands above its own shot's residual spread);
    texture = 1 / (1 + texture / texture_scale) (hair, foliage: fine detail -> low).
    -> (confidence, components dict)."""
    def vis(a, m):
        return 1.0 / (1.0 + a / rp["activity_scale"] + m / rp["motion_scale"])
    v = float(np.sqrt(vis(feat["activity_local"], feat["motion_local"]) *
                      vis(feat["activity_shot"], feat["motion_shot"])))
    crowd = 1.0 / (1.0 + (max(shot_tracks, 1) - 1) / rp["crowd"])
    ratio = score_pct / (100.0 * shot_threshold)
    margin = float(1.0 - np.exp(-max(ratio - 1.0, 0.0) / rp["margin_scale"]))
    iso = float(np.sqrt(crowd * margin))
    tex = 1.0 / (1.0 + feat["texture"] / rp["texture_scale"])
    comp = {"visibility": v, "isolation": iso, "texture": tex}
    w = rp["weights"]
    sw = sum(w.get(k, 0.0) for k in comp)
    c = float(np.exp(sum(w.get(k, 0.0) * np.log(max(x, 1e-6)) for k, x in comp.items()) / sw)) \
        if sw > 0 else 1.0
    comp.update({"crowd": crowd, "margin": margin, "score_over_threshold": ratio,
                 "shot_tracks": int(shot_tracks)})
    return c, {k: (round(x, 4) if isinstance(x, float) else x) for k, x in comp.items()}


def _both(rp, rq):
    lo = np.minimum(rp, rq)
    hi = np.maximum(rp, rq)
    return np.nan_to_num(np.where(lo > 0, lo, np.where(hi < 0, hi, 0.0)), nan=0.0)


def segment_residuals(frames, read, cfg: GradeCfg, stats=None):
    """frames: consecutive render frame indices of one shot; read(i) -> (render, reference)
    float32 [h, w, 3]. Rolling window of 2 x max_run + 1 frames. -> {(m, a): residual}.
    `stats` (dict, optional) receives per frame (from the 2nd) the ranking features of the
    REFERENCE, [ty, tx, 3]: activity, motion, texture (`reference_stats`)."""
    buf, res = {}, {}
    N = len(frames)
    D = cfg.max_run
    for j in range(N + D):
        if j < N:
            buf[j] = read(frames[j])
        m = j - D
        if 0 <= m < N:
            for a in range(max(0, m - D), min(N, m + D + 1)):
                if a != m:
                    aux = {} if stats is not None and a == m - 1 else None
                    res[(frames[m], frames[a])] = residual(buf[m][0], buf[m][1], buf[a][0],
                                                           buf[a][1], abs(a - m), cfg, aux)
                    if aux is not None:
                        stats[frames[m]] = reference_stats(buf[m][1], buf[a][1],
                                                           aux["motion"], cfg)
            buf.pop(m - D, None)
    return res


def local_threshold(frames, res, cfg: GradeCfg):
    """v3 per-shot noise floor: max(thresholds.local, noise_k x 1.4826 x MAD) of the residuals
    against the previous frame (all tiles, channels, frames of the segment; per-frame median
    removed so a slow grade animation or a global jump does not count as noise)."""
    thr = cfg.thresholds["local"]
    v = []
    for i in range(1, len(frames)):
        r = res.get((frames[i], frames[i - 1]))
        if r is not None and np.isfinite(r).any():
            x = r[np.isfinite(r)]
            v.append(x - np.median(x))
    if not v or not cfg.noise_k:
        return thr
    v = np.concatenate(v)
    return float(max(thr, cfg.noise_k * 1.4826 * np.median(np.abs(v - np.median(v)))))


def analyse_segment(frames, res, cfg: GradeCfg):
    """-> {"local": [(frame, run [ty,tx], excess [ty,tx] signed, channel [ty,tx])],
          "global": [(frame, run, excess, channel)], "series": {frame: median residual vs
          the previous frame [3]}}"""
    N = len(frames)
    thr_g = cfg.thresholds["global"]
    thr_l = local_threshold(frames, res, cfg)
    med = {key: np.nanmedian(v.reshape(-1, 3), 0) if np.isfinite(v).any() else np.zeros(3)
           for key, v in res.items()}
    best, gbest = {}, {}
    for n in range(1, N - 1):
        for k in range(1, cfg.max_run + 1):
            if n + k >= N:
                break
            p, q = frames[n - 1], frames[n + k]
            # global: medians through the same rule
            gx = None
            for j in range(k):
                m = frames[n + j]
                e = _both(med[(m, p)], med[(m, q)])
                gx = e if gx is None else np.where(np.sign(gx) == np.sign(e),
                                                   np.sign(e) * np.minimum(abs(gx), abs(e)), 0.0)
            c = int(np.argmax(np.abs(gx)))
            glob = abs(gx[c]) >= thr_g
            if glob and (n not in gbest or abs(gx[c]) > abs(gbest[n][1])):
                gbest[n] = (k, float(gx[c]), c)
            ex = None
            for j in range(k):
                m = frames[n + j]
                rp, rq = res[(m, p)], res[(m, q)]
                if glob:
                    rp, rq = rp - med[(m, p)], rq - med[(m, q)]
                e = _both(rp, rq)
                ex = e if ex is None else np.where(np.sign(ex) == np.sign(e),
                                                   np.sign(e) * np.minimum(abs(ex), abs(e)), 0.0)
            ch = np.argmax(np.abs(ex), axis=-1)
            e = np.take_along_axis(ex, ch[..., None], -1)[..., 0]
            prev = best.get(n)
            if prev is None:
                best[n] = (np.full(e.shape, k), e, ch)
            else:
                take = np.abs(e) > np.abs(prev[1])
                best[n] = (np.where(take, k, prev[0]), np.where(take, e, prev[1]),
                           np.where(take, ch, prev[2]))
    loc = [(frames[n], k, np.where(np.abs(e) >= thr_l, e, 0.0), ch)
           for n, (k, e, ch) in sorted(best.items()) if np.any(np.abs(e) >= thr_l)]
    series = {frames[i]: [round(float(x), 5) for x in med[(frames[i], frames[i - 1])]]
              for i in range(1, N)}
    return {"local": loc, "threshold": thr_l, "global": [(frames[n], k, v, c) for n, (k, v, c) in sorted(gbest.items())],
            "series": series}


def regions(frame, run, e, ch, cfg: GradeCfg, scale_x, scale_y):
    """Connected tiles (8-neighbour) with |excess| >= the local threshold -> comp.core.Region
    list (bbox in native pixels, score = largest |excess| in %, features)."""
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
