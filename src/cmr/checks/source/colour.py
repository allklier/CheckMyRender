"""source.colour (D41) numeric core: which source plate explains which part of the render, and
ONE global colour relationship per source fitted on its part. numpy (+ OpenCV for warps and
box filters); no media access (pipeline.py feeds it frames).

Domain: linear light in the render's working primaries. A source is converted from its declared
colour space (transfer decoded, primaries converted, offline/colourspace.py), the render is
decoded from its working space's transfer. Distances: CIELAB DE76 of the tone-mapped values in
the working primaries (offline `Transform.view_lab` with the working space on both sides), so
numbers read like offline.colour's.

Ownership (per tile, colour-blind): log2 luminance of the render against log2 luminance of the
source, an affine fit y = a x + b per tile; unexplained share u = 1 - R^2. The best source owns
the tile when u <= OWN_MAX_UNEXPLAINED and (one source, or u_best <= OWN_RATIO x u_second);
tiles without structure (render log-luma std < FLAT_STD) take the owner of the surrounding owned
tiles when they agree (>= FILL_AGREE of the owned tiles in a 5 x 5 window). A comp element or CG
no source explains is owned by nobody and excluded. Log luminance makes the decision exposure-
and contrast-invariant inside a tile, and a gamut or transfer confusion leaves the structure in
place, so ownership does not depend on the colour error being measured.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from ..offline import colourspace as cs
from ..offline import fit as F

TILE = 16                   # px at the analysis width
OWN_MAX_UNEXPLAINED = 0.2   # 1 - R^2 of the per-tile log-luma fit for an owner
OWN_RATIO = 0.5             # best source must leave at most half of the runner-up's misfit
FLAT_STD = 0.05             # render log2-luma std (stops) below which a tile has no structure
FILL_AGREE = 0.8            # flat tiles: share of owned tiles around that must name one source
FILL_RADIUS = 2             # tiles (5 x 5 window)
MIN_LIN = 1e-3              # linear values below this (any channel) are not sampled (noise floor)
MAX_LIN = 64.0              # nor above (clipped highlights, inf)
SAMPLES_PER_FRAME = 6000    # per source and frame
EPS = 1e-6
Y709 = np.array([0.2126, 0.7152, 0.0722], np.float32)   # weights for structure only


# --- colour conversions -----------------------------------------------------------------------
def to_linear(code, space: cs.Space) -> np.ndarray:
    """Code values of `space` -> linear light in its own primaries (display spaces: BT.1886 EOTF
    then the inverse tone map, as offline.colour treats a display final)."""
    lin = cs.to_linear(np.nan_to_num(code, nan=0.0, posinf=0.0, neginf=0.0), space.transfer)
    return cs.untone(lin) if space.display else lin


def source_to_work(code, space: cs.Space, work: cs.Space) -> np.ndarray:
    """Source code values -> linear light in the render's working primaries (float32)."""
    return (to_linear(code, space) @ cs.rgb_to_rgb(space.primaries, work.primaries).T).astype(np.float32)


def render_to_work(code, work: cs.Space) -> np.ndarray:
    return to_linear(code, work).astype(np.float32)


def work_transform(work: cs.Space) -> cs.Transform:
    """offline Transform with the working space on both sides: reference domain = linear light
    in the working primaries, DE in their tone-mapped CIELAB."""
    lin = cs.Space(f"linear.{work.primaries}", "linear", work.primaries)
    return cs.Transform(lin, lin)


# --- ownership --------------------------------------------------------------------------------
def log_luma(lin) -> np.ndarray:
    return np.log2(np.maximum(np.nan_to_num(lin[..., :3]) @ Y709, 1e-4)).astype(np.float32)


def _tiles(x, t):
    h, w = x.shape[:2]
    th, tw = h // t, w // t
    return x[:th * t, :tw * t].reshape(th, t, tw, t, *x.shape[2:]).swapaxes(1, 2) \
        .reshape(th, tw, t * t, *x.shape[2:])


