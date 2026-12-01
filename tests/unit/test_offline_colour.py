"""offline.colour (D36): colour vocabulary, transforms, robust fit, neighbour rule, naming.
Synthetic samples only (numpy); the media path is tests/test_offline_colour_media.py."""
import math

import pytest

np = pytest.importorskip("numpy")

from cmr.checks.offline import colourspace as cs  # noqa: E402
from cmr.checks.offline import fit  # noqa: E402

# reference matrices from colour-science 0.4.7, matrix_RGB_to_RGB(..., "CAT02") (an independent
# implementation of the same published primaries; see offline/CLAUDE.md)
AP1_TO_709 = np.array([[1.7050796436, -0.6242334615, -0.0808461821],
                       [-0.1297005301, 1.1384685466, -0.0087680165],
                       [-0.0241663449, -0.1246141581, 1.148780503]])
SG3C_TO_AP1 = np.array([[0.9345170523, 0.1436416828, -0.078158735],
                        [-0.0505266598, 1.2616092117, -0.211082552],
                        [-0.0245030192, -0.0306710481, 1.0551740673]])


# --- vocabulary ---------------------------------------------------------------------------
@pytest.mark.smoke
def test_parse_aliases_generic_and_errors():
    assert cs.parse("rec709") == cs.Space("rec709", "bt1886", "bt709")
    assert cs.parse("rec709").display
    assert cs.parse("ACEScg").transfer == "linear" and cs.parse("ACEScg").primaries == "ap1"
    s = cs.parse("slog3.sgamut3cine")
    assert (s.transfer, s.primaries, s.display) == ("slog3", "sgamut3cine", False)
    assert cs.parse("lin_sgamut3cine") == cs.Space("lin_sgamut3cine", "linear", "sgamut3cine")
    for bad in ("rec7099", "slog3.nope", "nope.ap1", "", "slog3/ap1"):
        with pytest.raises(cs.ColourSpaceError, match="unknown colour space"):
            cs.parse(bad)


def test_transfer_reference_points():
    assert cs.from_linear(0.18, "slog3") * 1023 == pytest.approx(420.0)
    assert cs.from_linear(0.0, "slog3") * 1023 == pytest.approx(95.0)
    assert cs.from_linear(0.18, "acescct") == pytest.approx((math.log2(0.18) + 9.72) / 17.52)
    assert cs.from_linear(0.0, "acescct") == pytest.approx(0.0729055341958355)
    assert cs.from_linear(0.18, "log3g10") == pytest.approx(1 / 3, abs=1e-5)
    assert cs.from_linear(0.5, "bt1886") == pytest.approx(0.5 ** (1 / 2.4))


@pytest.mark.parametrize("t", cs.TRANSFERS)
def test_transfer_round_trip(t):
    x = np.concatenate([np.linspace(0, 0.02, 21), np.geomspace(0.02, 40, 60)])
    if t == "bt1886":
        x = x[x <= 1]
    assert np.allclose(cs.to_linear(cs.from_linear(x, t), t), x, atol=1e-9, rtol=1e-9)


def test_matrices_match_reference():
    assert np.allclose(cs.rgb_to_rgb("ap1", "bt709"), AP1_TO_709, atol=1e-8)
    assert np.allclose(cs.rgb_to_rgb("sgamut3cine", "ap1"), SG3C_TO_AP1, atol=1e-8)
    for p in cs.PRIMARIES:
        assert cs.npm(p).sum(axis=1)[1] == pytest.approx(1.0)       # white -> Y = 1
        assert np.allclose(cs.rgb_to_rgb(p, "ap1") @ cs.rgb_to_rgb("ap1", p), np.eye(3))


def test_tone_and_lab():
    x = np.geomspace(1e-3, 15, 50)
    assert np.allclose(cs.untone(cs.tone(x)), x)
    lab = cs.lab(np.ones((1, 3)), "bt709")
    assert np.allclose(lab, [[100, 0, 0]], atol=1e-6)
    assert np.allclose(cs.lab(np.ones((1, 3)), "ap1"), [[100, 0, 0]], atol=1e-6)


def test_transform_final_to_offline_display():
    t = cs.Transform(cs.parse("acescg"), cs.parse("rec709"))
    grey = np.full((1, 3), 0.18)
    ref = t.final_to_ref(grey)
    assert np.allclose(ref, 0.18)                       # neutral stays neutral (CAT02)
    code = t.ref_to_offline_code(ref)
    assert np.allclose(t.offline_to_ref(code), ref)     # offline inversion round trip
    log = cs.Transform(cs.parse("acescg"), cs.parse("slog3_sgamut3cine"))
    assert np.allclose(log.offline_to_ref(log.ref_to_offline_code(ref)), ref)


# --- fit and neighbour rule ---------------------------------------------------------------
def _samples(rng, n=3000):
    """Scene-linear samples with real spread: log-normal level, random saturated chroma."""
    lum = np.exp(rng.normal(np.log(0.15), 1.0, n))[:, None]
    chroma = rng.dirichlet([1.2, 1.2, 1.2], n) * 3.0
    return np.clip(lum * (0.4 + 0.6 * chroma), 1e-4, 30)


