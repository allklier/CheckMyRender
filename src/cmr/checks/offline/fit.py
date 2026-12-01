"""Colour relationship between final and offline (D36): the per-shot robust fit, the
neighbour-consistency rule, the plain-terms description and the gamut-confusion naming.
numpy only; works on samples, no media.

Domains (see colourspace.Transform): `f` = final values converted to linear light in the
OFFLINE's primaries ("reference" domain, [N, 3]); `o` = the offline's values in the same domain.
A shot's relationship is the affine fit o ~ A f + b (3x4, `M`). Distances are CIELAB DE76 of
the tone-mapped predictions (`Transform.view_lab`), so they read as display differences.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

from . import colourspace as cs

EPS = 1e-4


# --- per-shot fit -------------------------------------------------------------------------
def _aug(f):
    f = np.asarray(f, dtype=np.float64)
    return np.concatenate([f, np.ones((len(f), 1))], axis=1)


def predict(M, f) -> np.ndarray:
    return _aug(f) @ np.asarray(M).T


def fit_affine(f, o, iterations: int = 8, c: float = 4.685) -> tuple[np.ndarray, np.ndarray]:
    """Robust 3x4 fit o ~ M [f, 1]: least squares on RELATIVE residuals (divided by the
    sample's offline luminance, so dark and bright samples count alike), reweighted with
    Tukey's biweight (c = 4.685 x MAD scale). Returns (M [3, 4], weights [N] in 0..1)."""
    f, o = np.asarray(f, np.float64), np.asarray(o, np.float64)
    X = _aug(f)
    s = 1.0 / (o @ np.array([0.2126, 0.7152, 0.0722]) + 0.02)    # relative weighting
    w = np.ones(len(f))
    M = np.zeros((3, 4))
    for _ in range(iterations):
        sw = np.sqrt(w) * s
        sol, *_ = np.linalg.lstsq(X * sw[:, None], o * sw[:, None], rcond=None)
        M = sol.T
        r = np.linalg.norm((o - X @ sol) * s[:, None], axis=1)
        scale = 1.4826 * np.median(r) + 1e-9
        u = r / (c * scale)
        w_new = np.where(u < 1.0, (1.0 - u * u) ** 2, 0.0)
        if np.allclose(w_new, w, atol=1e-4):
            w = w_new
            break
        w = w_new
    return M, w


@dataclass
class ShotFit:
    """One shot's samples and fit (reference domain)."""
    key: str
    f: np.ndarray           # [N, 3] final, reference domain
    o: np.ndarray           # [N, 3] offline, reference domain
    M: np.ndarray = None    # [3, 4]
    weights: np.ndarray = None
    residual_de: float = math.nan     # median DE of offline vs own fit (inliers and outliers)
    floor: tuple | None = None        # akcommon noise.shot_floor (median, p95, pairs) or None
    extra: dict = field(default_factory=dict)

    def fit(self, transform: cs.Transform) -> "ShotFit":
        self.M, self.weights = fit_affine(self.f, self.o)
        de = delta_e(transform, self.o, predict(self.M, self.f))
        self.residual_de = float(np.median(de))
        return self


def delta_e(transform: cs.Transform, a, b) -> np.ndarray:
    """Per-sample DE76 between two reference-domain arrays, through the view tone map."""
    return np.linalg.norm(transform.view_lab(a) - transform.view_lab(b), axis=-1)


COLOUR_PERCENTILE = 90    # colour deviation = the 10 % most affected samples (gamut errors hit
                          # saturated colours; a median would sit on the near-neutral majority)


def deviation(transform: cs.Transform, shot: ShotFit, M_other) -> tuple[float, float]:
    """(colour DE, exposure stops) between the shot's own relationship and another one, on the
    shot's own samples (colours the shot does not have do not count). Exposure = median log2
    luminance ratio of the final seen through `M_other` against the offline (the shot's fit);
    colour = 90th percentile DE76 after that exposure is taken out."""
    a, b = predict(M_other, shot.f), predict(shot.M, shot.f)
    Y = np.array([0.2126, 0.7152, 0.0722])
    stops = float(np.median(np.log2(np.maximum(a @ Y, EPS) / np.maximum(b @ Y, EPS))))
    de = delta_e(transform, a * 2.0 ** -stops, b)
    return float(np.percentile(de, COLOUR_PERCENTILE)), stops


def lower_median(v) -> float:
    """Lower middle value (n even: the smaller of the two): with two neighbours, the shot must
    differ from BOTH to score high; with four, from at least three."""
    v = sorted(v)
    return float(v[(len(v) - 1) // 2]) if v else math.nan


def neighbour_scores(transform: cs.Transform, shots: list[ShotFit], window: int = 2) -> list[dict]:
    """Per shot (in cut order) against its neighbours (up to `window` each side):
    `colour` = lower median of the colour DE, `stops` = the signed exposure difference whose
    magnitude is the lower median, `ref` = the neighbour whose colour DE is that lower median
    (the reference for describe/explain: a consensus of neighbours would be contaminated when
    some of them are bad themselves), `neighbours` = their indices, `per` = [(DE, stops)...]."""
    out = []
    for i, s in enumerate(shots):
        nb = [j for j in range(max(0, i - window), min(len(shots), i + window + 1)) if j != i]
        per = [deviation(transform, s, shots[j].M) for j in nb]
        st = sorted((p[1] for p in per), key=abs)
        cl = [p[0] for p in per]
        lm = lower_median(cl)
        out.append({"colour": lm, "ref": nb[cl.index(lm)] if per else None,
                    "stops": st[(len(st) - 1) // 2] if st else math.nan,
                    "neighbours": nb, "per": [(round(a, 3), round(b, 3)) for a, b in per]})
    return out


def consensus(Ms) -> np.ndarray:
    """Element-wise median of fits (3x4)."""
    return np.median(np.stack(list(Ms)), axis=0)


# --- what changed: plain terms -------------------------------------------------------------
DIRECTIONS = ("red", "orange", "yellow", "yellow-green", "green", "cyan", "blue", "magenta")


def direction(da: float, db: float) -> str:
    """CIELAB direction of a mean (da*, db*) shift, 8 sectors of 45 degrees from +a* = red."""
    ang = math.degrees(math.atan2(db, da)) % 360.0
    return DIRECTIONS[int(((ang + 22.5) % 360.0) // 45.0)]


def describe(transform: cs.Transform, f, M_shot, M_ref, view: bool = False, o=None,
             w=None) -> dict:
    """How the shot's relationship differs from the reference relationship, measured on the
    shot's samples `f`: exposure (stops, luminance), per-channel gain on near-neutral samples
    (%), and on the most saturated quarter: mean hue shift (degrees), chroma change (%), and
    the direction of the mean CIELAB shift. Sign: how the FINAL differs, i.e. the shot's
    final seen through the reference relationship (a) against the offline (b, the shot's own
    fit): +0.5 stops = the final is half a stop brighter than its neighbours imply."""
    if o is not None:
        # Final vs the OFFLINE itself: compare the paired samples directly (inliers of the shot
        # fit when `w` is given), not through M_shot. On a real shot whose channels move almost
        # together the free 3x4 fit was degenerate (offline red predicted mostly from final
        # green) and its description read +2.4 stops and +80..+310 % gains (2026-12-01).
        keep = np.ones(len(f), bool) if w is None else np.asarray(w) > 0.5
        if keep.sum() < 20:
            keep = np.ones(len(f), bool)
        f, M_shot = np.asarray(f)[keep], None
        a, b = predict(M_ref, f), np.asarray(o)[keep]
    else:
        a, b = predict(M_ref, f), predict(M_shot, f)
    la, lb = transform.view_lab(a), transform.view_lab(b)
    view = view and transform.offline.display
    if view:
        # Against a display offline, measure exposure and balance in display light: the
        # reference domain there is the inverse of the stand-in tone map, which stretches the
        # highlights (0.95 display -> 19 linear). Final vs final (neighbours) stays scene light.
        a, b = transform.ref_to_view(a), transform.ref_to_view(b)
    Y = np.array([0.2126, 0.7152, 0.0722])          # weights only for a robust median ratio
    ya, yb = np.maximum(a @ Y, EPS), np.maximum(b @ Y, EPS)
    stops = float(np.median(np.log2(ya / yb)))
    chroma = np.hypot(lb[:, 1], lb[:, 2])
    out = {"exposure_stops": round(stops, 3),
           "domain": "display" if view else "scene"}
    neutral = chroma <= max(8.0, float(np.percentile(chroma, 25)))
    if neutral.sum() >= 20:
        g = np.median(np.maximum(a[neutral], EPS) / np.maximum(b[neutral], EPS), axis=0)
        g = g / (2.0 ** stops)                       # exposure taken out: balance only
        out["balance_pct"] = {c: round(float((v - 1.0) * 100.0), 1) for c, v in zip("RGB", g)}
    sat = chroma >= float(np.percentile(chroma, 75))
    if sat.sum() >= 20 and float(np.median(chroma[sat])) >= 10.0:
        ha = np.degrees(np.arctan2(la[sat, 2], la[sat, 1]))
        hb = np.degrees(np.arctan2(lb[sat, 2], lb[sat, 1]))
        dh = (ha - hb + 180.0) % 360.0 - 180.0
        ca = np.hypot(la[sat, 1], la[sat, 2])
        da, db = float(np.mean(la[sat, 1] - lb[sat, 1])), float(np.mean(la[sat, 2] - lb[sat, 2]))
        out["saturated"] = {"hue_shift_deg": round(float(np.median(dh)), 1),
                            "chroma_pct": round(float((np.median(ca / np.maximum(chroma[sat], EPS))
                                                       - 1.0) * 100.0), 1),
                            "shift": direction(da, db), "da": round(da, 2), "db": round(db, 2)}
    return out


def plain(desc: dict) -> str:
    """One line from describe(): 'exposure +0.42 stops; balance R +9.1 %, G -0.4 %, B -3.0 %;
    saturated colours: hue +6.2 deg, chroma +12 %, shift toward magenta'."""
    unit = "stops in display light" if desc.get("domain") == "display" else "stops"
    parts = [f"exposure {desc['exposure_stops']:+.2f} {unit}"]
    if "balance_pct" in desc:
        b = desc["balance_pct"]
        parts.append("balance " + ", ".join(f"{c} {b[c]:+.1f} %" for c in "RGB"))
    if "saturated" in desc:
        s = desc["saturated"]
        parts.append(f"saturated colours: hue {s['hue_shift_deg']:+.1f} deg, chroma "
                     f"{s['chroma_pct']:+.0f} %, shift toward {s['shift']}")
    return "; ".join(parts)


# --- gamut confusion naming ---------------------------------------------------------------
@dataclass(frozen=True)
class Confusion:
    """A known mistake: `D` (final working space, linear) maps the GOOD final to what the
    offline relationship implies, i.e. M_shot = M_ref . A . D . A^-1 (A = final -> reference
    primaries). untagged: footage in `other` used as the working space without conversion
    (D = M other->work); double: working-space footage converted as if it were `other`
    (D = M work->other)."""
    key: str
    other: str
    kind: str              # untagged | double
    D: np.ndarray

    def label(self, work: str) -> str:
        w, o = cs.PRIMARIES[work][2], cs.PRIMARIES[self.other][2]
        if self.kind == "untagged":
            return f"{o} footage used as {w} without conversion"
        return f"{w} footage converted as if it were {o}"


def confusions(work: str, others=None) -> list[Confusion]:
    """Candidate gamut confusions for the final's working primaries `work`."""
    out = []
    for o in (others or cs.PRIMARIES):
        if o == work:
            continue
        out.append(Confusion(f"{o}_as_{work}", o, "untagged", cs.rgb_to_rgb(o, work)))
        out.append(Confusion(f"{work}_as_{o}", o, "double", cs.rgb_to_rgb(work, o)))
    return out


def _scaled_err(transform, target, base) -> tuple[float, float]:
    """DE (COLOUR_PERCENTILE) between target and g * base with the best scalar gain g."""
    g = float(np.sum(target * base) / max(np.sum(base * base), EPS))
    return _pde(transform, target, g * base), g


def _pde(transform, a, b) -> float:
    return float(np.percentile(delta_e(transform, a, b), COLOUR_PERCENTILE))


def explain(transform: cs.Transform, work: str, f, M_shot, M_ref, cands=None) -> dict:
    """Which simple change in the final explains the shot's relationship relative to M_ref.

    Models, each with a free exposure gain, evaluated on the shot's samples (DE76, 90th
    percentile as in deviation()):
    `none` (exposure only), `balance` (per-channel gains in the final's working space: exposure /
    white balance), and every gamut confusion. Returns {none, balance, best: {key, label, error,
    gain}, ranked: [(key, error)...]} (errors in DE)."""
    f = np.asarray(f, np.float64)
    A = transform.matrix                        # final working -> reference primaries
    Ainv = np.linalg.inv(A)
    target = predict(M_shot, f)
    R, r0 = M_ref[:, :3], M_ref[:, 3]
    x = f @ Ainv.T                              # the samples in the final's working space

    def through(D):                             # reference prediction of D applied in the final
        return (x @ D.T) @ A.T @ R.T

    base_off = target - r0
    e_none, _ = _scaled_err(transform, base_off, through(np.eye(3)))
    e_none_dist = _pde(transform, target, predict(M_ref, f))
    # balance: D = diag(d); prediction linear in d
    cols = np.stack([through(np.diag(np.eye(3)[c])) for c in range(3)], axis=-1)   # [N, 3, 3]
    d, *_ = np.linalg.lstsq(cols.reshape(-1, 3), base_off.reshape(-1), rcond=None)
    e_bal = _pde(transform, base_off, cols @ d)
    ranked = []
    for c in cands if cands is not None else confusions(work):
        e, g = _scaled_err(transform, base_off, through(c.D))
        ranked.append((e, g, c))
    ranked.sort(key=lambda t: t[0])
    out = {"none": round(e_none_dist, 3), "exposure_only": round(e_none, 3),
           "balance": round(e_bal, 3), "balance_gains": [round(float(v), 4) for v in d],
           "ranked": [(c.key, round(e, 3), c.label(work)) for e, _, c in ranked[:5]]}
    if ranked:
        e, g, c = ranked[0]
        out["best"] = {"key": c.key, "label": c.label(work), "error": round(e, 3),
                       "gain": round(g, 4)}
    return out


EXPLAINS = 0.35     # a named confusion leaves at most this share of the deviation unexplained


def name_confusion(ex: dict, ratio: float = 0.6, max_error: float = 2.0) -> dict | None:
    """The named confusion, or None: the best confusion must leave at most `ratio` of the
    error the balance (exposure/white balance) model leaves, at most EXPLAINS of the
    deviation itself (a small deviation is matched by something by chance), and at most
    `max_error` DE. A runner-up within 25 % of the best error is listed as `or`."""
    best = ex.get("best")
    if not best or best["error"] > max_error or best["error"] > ratio * ex["balance"] \
            or best["error"] > EXPLAINS * ex["none"]:
        return None
    out = dict(best)
    if len(ex["ranked"]) > 1 and ex["ranked"][1][1] <= 1.25 * best["error"] + 0.05:
        out["or"] = ex["ranked"][1][0]
        out["or_label"] = ex["ranked"][1][2]
    return out
