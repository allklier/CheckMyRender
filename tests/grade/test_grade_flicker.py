"""grade.flicker: smoke = invariant gates on small synthetic frames (no stock media): a clean
graded render with a slow grade animation, a light flickering in BOTH render and reference and
a cut give nothing; a planted 1-frame local gain jump, a 2-frame run and a whole-frame jump are
found as their kind on the right frames. Slow = `cmr check` end to end on two ProRes movies."""
import json
import sys
from pathlib import Path

import pytest
import yaml

from cmr import analysis

sys.path.insert(0, str(Path(__file__).parent))
pytestmark = pytest.mark.skipif(analysis.missing_modules(("numpy", "cv2")),
                                reason="analysis tier: no numpy/OpenCV")
N, H, W = 14, 144, 256


def reference(seed=1, cut=None):
    import cv2
    import numpy as np
    rng = np.random.default_rng(seed)
    big = cv2.GaussianBlur(rng.random((H + 40, W + 60, 3)).astype(np.float32), (0, 0), 5)
    big = 0.15 + 0.7 * (big - big.min()) / (big.max() - big.min())
    other = big[::-1, ::-1].copy()
    out = []
    for i in range(N):
        src = other if cut is not None and i >= cut else big
        out.append(src[20:20 + H, 2 * i:2 * i + W])      # pans 2 px/frame
    return np.stack(out).astype(np.float32)


def graded(ref):
    import numpy as np
    g = 1 + 0.06 * np.arange(N) / (N - 1)                 # slow grade animation
    return np.clip(ref ** 0.9 * np.array([1.03, 1, 0.94], np.float32) * g[:, None, None, None],
                   0, 1).astype(np.float32)


def blob(cx=0.6, cy=0.5, r=0.12):
    import numpy as np
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    d = np.sqrt((xx - cx * W) ** 2 + (yy - cy * H) ** 2) / (r * W)
    return (np.clip(1.5 - d, 0, 1) ** 2)[..., None].astype(np.float32)


def detect(ren, ref, cuts=()):
    from cmr.checks.grade import core
    import surrogate as S
    return S.detect(ren, ref, core.GradeCfg(tile=16), cuts)


@pytest.mark.smoke
def test_clean_light_and_cut_give_nothing():
    ref = reference()
    regs, glob = detect(graded(ref), ref)
    assert not regs and not glob, [(r.frame, r.score) for r in regs] + glob
    lit = ref.copy()
    lit[6] = (lit[6] * (1 + 0.3 * blob(0.3, 0.4))).clip(0, 1)     # a light in the SOURCE
    regs, glob = detect(graded(lit), lit)
    assert not regs and not glob
    cref = reference(cut=7)
    regs, glob = detect(graded(cref), cref, cuts=(7,))
    assert not regs and not glob


@pytest.mark.smoke
def test_local_and_global_flicker_found():
    ref = reference()
    ren = graded(ref)
    one = ren.copy()
    one[5] = (one[5] * (1 + 0.05 * blob())).clip(0, 1)
    regs, glob = detect(one, ref)
    assert [r.frame for r in regs] == [5] and not glob
    assert regs[0].features["sign"] == "up" and regs[0].features["run_frames"] == 1
    x, y, w, h = regs[0].bbox
    assert x <= 0.6 * W <= x + w and y <= 0.5 * H <= y + h
    two = ren.copy()
    two[8:10] = (two[8:10] * (1 - 0.05 * blob())).clip(0, 1)
    regs, _ = detect(two, ref)
    assert [(r.frame, r.features["run_frames"], r.features["sign"]) for r in regs] == [(8, 2, "dip")]
    gl = ren.copy()
    gl[4] = (gl[4] * 1.04).clip(0, 1)
    regs, glob = detect(gl, ref)
    assert not regs and [g[0] for g in glob] == [4]


