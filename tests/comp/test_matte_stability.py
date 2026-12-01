"""inputs.matte_stability (D43): matte flicker over time. Smoke = invariant gates on small
synthetic mattes (tests/comp/matte_synth.py): a constant and a smoothly moving matte give no
finding, an element entering, a fade and a cut are not flicker, a planted 1-frame global dip,
a 2-frame local dip, soft noise and pumping are found as their kind. Slow = `cmr check` end to
end on an EXR final with a matte input (offset, gap, red matte). Needs numpy + OpenCV
(OpenImageIO for end to end); skipped cleanly without."""
import json
import sys
from pathlib import Path

import pytest
import yaml

from cmr import analysis
from cmr.cli import main

sys.path.insert(0, str(Path(__file__).parent))
pytestmark = pytest.mark.skipif(analysis.missing_modules(("numpy", "cv2")),
                                reason="analysis tier: no numpy/OpenCV")
needs_exr = pytest.mark.skipif(analysis.missing_modules(("OpenImageIO",)), reason="no OpenImageIO")
SIZE = (384, 216)          # matte_synth scales its geometry to the width (1920 = 1.0)


def run(alphas, cuts=(), **kw):
    """Regions (above the default thresholds) and pumping events of a list of mattes."""
    from cmr.checks.comp import flicker
    cfg = flicker.FlickerCfg(scale=1920 / SIZE[0], **kw)     # geometry as on a 1920 raster
    segs, cur = [], []
    for i in range(len(alphas)):
        if i in cuts and cur:
            segs.append(cur)
            cur = []
        cur.append(i)
    segs.append(cur)
    regs, pump = [], []
    for s in segs:
        r = flicker.analyse_segment(s, lambda f: alphas[f], cfg)
        regs += r["regions"]
        pump += r["pumping"]
    return regs, pump


def kinds(regs):
    return sorted({r.features["kind"] for r in regs})


@pytest.mark.smoke
@pytest.mark.parametrize("scene", ["static", "move", "enter", "fade", "cut", "sway"])
def test_clean_mattes_give_nothing(scene):
    import matte_synth as ms
    al, meta = ms.scene(scene, n=14, size=SIZE, seed=1)
    regs, pump = run(al, meta["cuts"])
    assert not regs and not pump, [(r.frame, r.score, r.features) for r in regs] + pump


@pytest.mark.smoke
def test_global_dip_found_on_its_frame():
    import matte_synth as ms
    al, _ = ms.scene("move", n=12, size=SIZE, seed=1)
    pa, truth, info = ms.plant(al, "global", amount=0.10, frames=[6])
    regs, _ = run(pa)
    assert kinds(regs) == ["global"], [(r.frame, r.score, r.features) for r in regs]
    (r,) = regs
    assert r.frame == 6 and r.features["sign"] == "dip" and abs(r.score - 10) < 1.0


@pytest.mark.smoke
def test_local_two_frame_dip_found_as_one_run():
    import matte_synth as ms
    al, _ = ms.scene("move", n=12, size=SIZE, seed=1)
    pa, truth, info = ms.plant(al, "local", amount=0.5, run=2, frames=[5])
    regs, _ = run(pa)
    loc = [r for r in regs if r.features["kind"] == "local"]
    assert {r.frame for r in loc} == {5, 6}, [(r.frame, r.score) for r in regs]
    assert all(r.features["run_frames"] == 2 and r.features["sign"] == "dip" for r in loc)
    ys, xs = truth[5].nonzero()
    x, y, w, h = loc[0].bbox                 # native px of a 1920 raster: scale back
    s = 1920 / SIZE[0]
    assert x / s <= xs.mean() <= (x + w) / s and y / s <= ys.mean() <= (y + h) / s


@pytest.mark.smoke
def test_soft_noise_and_pumping_found():
    import matte_synth as ms
    al, _ = ms.scene("move", n=12, size=SIZE, seed=1)
    pa, *_ = ms.plant(al, "soft", amount=0.15)
    regs, pump = run(pa)
    assert "soft" in kinds(regs) and "global" not in kinds(regs) and not pump
    al, _ = ms.scene("move", n=24, size=SIZE, seed=1)
    pa, *_ = ms.plant(al, "pumping", amount=0.10, period=4)
    _regs, pump = run(pa)
    assert len(pump) == 1 and pump[0]["period"] == 4.0 and pump[0]["amplitude"] > 3


@pytest.mark.smoke
def test_never_across_a_cut():
    """A planted dip on the first frame after a cut has no left anchor in its shot: no verdict
    (and the cut itself is not flicker)."""
    import matte_synth as ms
    al, meta = ms.scene("cut", n=14, size=SIZE, seed=1)
    c = meta["cuts"][0]
    pa, *_ = ms.plant(al, "global", amount=0.15, frames=[c])
    regs, _ = run(pa, meta["cuts"])
    assert not regs
    regs, _ = run(pa, ())                    # without the cut list the jump is compared across it
    assert regs