def tile_misfit(render_ll, source_ll, t=TILE) -> tuple[np.ndarray, np.ndarray]:
    """Per tile: (unexplained share 1 - R^2 of y = a x + b, render log-luma std). [th, tw] each.
    1 when the source tile is flat but the render's is not."""
    y = _tiles(render_ll, t).astype(np.float64)
    x = _tiles(source_ll, t).astype(np.float64)
    y = y - y.mean(-1, keepdims=True)
    x = x - x.mean(-1, keepdims=True)
    syy, sxx, sxy = (y * y).sum(-1), (x * x).sum(-1), (x * y).sum(-1)
    r2 = np.where((syy > EPS) & (sxx > EPS), sxy * sxy / np.maximum(sxx * syy, EPS), 0.0)
    std = np.sqrt(syy / y.shape[-1])
    return (1.0 - r2), std


def ownership(render_ll, sources_ll, t=TILE, max_unexplained=OWN_MAX_UNEXPLAINED,
              ratio=OWN_RATIO, flat_std=FLAT_STD) -> dict:
    """{owner [th, tw] int (-1 = nobody), misfit [S, th, tw], flat [th, tw], filled [th, tw]
    (flat tiles given to a neighbour's owner)}. `sources_ll`: list of [h, w] (None = that
    source has no frame here: never owner)."""
    mis, std = [], None
    for s in sources_ll:
        if s is None:
            m, sd = tile_misfit(render_ll, render_ll, t)
            m = np.full_like(m, np.inf)
        else:
            m, sd = tile_misfit(render_ll, s, t)
        mis.append(m)
        std = sd
    mis = np.stack(mis)
    flat = std < flat_std
    order = np.argsort(mis, axis=0)
    best = order[0]
    mb = np.take_along_axis(mis, best[None], 0)[0]
    if len(mis) > 1:
        m2 = np.take_along_axis(mis, order[1][None], 0)[0]
        clear = mb <= ratio * m2
    else:
        clear = np.ones_like(mb, bool)
    owner = np.where(~flat & (mb <= max_unexplained) & clear, best, -1)
    filled = np.zeros_like(flat)
    th, tw = owner.shape
    out = owner.copy()
    for i, j in zip(*np.nonzero(flat & (owner < 0))):
        win = owner[max(0, i - FILL_RADIUS):i + FILL_RADIUS + 1, max(0, j - FILL_RADIUS):j + FILL_RADIUS + 1]
        win = win[win >= 0]
        if len(win) >= 3:
            vals, cnt = np.unique(win, return_counts=True)
            k = int(np.argmax(cnt))
            if cnt[k] >= FILL_AGREE * len(win):
                out[i, j] = vals[k]
                filled[i, j] = True
    return {"owner": out, "misfit": mis, "flat": flat, "filled": filled}


def owner_pixels(owner, shape, t=TILE) -> np.ndarray:
    """Tile owner map -> per-pixel owner [h, w] (-1 outside whole tiles)."""
    h, w = shape
    px = np.full((h, w), -1, np.int32)
    th, tw = owner.shape
    px[:th * t, :tw * t] = np.repeat(np.repeat(owner, t, 0), t, 1)
    return px


def samples(render_lin, source_lin, mask, rng, n=SAMPLES_PER_FRAME) -> tuple[np.ndarray, np.ndarray]:
    """(source [N, 3], render [N, 3]) at up to `n` random pixels of `mask` where both are
    finite and inside [MIN_LIN, MAX_LIN] in every channel. Both sides 3 x 3 box-blurred first
    (grain, sub-pixel registration)."""
    import cv2
    r = cv2.blur(np.nan_to_num(render_lin, nan=-1.0, posinf=-1.0, neginf=-1.0), (3, 3))
    s = cv2.blur(np.nan_to_num(source_lin, nan=-1.0, posinf=-1.0, neginf=-1.0), (3, 3))
    ok = mask & np.all((r > MIN_LIN) & (r < MAX_LIN) & (s > MIN_LIN) & (s < MAX_LIN), axis=-1)
    idx = np.flatnonzero(ok.ravel())
    if len(idx) > n:
        idx = rng.choice(idx, n, replace=False)
    return s.reshape(-1, 3)[idx].astype(np.float64), r.reshape(-1, 3)[idx].astype(np.float64)


# --- the global relationship ------------------------------------------------------------------
@dataclass(frozen=True)
class TransferMix:
    """A transfer-curve mix-up: render = g * T(source) per channel."""
    key: str
    label: str
    transfer: str
    encode: bool

    def apply(self, f) -> np.ndarray:
        f = np.asarray(f, np.float64)
        if self.encode:
            return cs.from_linear(np.maximum(f, 0.0), self.transfer)
        return cs.to_linear(np.clip(f, -0.5, 1.5), self.transfer)