@pytest.mark.slow
def test_cmr_check_end_to_end(tmp_path):
    from cmr.cli import main
    import surrogate as S
    ref = reference()
    ren = graded(ref)
    ren[5] = (ren[5] * (1 + 0.06 * blob())).clip(0, 1)
    S.write_movie(tmp_path / "render.mov", ren)
    S.write_movie(tmp_path / "ref.mov", ref)
    (tmp_path / "spec.yaml").write_text(yaml.safe_dump({"spec_version": 1,
                                                        "video": {"fps": "24000/1001"}}))
    (tmp_path / "profile.yaml").write_text(yaml.safe_dump({
        "profile_version": 1, "name": "p",
        "checks": {"grade.flicker": {"severity": "warn", "tile": 16}}}))
    (tmp_path / "job.yaml").write_text(yaml.safe_dump({
        "job_version": 1, "job": {"id": "gf"}, "spec": "spec.yaml", "profile": "profile.yaml",
        "output": "rep", "inputs": {"offline": {"file": "ref.mov"}}}))
    rc = main(["check", "--job", str(tmp_path / "job.yaml"), str(tmp_path / "render.mov")])
    rep = json.loads((tmp_path / "rep" / "cmr_report_latest.json").read_text())
    fs = [f for f in rep["files"][0]["findings"] if f["check_id"] == "grade.flicker"]
    hits = [f for f in fs if f["evidence"][0]["kind"].startswith("flicker_")]
    assert rc == 1 and len(hits) == 1, [f["message"] for f in fs]
    f = hits[0]
    assert f["frame_start"] == 5 and f["severity"] == "WARN"
    assert f["evidence"][0]["raster"] == [W, H]


@pytest.mark.smoke
def test_v3_crushed_shadow_and_noise_floor():
    """v3 gates: a render-only change in a crushed shadow (render luma ~0.01-0.03, invisible,
    the real-file false positive) is not judged; the per-shot noise floor raises the local
    threshold on noisy residuals and leaves it at thresholds.local on clean ones."""
    import numpy as np
    from cmr.checks.grade import core
    ref = reference()
    ren = graded(ref)
    m = blob()[..., 0] > 0.2
    ren[:, m] = 0.012                       # crushed to near black in the render
    bump = ren.copy()
    bump[5][m] = 0.024                      # a large ratio (+100 %), +0.012 code value
    regs, glob = detect(bump, ref)
    assert not regs and not glob
    cfg = core.GradeCfg()
    fr = list(range(6))
    rng = np.random.default_rng(0)
    quiet = {(i, i - 1): np.zeros((4, 4, 3), np.float32) for i in fr[1:]}
    noisy = {k: rng.normal(0, 0.01, (4, 4, 3)).astype(np.float32) for k in quiet}
    assert core.local_threshold(fr, quiet, cfg) == cfg.thresholds["local"]
    assert core.local_threshold(fr, noisy, cfg) > 0.04


@pytest.mark.smoke
def test_confidence_ranking_and_params():
    """Ranking gates: a lone finding in a static, smooth area of a calm shot ranks above the same
    score in a crowded, moving, textured shot; components stay in 0..1; the profile params
    (thresholds, guards, min_confidence, rank) are strict and reach the settings."""
    import numpy as np
    from jsonschema import ValidationError, validate
    from cmr.checks.grade import core
    from cmr.checks.grade.check import GradeFlicker
    rp = core.RANK
    calm = {"activity_local": 0.002, "motion_local": 0.0005, "activity_shot": 0.003,
            "motion_shot": 0.001, "texture": 0.002}
    busy = {"activity_local": 0.05, "motion_local": 0.01, "activity_shot": 0.04,
            "motion_shot": 0.008, "texture": 0.03}
    c1, k1 = core.confidence(calm, 4.7, 0.022, 1, rp)
    c2, k2 = core.confidence(busy, 4.7, 0.022, 10, rp)
    assert 0 < c2 < c1 <= 1 and k1["isolation"] > k2["isolation"]
    assert all(0 <= k1[k] <= 1 for k in ("visibility", "isolation", "texture"))
    assert core.confidence(calm, 2.2, 0.022, 1, rp)[0] < c1      # at the noise floor: low
    stats = {f: np.zeros((4, 4, 3), np.float32) for f in range(10)}
    stats[5][1, 1] = [0.1, 0.02, 0.05]
    feat = core.track_features([5], 1, (1, 2, 1, 2), stats, list(range(10)), rp)
    assert feat["texture"] == pytest.approx(0.05 / 3, rel=1e-4)       # frames 4..6, box only
    schema = GradeFlicker.params_schema
    validate({"min_confidence": 0.3, "noise_k": 4, "lo_render": 0.04, "max_shear": 0.8,
              "rank": {"weights": {"texture": 0}, "crowd": 3}}, schema)
    with pytest.raises(ValidationError):
        validate({"rank": {"wieghts": {}}}, schema)

    class Ctx:
        quality = "high"
        params = {"rank": {"weights": {"texture": 0}}, "noise_k": 4}
    p = GradeFlicker().settings(Ctx)
    assert p["rank"]["weights"] == {"visibility": 0.5, "isolation": 1.0, "texture": 0}
    assert p["noise_k"] == 4 and p["min_confidence"] == 0.0
