"""comp.dark_fringe / comp.bright_fringe (D37): invariant gates on synthetic comps (smoke) and
the check end to end on a small EXR sequence and a ProRes movie (needs the analysis tier:
numpy, OpenCV, OpenImageIO; skipped cleanly without)."""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import jsonschema
import pytest
import yaml

from cmr import analysis
from cmr.cli import main
from cmr.schemas import REPORT_SCHEMA

sys.path.insert(0, str(Path(__file__).parent))
pytestmark = pytest.mark.skipif(analysis.missing_modules(("numpy", "cv2")),
                                reason="analysis tier: no numpy/OpenCV")
needs_exr = pytest.mark.skipif(analysis.missing_modules(("OpenImageIO",)), reason="no OpenImageIO")


THR = 25.0     # comp.dark_fringe / bright_fringe default threshold (fringe.py)


def regions(defect, sign, with_matte, **kw):
    import synth
    from cmr.checks.comp import core
    cfg, mcfg = core.FringeCfg(), core.ModelCfg()
    out = []
    for i, (C, a, truth) in enumerate(synth.comp(defect, **kw)):
        r = core.fringe_frame(i, C, sign, cfg, mcfg, alphas=[a] if with_matte else None)
        out.append((r, truth))
    return out


def on_truth(r, truth):
    return truth[r.ys, r.xs].mean() >= 0.3


@pytest.mark.smoke
@pytest.mark.parametrize("with_matte", [False, True])
@pytest.mark.parametrize("sign", [-1, 1])
def test_clean_premultiplied_over_gives_no_fringe(sign, with_matte):
    for regs, _t in regions("clean", sign, with_matte, n=2):
        assert not [r for r in regs if r.score >= THR], [(r.score, r.features) for r in regs]


@pytest.mark.smoke
@pytest.mark.parametrize("with_matte", [False, True])
def test_double_premultiply_is_found(with_matte):
    for regs, truth in regions("double_premult", -1, with_matte, n=2):
        hits = [r for r in regs if r.score >= THR and on_truth(r, truth)]
        assert hits, [(r.score, r.features) for r in regs]
        assert not [r for r in regs if r.score >= THR and not on_truth(r, truth)]


@pytest.mark.smoke
@pytest.mark.parametrize("with_matte", [False, True])
def test_missing_premultiply_is_found_as_bright(with_matte):
    for regs, truth in regions("missing_premult", 1, with_matte, n=2):
        assert [r for r in regs if r.score >= THR and on_truth(r, truth)]


@pytest.mark.smoke
def test_sharpened_clean_is_not_a_dark_fringe():
    for regs, _t in regions("sharpened", -1, False, n=2):
        assert not [r for r in regs if r.score >= THR], [(r.score, r.features) for r in regs]


@pytest.mark.smoke
def test_premult_model_k():
    import numpy as np
    import synth
    from cmr.checks.comp import core
    for defect, lo, hi in (("clean", -0.15, 0.15), ("double_premult", -1.2, -0.8),
                           ("missing_premult", 1.0, 20.0)):
        C, a, _ = synth.comp(defect)[0]
        k, band = core.premult_k(C, a)
        assert lo <= float(np.median(k[band])) <= hi, defect


@pytest.mark.smoke
def test_depth_limit_and_matte_factor():
    import numpy as np
    from cmr.checks.comp import core
    assert core.premult_depth_limit(1.0, -1) == pytest.approx(np.log2(4 / 3), abs=1e-4)
    assert core.premult_depth_limit(4.0, -1) == pytest.approx(-np.log2(1 - 1 / 16), abs=1e-4)
    assert core.premult_depth_limit(1.0, 1) == pytest.approx(1.0)
    assert core.matte_factor(0) == 2.0 and core.matte_factor(100) == 0.25
    assert 0.25 < core.matte_factor(8) < 2.0


@pytest.mark.smoke
def test_default_threshold_matches():
    from cmr.checks.comp.fringe import DarkFringe, BrightFringe
    assert DarkFringe.defaults["threshold"] == BrightFringe.defaults["threshold"] == THR