TRANSFER_LABEL = {"slog3": "S-Log3", "acescct": "ACEScct", "log3g10": "Log3G10",
                  "bt1886": "BT.1886 (gamma 2.4)"}


def transfer_mixups() -> list[TransferMix]:
    out = []
    for t in ("slog3", "acescct", "log3g10", "bt1886"):
        n = TRANSFER_LABEL[t]
        out.append(TransferMix(f"{t}_code_as_linear", f"{n}-encoded values used as linear "
                               f"(log/video as linear)", t, True))
        out.append(TransferMix(f"linear_as_{t}", f"linear values decoded as {n} (linear as "
                               f"log/video)", t, False))
    return out


@dataclass(frozen=True)
class SourceConfusion(F.Confusion):
    """A gamut confusion of a SOURCE plate: render = D . source (both linear, working
    primaries). `read_as`: the source (declared `decl`) was read as `other` and converted from
    there to the working space; `unconverted`: its declared values were used as working-space
    values without conversion; `twice`: converted twice."""
    decl: str = ""

    def label(self, work: str) -> str:
        P = lambda k: cs.PRIMARIES[k][2]
        if self.kind == "read_as":
            return f"source read as {P(self.other)} (its {P(self.decl)} values converted from " \
                   f"{P(self.other)} to {P(work)})"
        if self.kind == "unconverted":
            return f"source's {P(self.decl)} values used as {P(work)} without conversion"
        return f"source converted from {P(self.decl)} to {P(work)} twice"


def source_confusions(decl: str, work: str) -> list[SourceConfusion]:
    """Candidates D (render = D . correct source in the working primaries) for a source whose
    declared primaries are `decl`: read as each other primaries X (D = M(X->work) . M(work->decl));
    X = work is 'used without conversion'; plus converted twice when decl != work."""
    out = []
    back = cs.rgb_to_rgb(work, decl)
    for x in cs.PRIMARIES:
        if x == decl:
            continue
        D = cs.rgb_to_rgb(x, work) @ back
        kind = "unconverted" if x == work else "read_as"
        out.append(SourceConfusion(f"{decl}_read_as_{x}" if kind == "read_as"
                                   else f"{decl}_unconverted", x, kind, D, decl))
    if decl != work:
        out.append(SourceConfusion(f"{decl}_converted_twice", decl, "twice",
                                   cs.rgb_to_rgb(decl, work), decl))
    return out


IDENTITY = np.concatenate([np.eye(3), np.zeros((3, 1))], axis=1)
PERCENTILE = 90


def _pde(T, a, b) -> float:
    return float(np.percentile(F.delta_e(T, a, b), PERCENTILE))


def _gain(target, base) -> float:
    return float(np.sum(target * base) / max(float(np.sum(base * base)), EPS))


@dataclass
class SourceFit:
    f: np.ndarray                 # source samples [N, 3] (linear, working primaries)
    o: np.ndarray                 # render samples [N, 3]
    M: np.ndarray = None
    weights: np.ndarray = None
    result: dict = field(default_factory=dict)


