"""inputs.matte_offset (D38 addendum): the matte-to-render frame offset measured from the pictures
(edge correlation over candidate offsets). Smoke: `measure` on in-memory frames (numpy only).
Slow: `cmr check` end to end on an EXR final with a 1-frame slate whose comp matte is numbered
one frame earlier (render frame = matte frame + 1), as on a job where the slate was inserted
after the comp. Needs the analysis tier (numpy; OpenImageIO for the end-to-end test)."""
import json
import sys
from pathlib import Path

import pytest
import yaml

from cmr import analysis
from cmr.cli import main
from cmr.inputs import MatteInput

sys.path.insert(0, str(Path(__file__).parent))
pytestmark = pytest.mark.skipif(analysis.missing_modules(("numpy", "cv2")),
                                reason="analysis tier: no numpy/OpenCV")
needs_exr = pytest.mark.skipif(analysis.missing_modules(("OpenImageIO",)), reason="no OpenImageIO")
N = 10                       # moving frames (synth.comp: element 3 px per frame)


def shot(n=N, static=False):
    import synth
    fr = synth.comp("clean", n=n)
    if static:
        fr = [fr[0]] * n
    return [C for C, _a, _t in fr], [a for _C, a, _t in fr]


class _Frames:
    def __init__(self, arrs):
        self.arrs = arrs

    def read(self, i, channels=None, width=None):
        return self.arrs[i]


class _Seq:
    def __init__(self, first, n):
        self.first, self.names = first, {first + k: "x" for k in range(n)}


@pytest.mark.smoke
@pytest.mark.parametrize("truth,configured", [(1, 1), (1, None), (0, 1), (-2, 0)])
def test_measure_finds_the_offset(truth, configured):
    from cmr.checks.inputs_offset import measure
    rgb, alpha = shot()
    # render number r (1001..1010) shows picture r - 1001; matte number r - truth holds that
    # picture's alpha
    first_m = 1001 - truth
    mframes = _Frames([a[..., None] for a in alpha])
    m = MatteInput("f", "m.####.exr", offset=configured)
    res = measure(_Frames(rgb), lambda i: 1001 + i, m, _Seq(first_m, N), mframes,
                  samples=[3, 5, 7], search=3, width=256, min_margin=0.05)
    assert res["measured"] == truth, res
    assert res["margin"] > 0.05 and len(res["frames"]) >= 2      # near the ends a candidate lacks its matte frame


@pytest.mark.smoke
def test_static_matte_is_not_measurable():
    from cmr.checks.inputs_offset import measure
    rgb, alpha = shot(static=True)
    res = measure(_Frames(rgb), lambda i: 1001 + i, MatteInput("f", "m.####.exr", offset=1),
                  _Seq(1000, N), _Frames([a[..., None] for a in alpha]), samples=[3, 5, 7],
                  search=3, width=256, min_margin=0.05)
    assert res["measured"] is None and "no clear best offset" in res["reason"]


# --- end to end ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def slated(tmp_path_factory):
    if analysis.missing_modules(("OpenImageIO",)):
        pytest.skip("no OpenImageIO")
    import numpy as np
    from test_comp_fringe import write_exr
    d = tmp_path_factory.mktemp("matte_offset")
    (d / "final").mkdir()
    (d / "pre").mkdir()
    rgb, alpha = shot()
    write_exr(d / "final" / "sh.1000.exr", np.zeros_like(rgb[0]), ("R", "G", "B"))   # slate
    for k in range(N):
        write_exr(d / "final" / f"sh.{1001 + k:04d}.exr", rgb[k], ("R", "G", "B"))
        write_exr(d / "pre" / f"sh_matte.{1000 + k:06d}.exr", alpha[k][..., None], ("A",))
    (d / "s.yaml").write_text(yaml.safe_dump({"spec_version": 1, "video": {"fps": "24"}, "timing": {
        "head_layout": [{"type": "slate", "frames": 1}, {"type": "program"}]}}))
    (d / "p.yaml").write_text(yaml.safe_dump({"profile_version": 1, "name": "p", "checks": {
        "inputs.matte_offset": {}}}))
    return d


def run(d, offset):
    m = {"folder": "pre", "pattern": "sh_matte.######.exr"}
    if offset is not None:
        m["offset"] = offset
    (d / "job.yaml").write_text(yaml.safe_dump({"job_version": 1, "inputs": {"mattes": [m]}}))
    rc = main(["check", "--spec", str(d / "s.yaml"), "--profile", str(d / "p.yaml"), "--job",
               str(d / "job.yaml"), "--report", "json", "-o", str(d / "rep"), str(d / "final")])
    rep = json.loads((d / "rep" / "cmr_report_latest.json").read_text())
    return rc, [f for f in rep["files"][0]["findings"] if f["check_id"] == "inputs.matte_offset"]


@needs_exr
@pytest.mark.slow
def test_end_to_end_configured_unconfigured_wrong(slated):
    rc, (f,) = run(slated, 1)
    assert f["severity"] == "PASS" and "configured frame offset +1 confirmed" in f["message"]
    assert f["evidence"][0]["measured"] == 1 and f["frame_start"] >= 1      # slate not sampled
    rc, (f,) = run(slated, None)
    assert f["severity"] == "INFO" and "measured +1" in f["message"]
    assert "set inputs.mattes[0].offset: 1" in f["message"]
    rc, (f,) = run(slated, 0)
    assert f["severity"] == "WARN" and "configured frame offset +0 but the pictures show +1" \
        in f["message"], f["message"]
    assert rc == 1


@pytest.mark.smoke
def test_samples_avoid_input_ends():
    """Regression (real job 2026-12-01): a plate numbered exactly like the program (1001-1151 for
    render 1001-1151) was "not measurable" in fast mode, because the two samples were the
    program's first and last frames, where the +-search window runs off the plate's ends."""
    from types import SimpleNamespace as NS
    from cmr.checks.inputs_offset import SourceOffset, covered
    frames = NS(available=list(range(152)), count=152)           # file 0 = slate, 1..151 picture
    ctx = NS(params={}, quality="fast", timeline=NS(program_start=1, program_end=151))
    plate = MatteInput("f", "p.####.exr", offset=0)
    seq = _Seq(1001, 151)                                         # 1001..1151
    ok = covered(1000, plate, seq, 3)
    old = SourceOffset()._samples(ctx, frames)
    assert old == [1, 151] and not any(ok(i) for i in old)       # what failed before
    new = SourceOffset()._samples(ctx, frames, ok)
    assert len(new) == 2 and all(ok(i) for i in new)
    assert new == [4, 148]