@pytest.mark.smoke
def test_tracks_never_cross_a_cut_and_budget_per_shot():
    from cmr.checks.comp import core
    regs = [core.Region(f, [100, 100, 20, 4], 80, 50.0, 50.0) for f in range(6)]
    tracks = core.link_tracks(regs, 1, cuts=[3])
    assert sorted((t.first, t.last) for t in tracks) == [(0, 2), (3, 5)]
    far = [core.Region(f, [100 + 200 * f, 100, 20, 4], 80, 40.0 + f, 0) for f in range(3)]
    assert len(core.link_tracks(far, 1)) == 3
    kept, over = core.select(tracks + core.link_tracks(far, 1), 30, 1, cuts=[3])
    assert len(kept) == 2 and len(over) == 3


# --- end to end ---------------------------------------------------------------------------
def write_exr(path, arr, names):
    import numpy as np
    import OpenImageIO as oiio
    h, w, c = arr.shape
    spec = oiio.ImageSpec(w, h, c, oiio.FLOAT)
    spec.channelnames = names
    o = oiio.ImageOutput.create(str(path))
    o.open(str(path), spec)
    o.write_image(np.ascontiguousarray(arr, np.float32))
    o.close()


def run(tmp_path, target, checks, job=None):
    (tmp_path / "s.yaml").write_text(yaml.safe_dump({"spec_version": 1, "video": {"fps": "24"}}))
    (tmp_path / "p.yaml").write_text(yaml.safe_dump({"profile_version": 1, "name": "p",
                                                     "checks": checks}))
    args = ["check", "--spec", str(tmp_path / "s.yaml"), "--profile", str(tmp_path / "p.yaml"),
            "--report", "json", "-o", str(tmp_path / "rep"), str(target)]
    args += ["--job", str(job)] if job else ["--no-job"]
    rc = main(args)
    rep = json.loads((tmp_path / "rep" / "cmr_report_latest.json").read_text())
    jsonschema.validate(rep, REPORT_SCHEMA)
    return rc, rep


@pytest.fixture(scope="module")
def exr_shot(tmp_path_factory):
    if analysis.missing_modules(("OpenImageIO",)):
        pytest.skip("no OpenImageIO")
    import synth
    d = tmp_path_factory.mktemp("comp")
    (d / "final").mkdir()
    (d / "pre").mkdir()
    for k, (C, a, _t) in enumerate(synth.comp("double_premult", n=4)):
        write_exr(d / "final" / f"sh.{1001 + k:04d}.exr", C, ("R", "G", "B"))
        write_exr(d / "pre" / f"sh_matte.{1001 + k:04d}.exr", a[..., None], ("A",))
    return d


@needs_exr
@pytest.mark.slow
def test_exr_sequence_end_to_end_with_matte_and_red_matte(exr_shot, tmp_path):
    out = tmp_path / "redmatte"
    job = exr_shot / "job.yaml"
    job.write_text(yaml.safe_dump({"job_version": 1, "inputs": {"mattes": [
        {"folder": "pre", "pattern": "sh_matte.####.exr", "channel": "A"}]}}))
    rc, rep = run(tmp_path, exr_shot / "final", {
        "comp.dark_fringe": {"matte_out": str(out)}, "comp.bright_fringe": {}}, job=job)
    fs = rep["files"][0]["findings"]
    dark = [f for f in fs if f["check_id"] == "comp.dark_fringe"]
    assert dark and all(f["severity"] == "WARN" for f in dark)
    ev = dark[0]["evidence"][0]
    x, y, w, h = ev["bbox"]
    assert ev["raster"] == [256, 256] and w >= 1 and h >= 1 and ev["mattes"] == 1
    assert ev["kind"] == "dark_fringe" and ev["factors"]["matte"] == 2.0
    assert dark[0]["timecode_start"] and dark[0]["frame_end"] >= dark[0]["frame_start"]
    assert [f["severity"] for f in fs if f["check_id"] == "comp.bright_fringe"] == ["PASS"]
    assert rep["inputs"]["used"]["mattes"] == ["comp.bright_fringe", "comp.dark_fringe"]
    files = sorted(p.name for p in out.iterdir())
    assert files and all(p.startswith("comp_dark_fringe.10") for p in files)
    assert rc == 1