# --- end to end ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def job(tmp_path_factory):
    if analysis.missing_modules(("OpenImageIO",)):
        pytest.skip("no OpenImageIO")
    import numpy as np
    import matte_synth as ms
    from test_comp_fringe import write_exr
    d = tmp_path_factory.mktemp("matte_stability")
    (d / "final").mkdir()
    (d / "pre").mkdir()
    n = 12
    al, _ = ms.scene("move", n=n, size=SIZE, seed=2)
    pa, *_ = ms.plant(al, "global", amount=0.12, frames=[6])
    write_exr(d / "final" / "sh.1000.exr", np.zeros((SIZE[1], SIZE[0], 3), np.float32), ("R", "G", "B"))
    for k in range(n):                       # render 1001..1012 (+ slate 1000)
        write_exr(d / "final" / f"sh.{1001 + k:04d}.exr", np.full((SIZE[1], SIZE[0], 3), 0.18,
                  np.float32), ("R", "G", "B"))
        if k != 10:                          # matte gap at matte 1009 (render 1011)
            write_exr(d / "pre" / f"m.{1000 + k:04d}.exr", pa[k][..., None], ("A",))
    (d / "s.yaml").write_text(yaml.safe_dump({"spec_version": 1, "video": {"fps": "24"}, "timing": {
        "head_layout": [{"type": "slate", "frames": 1}, {"type": "program"}]}}))
    (d / "p.yaml").write_text(yaml.safe_dump({"profile_version": 1, "name": "p", "checks": {
        # tile 16: the 384 px matte's element is smaller than the 4 tiles of 64 px a global
        # verdict needs (it would be reported as local)
        "inputs.matte_stability": {"matte_out": str(d / "red"), "tile": 16}}}))
    (d / "job.yaml").write_text(yaml.safe_dump({"job_version": 1, "inputs": {"mattes": [
        {"folder": "pre", "pattern": "m.####.exr", "offset": 1}]}}))
    return d


@needs_exr
@pytest.mark.slow
def test_end_to_end(job):
    d = job
    rc = main(["check", "--spec", str(d / "s.yaml"), "--profile", str(d / "p.yaml"), "--job",
               str(d / "job.yaml"), "--report", "json", "-o", str(d / "rep"), str(d / "final")])
    rep = json.loads((d / "rep" / "cmr_report_latest.json").read_text())
    fs = [f for f in rep["files"][0]["findings"] if f["check_id"] == "inputs.matte_stability"]
    hits = [f for f in fs if f["evidence"][0]["kind"].startswith("flicker_")]
    assert len(hits) == 1, [f["message"] for f in fs]
    f, e = hits[0], hits[0]["evidence"][0]
    # matte frame 1006 (index 6) = render frame 1007 = file frame 7 (slate = file frame 0)
    assert f["severity"] == "WARN" and f["frame_start"] == f["frame_end"] == 7
    assert e["kind"] == "flicker_global" and e["matte_frames"] == [1006, 1006]
    assert e["raster"] == list(SIZE) and len(e["bbox"]) == 4
    assert "whole-matte opacity dip 12.0 %" in f["message"] and "matte frame 1006" in f["message"]
    (summ,) = [f for f in fs if f["evidence"][0]["kind"] == "summary"]
    ser = summ["evidence"][0]["series"]
    assert 11 not in ser["frames"] and 10 in ser["frames"]     # gap: render 1011 has no matte
    assert summ["evidence"][0]["segments"] == 2
    assert rep["inputs"]["used"]["mattes"] and "inputs.matte_stability" in rep["inputs"]["used"]["mattes"]
    assert sorted(p.name for p in (d / "red").iterdir()) == ["inputs_matte_stability.1007.exr"]
    assert rc == 1


@needs_exr
@pytest.mark.slow
def test_category_region_waiver(job, tmp_path):
    """A reviewed flicker area is cleared with a category waiver with a region (no fingerprint:
    per-finding fingerprints are of the render, not the matte, and not built for sequences)."""
    d = job
    args = ["check", "--spec", str(d / "s.yaml"), "--profile", str(d / "p.yaml"), "--job",
            str(d / "job.yaml"), "--report", "json"]
    main(args + ["-o", str(tmp_path / "a"), str(d / "final")])
    rep = json.loads((tmp_path / "a" / "cmr_report_latest.json").read_text())
    (f,) = [f for f in rep["files"][0]["findings"]
            if f["evidence"][0]["kind"].startswith("flicker_")]
    x, y, w, h = f["evidence"][0]["bbox"]
    wfile = tmp_path / "w.yaml"
    assert main(["waive", "--category", "inputs.matte_stability", "--region", f"{x},{y},{w},{h}",
                 "--raster", f"{SIZE[0]}x{SIZE[1]}", "--max-severity", "warn", "--reason",
                 "accepted", "-o", str(wfile)]) == 0
    rc = main(args + ["-o", str(tmp_path / "b"), "--waivers", str(wfile), str(d / "final")])
    rep2 = json.loads((tmp_path / "b" / "cmr_report_latest.json").read_text())
    assert rc == 0 and rep2["summary"]["counts"].get("WAIVED") == 1