LOOK = np.array([[1.05, -0.03, -0.02, 0.002], [-0.02, 1.02, 0.0, 0.002], [0.0, -0.04, 1.04, 0.003]])


def _shot(rng, key, D=None, look=LOOK, noise=0.01, outliers=0.1):
    t = cs.Transform(cs.parse("acescg"), cs.parse("rec709"))
    x_good = _samples(rng)                             # final, working space (AP1), correct
    x = x_good if D is None else x_good @ np.linalg.inv(D).T    # what the bad render holds
    f = t.final_to_ref(x)
    o = fit.predict(look, t.final_to_ref(x_good))
    o = o * (1 + rng.normal(0, noise, o.shape))
    k = rng.random(len(o)) < outliers
    o[k] = o[k] * rng.uniform(0.3, 3.0, (k.sum(), 3))  # misregistration / VFX the offline lacks
    return t, fit.ShotFit(key, f, o).fit(t)


@pytest.mark.smoke
def test_fit_affine_is_robust_to_outliers():
    rng = np.random.default_rng(1)
    _, s = _shot(rng, "a")
    assert np.allclose(s.M, LOOK, atol=0.01)
    assert (s.weights < 0.5).mean() > 0.05             # the planted outliers were down-weighted


def test_neighbour_rule_flags_the_confused_shot_only():
    rng = np.random.default_rng(2)
    D = cs.rgb_to_rgb("sgamut3cine", "ap1")            # S-Gamut3.Cine plate used as ACEScg
    shots = []
    for i in range(6):
        look = LOOK.copy()
        look[:, :3] *= 2 ** rng.normal(0, 0.1)         # mild per-shot offline grading
        t, s = _shot(rng, f"s{i}", D if i == 3 else None, look=look)
        shots.append(s)
    nb = fit.neighbour_scores(t, shots)
    sc = [r["colour"] for r in nb]
    assert int(np.argmax(sc)) == 3
    assert sc[3] > 3 * max(v for i, v in enumerate(sc) if i != 3), sc
    assert max(abs(r["stops"]) for r in nb) < 0.3
    ex = fit.explain(t, "ap1", shots[3].f, shots[3].M, fit.consensus(s.M for s in shots[:3]))
    named = fit.name_confusion(ex)
    assert named and named["key"] == "sgamut3cine_as_ap1", ex


@pytest.mark.parametrize("change", ["exposure", "balance"])
def test_plain_change_is_described_not_named(change):
    rng = np.random.default_rng(3)
    D = np.eye(3) * 1.4 if change == "exposure" else np.diag([1.10, 1.0, 0.95])
    t, good = _shot(rng, "g")
    _, bad = _shot(rng, "b", np.linalg.inv(D))          # final = D . good
    ex = fit.explain(t, "ap1", bad.f, bad.M, good.M)
    assert fit.name_confusion(ex) is None, ex
    desc = fit.describe(t, bad.f, bad.M, good.M)
    if change == "exposure":
        assert desc["exposure_stops"] == pytest.approx(math.log2(1.4), abs=0.05)
    else:
        assert desc["balance_pct"]["R"] > desc["balance_pct"]["G"] + 5
        assert desc["balance_pct"]["B"] < desc["balance_pct"]["G"]
    assert "exposure" in fit.plain(desc)


def test_lower_median_and_direction():
    assert fit.lower_median([1.0, 9.0]) == 1.0
    assert fit.lower_median([1.0, 2.0, 9.0]) == 2.0
    assert fit.lower_median([1.0, 2.0, 3.0, 9.0]) == 2.0
    assert math.isnan(fit.lower_median([]))
    assert fit.direction(1, 0) == "red" and fit.direction(0, -1) == "blue"
    assert fit.direction(1, -1) == "magenta" and fit.direction(-1, 0) == "green"


@pytest.mark.smoke
def test_vs_offline_described_from_samples_not_a_degenerate_fit():
    """Regression (real job 2026-12-01): on a shot whose channels move almost together the free
    3x4 fit was degenerate and the per-shot description against a graded display offline read
    +2.4 stops and +80..+310 % channel gains. Described from the paired samples (display light)
    it reports the planted grade."""
    rng = np.random.default_rng(5)
    t = cs.Transform(cs.parse("acescg"), cs.parse("rec709"))
    lum = rng.uniform(0.02, 0.6, 4000)
    x = lum[:, None] * (1 + rng.normal(0, 0.01, (4000, 3)))   # near-neutral, highly correlated
    f = t.final_to_ref(x)
    disp = np.clip(cs.tone(f) * np.array([0.92, 1.0, 1.04]), 0, 0.94)   # display-light grade
    s = fit.ShotFit("g", f, cs.untone(disp)).fit(t)
    ident = np.concatenate([np.eye(3), np.zeros((3, 1))], axis=1)
    d = fit.describe(t, s.f, s.M, ident, view=True, o=s.o, w=s.weights)
    assert d["domain"] == "display" and "display light" in fit.plain(d)
    assert abs(d["exposure_stops"]) < 0.1, d
    b = d["balance_pct"]
    assert b["R"] == pytest.approx(100 * (1 / 0.92 - 1), abs=2.5), d       # final redder
    assert b["B"] == pytest.approx(100 * (1 / 1.04 - 1), abs=2.5), d