@needs_exr
@pytest.mark.slow
def test_movie_end_to_end_without_matte(exr_shot, tmp_path):
    import numpy as np
    import synth
    if not shutil.which("ffmpeg") or analysis.missing_modules(("akcommon",)):
        pytest.skip("needs ffmpeg and akcommon")
    mov = tmp_path / "sh.mov"
    frames = synth.comp("double_premult", n=4)
    raw = b"".join((np.clip(C, 0, 1) ** (1 / 2.4) * 65535 + 0.5).astype("<u2").tobytes()
                   for C, _a, _t in frames)
    subprocess.run(["ffmpeg", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb48le", "-s",
                    "256x256", "-r", "24", "-i", "-", "-c:v", "prores_ks", "-profile:v", "4444",
                    "-pix_fmt", "yuv444p10le", "-color_trc", "bt709", "-colorspace", "bt709",
                    "-color_primaries", "bt709", str(mov)], input=raw, check=True)
    rc, rep = run(tmp_path, mov, {"comp.dark_fringe": {}})
    dark = [f for f in rep["files"][0]["findings"] if f["check_id"] == "comp.dark_fringe"]
    assert dark[0]["severity"] == "WARN", dark
    assert dark[0]["evidence"][0]["transfer"] == "bt1886"
    assert dark[0]["evidence"][0]["mattes"] == 0


@needs_exr
@pytest.mark.slow
def test_category_region_waiver_covers_the_fringe(exr_shot, tmp_path):
    (tmp_path / "a").mkdir()
    rc, rep = run(tmp_path / "a", exr_shot / "final", {"comp.dark_fringe": {}})
    (f,) = [f for f in rep["files"][0]["findings"] if f["check_id"] == "comp.dark_fringe"]
    x, y, w, h = f["evidence"][0]["bbox"]
    wfile = tmp_path / "w.yaml"
    assert main(["waive", "--category", "comp.dark_fringe", "--region", f"{x},{y},{w},{h}",
                 "--raster", "256x256", "--max-severity", "warn", "--reason", "known edge",
                 "-o", str(wfile)]) == 0
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "s.yaml").write_text((tmp_path / "a" / "s.yaml").read_text())
    (tmp_path / "b" / "p.yaml").write_text((tmp_path / "a" / "p.yaml").read_text())
    rc = main(["check", "--spec", str(tmp_path / "b" / "s.yaml"), "--profile",
               str(tmp_path / "b" / "p.yaml"), "--report", "json", "-o", str(tmp_path / "b" / "rep"),
               "--no-job", "--waivers", str(wfile), str(exr_shot / "final")])
    rep2 = json.loads((tmp_path / "b" / "rep" / "cmr_report_latest.json").read_text())
    assert rc == 0 and rep2["summary"]["counts"].get("WAIVED") == 1


@needs_exr
@pytest.mark.slow
def test_all_comp_checks_run_end_to_end(exr_shot, tmp_path):
    """Every comp.* check runs on a sequence without inputs (edge_sharpness SKIPPED: it needs
    mattes) and with the matte input; findings always carry bbox + raster."""
    checks = {c: {} for c in ("comp.dark_fringe", "comp.bright_fringe", "comp.spill",
                              "comp.matte_chatter", "comp.matte_holes", "comp.edge_sharpness",
                              "comp.grain_mismatch")}
    (tmp_path / "a").mkdir()
    rc, rep = run(tmp_path / "a", exr_shot / "final", checks)
    fs = rep["files"][0]["findings"]
    sev = {f["check_id"]: f["severity"] for f in fs}
    assert set(sev) == set(checks) and sev["comp.edge_sharpness"] == "SKIPPED"
    assert "ERROR" not in sev.values()
    job = exr_shot / "job2.yaml"
    job.write_text(yaml.safe_dump({"job_version": 1, "inputs": {"mattes": [
        {"folder": "pre", "pattern": "sh_matte.####.exr", "channel": "A"}]}}))
    (tmp_path / "b").mkdir()
    rc, rep = run(tmp_path / "b", exr_shot / "final", checks, job=job)
    fs = rep["files"][0]["findings"]
    assert not [f for f in fs if f["severity"] in ("ERROR", "SKIPPED")]
    for f in fs:
        if f["severity"] == "WARN":
            assert f["evidence"][0]["raster"] == [256, 256] and len(f["evidence"][0]["bbox"]) == 4
    assert set(rep["inputs"]["used"]["mattes"]) == set(checks)
