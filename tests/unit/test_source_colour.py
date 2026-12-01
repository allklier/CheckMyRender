"""source.colour (D41) numeric core on synthetic arrays (no media): ownership of a split screen,
identity gate, named gamut confusion, transfer mix-up, moderate grade, comp element excluded.
Needs numpy and OpenCV (analysis tier)."""
import numpy as np
import pytest

from cmr import analysis

pytestmark = pytest.mark.skipif(analysis.missing_modules(("numpy", "cv2")),
                                reason="analysis tier: no numpy/OpenCV")
H, W = 180, 320


def plate(seed):
    """Scene-linear plate [H, W, 3] in S-Gamut3.Cine: smooth colour field x fine texture,
    values 0.02..1.5 (saturated colours included)."""
    import cv2
    rng = np.random.default_rng(seed)
    field = cv2.resize(rng.uniform(0.0, 1.0, (6, 10, 3)).astype(np.float32), (W, H),
                       interpolation=cv2.INTER_CUBIC)
    tex = cv2.GaussianBlur(rng.normal(0, 1, (H, W)).astype(np.float32), (0, 0), 1.2)
    lum = 0.18 * 2.0 ** (1.5 * tex)
    sat = np.clip(field, 0.02, 1.0) ** 2 + 0.05
    return (sat / sat.mean(-1, keepdims=True) * lum[..., None]).astype(np.float32)


def split(a, b, seam=0.5):
    x = np.arange(W) / W
    w = np.clip((x - seam) / 0.04 + 0.5, 0, 1)[None, :, None]
    return (a * (1 - w) + b * w).astype(np.float32)


def judge(render, sources, decl="lin_sgamut3cine", work="lin_sgamut3cine"):
    from cmr.checks.offline import colourspace as cs
    from cmr.checks.source import colour as C
    ws, ds = cs.parse(work), cs.parse(decl)
    rl = C.log_luma(render)
    own = C.ownership(rl, [C.log_luma(s) for s in sources])
    px = C.owner_pixels(own["owner"], render.shape[:2])
    rng = np.random.default_rng(0)
    rels = []
    for k, s in enumerate(sources):
        f, o = C.samples(render, s, px == k, rng)
        rels.append(C.relationship(ws, ds, f, o) if len(f) > 200 else None)
    return own, px, rels


@pytest.mark.smoke
def test_identity_gate_split_screen():
    """Invariant: the render IS the plates (split) -> each plate owns its half, identity fit,
    verdict 'same'."""
    from cmr.checks.source import colour as C
    from cmr.checks.source.check import DEFAULTS
    a, b = plate(1), plate(2)
    own, px, rels = judge(split(a, b), [a, b])
    assert np.mean(px[:, : W // 2 - 20] == 0) > 0.9 and np.mean(px[:, W // 2 + 20:] == 1) > 0.9
    for r in rels:
        assert abs(r["exposure_stops"]) < 0.01 and r["colour_de"] < 0.2 and r["matrix_deviation"] < 0.01
        assert r["named"] is None and r["transfer"]["named"] is None
        assert C.verdict(r, DEFAULTS)[0] == "same"


@pytest.mark.smoke
def test_confusion_named_for_one_source_only():
    """Plate B read as ACEScg (converted AP1 -> S-Gamut3.Cine) in the render: B named, A same."""
    from cmr.checks.offline import colourspace as cs
    from cmr.checks.source import colour as C
    from cmr.checks.source.check import DEFAULTS
    a, b = plate(1), plate(2)
    bad = (b @ cs.rgb_to_rgb("ap1", "sgamut3cine").T).astype(np.float32)
    own, px, rels = judge(split(a, bad), [a, b])
    assert C.verdict(rels[0], DEFAULTS)[0] == "same"
    assert rels[1]["named"] and rels[1]["named"]["key"] == "sgamut3cine_read_as_ap1", rels[1]["explain"]
    assert "read as ACES AP1" in rels[1]["named"]["label"]
    assert C.verdict(rels[1], DEFAULTS)[0] == "named"


def test_log_as_linear_named():
    from cmr.checks.offline import colourspace as cs
    from cmr.checks.source import colour as C
    a, b = plate(1), plate(2)
    bad = cs.from_linear(b, "slog3").astype(np.float32)
    own, px, rels = judge(split(a, bad), [a, b])
    assert rels[1]["transfer"]["named"]["key"] == "slog3_code_as_linear", rels[1]["transfer"]


def test_moderate_grade_is_moderate_not_named():
    from cmr.checks.source import colour as C
    from cmr.checks.source.check import DEFAULTS
    a, b = plate(1), plate(2)
    g = (b * np.array([1.04, 1.0, 0.97], np.float32) * 2 ** 0.25).astype(np.float32)
    own, px, rels = judge(split(a, g), [a, b])
    v, why = C.verdict(rels[1], DEFAULTS)
    assert v == "moderate", (v, why, rels[1]["explain"])
    assert 0.2 < rels[1]["exposure_stops"] < 0.3


def test_comp_element_owned_by_nobody():
    a, b = plate(1), plate(2)
    r = split(a, b)
    cg = plate(9)
    r[40:110, 60:140] = cg[40:110, 60:140]
    own, px, rels = judge(r, [a, b])
    assert np.mean(px[48:100, 68:132] < 0) > 0.9
    assert rels[0]["colour_de"] < 0.2


class _Frames:
    def __init__(self, arrs):
        self.arrs = arrs

    def read(self, i, channels=None, width=None):
        return self.arrs[i]


def _moving(seed, n):
    """n frames of a plate panning 2 px per frame."""
    big = plate(seed)
    pad = np.concatenate([big, big[:, ::-1]], axis=1)
    return [pad[:, 2 * k:2 * k + W] for k in range(n)]


@pytest.mark.smoke
@pytest.mark.parametrize("truth,configured", [(0, 0), (2, None), (-1, 0)])
def test_plate_offset_measured_on_a_split(truth, configured):
    """inputs.source_offset: render number r shows plate number r - truth on its right half
    (B read as ACEScg there: colour errors must not disturb the measurement)."""
    from types import SimpleNamespace as NS
    from cmr.checks.inputs_offset import measure_plate
    from cmr.checks.offline import colourspace as cs
    from cmr.checks.source import colour as C
    from cmr.inputs import SourceInput
    n = 14
    a, b = _moving(1, n), _moving(2, n)
    M = cs.rgb_to_rgb("ap1", "sgamut3cine").T
    # render index i (number 1001 + i) = A[i] | B[i] (picture i); plate B number m holds B[m - first]
    render = [split(a[i], (b[i] @ M).astype(np.float32)) for i in range(n)]
    first = 1001 - truth
    seq = NS(first=first, names={first + k: "x" for k in range(n)})
    res = measure_plate(_Frames(render), lambda i: 1001 + i, SourceInput("b", offset=configured), seq,
                        lambda k: C.log_luma(b[k]), samples=[4, 7, 10], search=3, width=None,
                        min_margin=0.05)
    assert res["measured"] == truth, res


def test_static_plate_offset_not_measurable():
    from types import SimpleNamespace as NS
    from cmr.checks.inputs_offset import measure_plate
    from cmr.checks.source import colour as C
    from cmr.inputs import SourceInput
    b = plate(2)
    seq = NS(first=1001, names={1001 + k: "x" for k in range(12)})
    res = measure_plate(_Frames([b] * 12), lambda i: 1001 + i, SourceInput("b"), seq,
                        lambda k: C.log_luma(b), samples=[4, 6, 8], search=3, width=None, min_margin=0.05)
    assert res["measured"] is None and "barely changes" in res["reason"]
