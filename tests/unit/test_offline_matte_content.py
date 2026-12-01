"""offline.matte (D36 addendum) and offline.content (D42) numeric cores on synthetic arrays, plus
the shot-type rule. Needs numpy and OpenCV (analysis tier)."""
import numpy as np
import pytest

from cmr import analysis

pytestmark = pytest.mark.skipif(analysis.missing_modules(("numpy", "cv2")),
                                reason="analysis tier: no numpy/OpenCV")
H, W = 270, 480


def picture(seed, k=12):
    import cv2
    rng = np.random.default_rng(seed)
    out = []
    for i in range(k):
        f = cv2.resize(rng.uniform(0.15, 0.85, (9, 16)).astype(np.float32), (W, H),
                       interpolation=cv2.INTER_CUBIC)
        out.append(np.clip(f + 0.05 * rng.normal(size=(H, W)).astype(np.float32), 0, 1))
    return np.stack(out)


def letterbox(lumas, aspect, burn_in=True):
    out = lumas.copy()
    bar = int(round((1 - (W / H) / aspect) / 2 * H))
    out[:, :bar] = 0.01
    out[:, H - bar:] = 0.01
    if burn_in:                              # text in the bottom bar (35 % of the row width)
        out[:, H - bar // 2 - 4:H - bar // 2 + 4, int(0.3 * W):int(0.65 * W)] = 0.9
    return out


@pytest.mark.smoke
def test_matte_detected_with_burn_in_and_compared():
    from cmr.checks.offline import matte as Mt
    det = Mt.detect(letterbox(picture(1), 2.39))
    assert det["bars"] and abs(det["aspect"] - 2.39) < 0.03, det
    assert Mt.compare(det, {"aspect": 2.39})[0] == "ok"
    assert Mt.compare(det, {"aspect": 1.85})[0] == "mismatch"
    assert Mt.compare(det, "none")[0] == "mismatch"
    st, msg = Mt.compare(det, None)
    assert st == "undeclared" and "aspect: 2.39" in msg
    no = Mt.detect(picture(2))
    assert not no["bars"] and Mt.compare(no, {"aspect": 2.39})[0] == "mismatch"
    assert Mt.compare(no, "none")[0] == "ok"


def test_matte_185_and_pillarbox_and_dark():
    from cmr.checks.offline import matte as Mt
    d = Mt.detect(letterbox(picture(3), 1.85, burn_in=False))
    assert abs(d["aspect"] - 1.85) < 0.03
    pb = picture(4)
    pb[:, :, :60] = 0.0
    pb[:, :, W - 60:] = 0.0
    d = Mt.detect(pb)
    assert d["left"] > 0.1 and d["top"] == 0 and d["aspect"] < W / H
    dark = Mt.detect(np.zeros((4, H, W), np.float32))
    assert Mt.compare(dark, {"aspect": 2.39})[0] == "unknown"


def test_exclusion_mask_union():
    from cmr.checks.offline import matte as Mt
    det = Mt.detect(letterbox(picture(1), 2.39))
    m = Mt.exclusion_mask((W, H), det, None, [{"x0": 0.0, "y0": 0.5, "x1": 0.1, "y1": 0.6}])
    assert m[0].all() and m[-1].all() and m[H // 2 + 5, 5] and not m[H // 2 - 20, W // 2]
    m2 = Mt.exclusion_mask((W, H), None, {"aspect": 2.39})       # declared only
    assert m2[0].all() and not m2[H // 2].any()


@pytest.mark.smoke
def test_content_identity_gate_and_missing_element():
    """Invariant: the same picture under a grade (gain, offset, gamma) reproduces ~all of the
    offline's structure; a blurred-away element lowers the share by about its edge share."""
    import cv2
    from cmr.checks.offline import content as Ct
    rng = np.random.default_rng(5)
    base = np.clip(cv2.resize(rng.uniform(0, 1, (40, 70)).astype(np.float32), (W, H),
                              interpolation=cv2.INTER_NEAREST), 0, 1)
    off = np.repeat(base[..., None], 3, -1)
    graded = np.clip(0.8 * off ** 1.3 + 0.05, 0, 1)
    use = np.ones((H, W), bool)
    r = Ct.edge_match(off, graded, use)
    assert r["share"] > 0.95, r["share"]
    miss = graded.copy()
    miss[60:200, 150:330] = cv2.GaussianBlur(graded, (0, 0), 15)[60:200, 150:330]
    r2 = Ct.edge_match(off, miss, use)
    assert 0.55 < r2["share"] < 0.9, r2["share"]
    other = np.repeat(np.clip(cv2.resize(np.random.default_rng(9).uniform(0, 1, (40, 70))
                                         .astype(np.float32), (W, H),
                                         interpolation=cv2.INTER_NEAREST), 0, 1)[..., None], 3, -1)
    assert Ct.edge_match(off, other, use)["share"] < 0.15
    flat = np.full((H, W, 3), 0.4, np.float32)
    assert Ct.edge_match(flat, flat, use)["share"] is None


@pytest.mark.smoke
def test_shot_type_set_or_inferred():
    from types import SimpleNamespace as NS
    from cmr.checks.offline.check import shot_type
    from cmr.inputs import JobInputs, SourceInput
    two = JobInputs(sources=[SourceInput("a"), SourceInput("b")])
    assert shot_type(NS(spec={}, inputs=two)) == ("split_screen", "inferred: 2 source plates")
    assert shot_type(NS(spec={}, inputs=JobInputs()))[0] == "plain"
    assert shot_type(NS(spec={"job": {"shot_type": "comp"}}, inputs=two)) == ("comp", "set in the job")