def relationship(work: cs.Space, decl: cs.Space, f, o, name_ratio=0.6, name_max_de=2.0,
                 transfer_ratio=0.5, transfer_min_de=1.0) -> dict:
    """The global render-vs-source relationship of one source on its samples.

    Returns {samples, fit (3x4), exposure_stops (render vs source), balance_pct {R, G, B}
    (near-neutral samples, exposure removed), matrix_deviation (Frobenius norm of the 3x3 part
    divided by its exposure gain, minus I), colour_de (90th-percentile DE of the fitted
    relationship vs the source scaled by the exposure gain: what changes beyond exposure),
    fit_residual_de (median DE of render vs fit), explain (offline fit.explain with the source
    confusions), named (gamut confusion or None), transfer {ranked, named}, affine_de (90th-pct
    DE of render vs fit, for comparing with transfer candidates)}."""
    T = work_transform(work)
    f = np.asarray(f, np.float64)
    o = np.asarray(o, np.float64)
    M, w = F.fit_affine(f, o)
    pred = F.predict(M, f)
    Y = cs.npm(work.primaries)[1]               # luminance row of the working primaries
    yf, yp = np.maximum(f @ Y, EPS), np.maximum(pred @ Y, EPS)
    stops = float(np.median(np.log2(yp / yf)))
    g = 2.0 ** stops
    lab_f = T.view_lab(f)
    chroma = np.hypot(lab_f[:, 1], lab_f[:, 2])
    neutral = chroma <= max(8.0, float(np.percentile(chroma, 25)))
    bal = None
    if neutral.sum() >= 20:
        gains = np.median(np.maximum(pred[neutral], EPS) / np.maximum(f[neutral], EPS), axis=0) / g
        bal = {c: round(float((v - 1.0) * 100.0), 2) for c, v in zip("RGB", gains)}
    mdev = float(np.linalg.norm(M[:, :3] / g - np.eye(3)))
    colour_de = _pde(T, pred, g * f)
    resid = F.delta_e(T, o, pred)
    ex = F.explain(T, work.primaries, f, M, IDENTITY,
                   cands=source_confusions(decl.primaries, work.primaries))
    named = F.name_confusion(ex, name_ratio, name_max_de)
    affine_de = float(np.percentile(resid, PERCENTILE))
    ranked = []
    for c in transfer_mixups():
        p = c.apply(f)
        if not np.isfinite(p).all():
            continue
        e = _pde(T, o, _gain(o, p) * p)
        ranked.append((round(e, 3), c.key, c.label))
    ranked.sort()
    tnamed = None
    if ranked:
        e, k, lab = ranked[0]
        # a transfer mix-up is non-linear: the affine fit leaves a clear residual that the
        # candidate removes
        if affine_de >= transfer_min_de and e <= transfer_ratio * affine_de and e <= name_max_de:
            tnamed = {"key": k, "label": lab, "error": e}
    return {"samples": int(len(f)), "fit": np.round(M, 4).tolist(),
            "exposure_stops": round(stops, 3), "balance_pct": bal,
            "matrix_deviation": round(mdev, 4), "colour_de": round(colour_de, 3),
            "fit_residual_de": round(float(np.median(resid)), 3),
            "affine_de": round(affine_de, 3), "inlier_share": round(float(np.mean(w > 0.5)), 3),
            "explain": ex, "named": named,
            "transfer": {"ranked": ranked[:4], "named": tnamed}}


def verdict(rel: dict, limits: dict) -> tuple[str, list[str]]:
    """('named' | 'large' | 'moderate' | 'same', reasons) from relationship() and the limits
    {warn_stops, warn_balance_pct, warn_de, info_stops, info_balance_pct, info_de}."""
    if rel["named"] or rel["transfer"]["named"]:
        return "named", ["known confusion"]
    st = abs(rel["exposure_stops"])
    bal = max((abs(v) for v in (rel["balance_pct"] or {}).values()), default=0.0)
    de = rel["colour_de"]
    why = []
    for lvl in ("warn", "info"):
        if st > limits[f"{lvl}_stops"]:
            why.append(f"exposure {rel['exposure_stops']:+.2f} stops (limit {limits[f'{lvl}_stops']:.2f})")
        if bal > limits[f"{lvl}_balance_pct"]:
            why.append(f"balance up to {bal:.1f} % (limit {limits[f'{lvl}_balance_pct']:.1f} %)")
        if de > limits[f"{lvl}_de"]:
            why.append(f"colour {de:.1f} DE beyond exposure (limit {limits[f'{lvl}_de']:.1f})")
        if why:
            return ("large" if lvl == "warn" else "moderate"), why
    return "same", []


def plain(rel: dict) -> str:
    """'exposure +0.25 stops; balance R +4.0 %, G +0.0 %, B -3.0 %; colour 2.1 DE beyond
    exposure; 3x3 deviation 0.06'."""
    parts = [f"exposure {rel['exposure_stops']:+.2f} stops"]
    if rel.get("balance_pct"):
        b = rel["balance_pct"]
        parts.append("balance " + ", ".join(f"{c} {b[c]:+.1f} %" for c in "RGB"))
    parts.append(f"colour {rel['colour_de']:.1f} DE beyond exposure")
    parts.append(f"3x3 deviation {rel['matrix_deviation']:.2f}")
    return "; ".join(parts)


def share(owner_px, k) -> float:
    return float(np.mean(owner_px == k)) if owner_px.size else 0.0

