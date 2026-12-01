"""Analysis tier (D39) plumbing: requirement SKIPs (always run), and with the tier installed
(numpy + OpenImageIO + akcommon; skipped cleanly without): EXR frames as stored (float, data
window placement), movie frames (random access = sequential), image.nonfinite, job inputs
(mattes) reaching a check and the report 1.6 `inputs` block."""
import json
import shutil
import subprocess
from pathlib import Path

import jsonschema
import pytest
import yaml

from cmr import analysis, engine
from cmr.analysis import AnalysisCheck
from cmr.cli import main
from cmr.model import Candidate, Severity
from cmr.schemas import REPORT_SCHEMA

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not found")
SPEC = {"spec_version": 1, "video": {"fps": "24"}}


def has(*mods):
    return not analysis.missing_modules(mods)


needs_exr = pytest.mark.skipif(not has("numpy", "OpenImageIO"), reason="analysis tier: no numpy/OpenImageIO")
needs_movie = pytest.mark.skipif(not has("numpy", "akcommon"), reason="analysis tier: no numpy/akcommon")


@pytest.fixture
def fake_checks():
    added = []

    def add(cls):
        engine.register(cls)
        added.append(cls.id)
        return cls
    yield add
    for cid in added:
        engine.REGISTRY.pop(cid, None)


@pytest.fixture(scope="module")
def movie(tmp_path_factory):
    p = tmp_path_factory.mktemp("mov") / "m.mov"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x48:r=24",
                    "-frames:v", "12", "-c:v", "prores_ks", "-pix_fmt", "yuv422p10le", str(p)],
                   check=True)
    return p


def write_exr(path, arr, data_origin=None, full=None):
    import OpenImageIO as oiio
    h, w, c = arr.shape
    spec = oiio.ImageSpec(w, h, c, oiio.FLOAT)
    if data_origin:
        spec.x, spec.y = data_origin
        spec.full_x, spec.full_y = 0, 0
        spec.full_width, spec.full_height = full
    o = oiio.ImageOutput.create(str(path))
    o.open(str(path), spec)
    o.write_image(arr)
    o.close()


def run(tmp_path, target, checks, job=None):
    (tmp_path / "s.yaml").write_text(yaml.safe_dump(SPEC))
    (tmp_path / "p.yaml").write_text(yaml.safe_dump({"profile_version": 1, "name": "p",
                                                     "checks": checks}))
    args = ["check", "--spec", str(tmp_path / "s.yaml"), "--profile", str(tmp_path / "p.yaml"),
            "--report", "json", "-o", str(tmp_path / "rep"), str(target)]
    args += ["--job", str(job)] if job else ["--no-job"]
    rc = main(args)
    rep = json.loads((tmp_path / "rep" / "cmr_report_latest.json").read_text())
    jsonschema.validate(rep, REPORT_SCHEMA)
    return rc, rep


@pytest.mark.smoke
def test_missing_module_or_input_is_skipped(movie, tmp_path, fake_checks):
    @fake_checks
    class NeedsModule(AnalysisCheck):
        id = "test.needs_module"
        requires_modules = ("cmr_no_such_module",)

        def analyse(self, ctx, frames):
            raise AssertionError("must not run")

    @fake_checks
    class NeedsMattes(AnalysisCheck):
        id = "test.needs_mattes"
        requires_modules = ()
        requires_inputs = ("mattes",)

        def analyse(self, ctx, frames):
            raise AssertionError("must not run")
    rc, rep = run(tmp_path, movie, {"test.needs_module": {}, "test.needs_mattes": {}})
    f = {x["check_id"]: x for x in rep["files"][0]["findings"]}
    assert rc == 0 and f["test.needs_module"]["severity"] == "SKIPPED"
    assert "cmr_no_such_module" in f["test.needs_module"]["message"]
    assert "install.sh --with-analysis" in f["test.needs_module"]["message"]
    assert f["test.needs_mattes"]["severity"] == "SKIPPED"
    if has("numpy", "akcommon"):
        assert "needs the job input `mattes`" in f["test.needs_mattes"]["message"]
    assert "inputs" not in rep


def test_doctor_reports_tier(capsys):
    main(["doctor"])
    line = next(l for l in capsys.readouterr().out.splitlines() if l.startswith("analysis tier:"))
    assert ("available" in line) == has(*analysis.TIER_MODULES)


@needs_exr
def test_exr_frames_as_stored_and_nonfinite(tmp_path):
    import numpy as np
    d = tmp_path / "seq"
    d.mkdir()
    for n in range(1001, 1009):
        a = np.full((8, 16, 4), 3.5, np.float32)
        a[..., 3] = -0.25            # values outside 0..1 stay as stored (float, no conversion)
        if n in (1003, 1004):
            a[2, 3, 1] = np.nan
        write_exr(d / f"n.{n:04d}.exr", a)
    (d / "n.1006.exr").unlink()
    from cmr.sequence import open_sequence
    src = analysis.ExrFrames(open_sequence(d))
    assert (src.count, src.available, src.channels) == (8, [0, 1, 2, 3, 4, 6, 7], ("R", "G", "B"))
    a = src.read(0, channels=("A", "R"))
    assert a.dtype == np.float32 and a.shape == (8, 16, 2)
    assert float(a[0, 0, 0]) == -0.25 and float(a[0, 0, 1]) == 3.5
    assert src.read(0, width=8).shape == (4, 8, 3)
    with pytest.raises(analysis.FrameMissing):
        src.read(5)
    assert [i for i, _ in src.iter(step=1)] == [0, 1, 2, 3, 4, 6, 7]   # 5 (= 1006) is a gap
    assert [i for i, _ in src.iter(start=3, step=2)] == [3, 7]
    rc, rep = run(tmp_path, d, {"image.nonfinite": {}})
    nf = [f for f in rep["files"][0]["findings"] if f["check_id"] == "image.nonfinite"]
    assert rc == 2 and [(f["frame_start"], f["frame_end"]) for f in nf] == [(2, 3)]
    assert nf[0]["evidence"][0]["channels"] == ["G"]


@needs_exr
def test_exr_data_window_placed_in_display_window(tmp_path):
    import numpy as np
    write_exr(tmp_path / "w.0001.exr", np.ones((4, 6, 3), np.float32), (2, 1), (10, 8))
    from cmr.sequence import open_sequence
    src = analysis.ExrFrames(open_sequence(tmp_path / "w.0001.exr"))
    a = src.read(0)
    assert a.shape == (8, 10, 3) and a.sum() == 4 * 6 * 3
    assert a[1:5, 2:8].min() == 1 and a[0].max() == 0 and a[:, :2].max() == 0


@needs_movie
def test_movie_frames_random_access_equals_sequential(movie, tmp_path, fake_checks):
    import numpy as np
    seen = {}

    @fake_checks
    class Means(AnalysisCheck):
        id = "test.means"
        qualities = ("fast", "high")

        def analyse(self, ctx, frames):
            assert frames.encoding == "video_rgb" and frames.count == 12
            seq = dict(frames.iter(step=frames.step(ctx)))
            seen["idx"] = sorted(seq)
            for i in (0, 7, 11):
                if i in seq:
                    assert np.array_equal(frames.read(i), seq[i])
            seen["shape"] = frames.read(3, width=32).shape
            return [Candidate(self.id, 0, 5, 6, 1.0)]

        def evaluate(self, ctx, cands):
            return [ctx.finding("x", Severity.INFO, frame_start=c.frame_start,
                                frame_end=c.frame_end) for c in cands]
    rc, rep = run(tmp_path, movie, {"test.means": {}})
    f = [x for x in rep["files"][0]["findings"] if x["check_id"] == "test.means"][0]
    assert f["severity"] == "INFO" and f["timecode_start"] is not None
    assert seen["idx"] == list(range(12)) and seen["shape"] == (24, 32, 3)
    run(tmp_path, movie, {"test.means": {"quality": "fast"}})
    assert seen["idx"] == [0, 5, 10]


@needs_exr
def test_matte_input_reaches_check_and_report(tmp_path, fake_checks):
    import numpy as np
    final, mattes = tmp_path / "final", tmp_path / "pre" / "mattes"
    final.mkdir()
    mattes.mkdir(parents=True)
    for n in range(1001, 1005):
        write_exr(final / f"f.{n:04d}.exr", np.full((4, 4, 3), 0.5, np.float32))
    for n in range(1002, 1006):
        write_exr(mattes / f"m.{n:04d}.exr", np.full((4, 4, 4), n / 10000, np.float32))
    got = {}

    @fake_checks
    class UsesMatte(AnalysisCheck):
        id = "test.uses_matte"
        requires_inputs = ("mattes",)
        requires_modules = ("numpy",)

        def analyse(self, ctx, frames):
            m = ctx.inputs.mattes[0]
            mseq = m.sequence()
            msrc = m.frames()
            for i in frames.available:
                k = m.pair(ctx.media, i, mseq)
                got[i] = None if k is None else float(msrc.read(k, channels=(m.channel,))[0, 0, 0])
            return []

        def evaluate(self, ctx, cands):
            return []
    job = tmp_path / "job.yaml"
    job.write_text(yaml.safe_dump({"job_version": 1, "inputs": {"mattes": [
        {"folder": "pre/mattes", "pattern": "m.####.exr", "channel": "A"}]}}))
    rc, rep = run(tmp_path, final, {"test.uses_matte": {}}, job=job)
    assert rc == 0
    assert got == {0: None, 1: pytest.approx(0.1002), 2: pytest.approx(0.1003),
                   3: pytest.approx(0.1004)}
    assert rep["inputs"]["used"] == {"mattes": ["test.uses_matte"]}
    assert rep["inputs"]["given"]["mattes"][0]["pattern"] == "m.####.exr"


@needs_exr
@pytest.mark.smoke
def test_concurrent_analysis_checks_keep_profile_order_and_errors(tmp_path, fake_checks,
                                                                   monkeypatch):
    """Analysis checks run in threads: findings come out in profile order whichever check ends
    first; a check that raises is that check's ERROR only; CMR_ANALYSIS_WORKERS=1 (one after
    the other) gives the same report."""
    import time as _t
    import numpy as np
    d = tmp_path / "seq"
    d.mkdir()
    for n in range(1001, 1007):
        write_exr(d / f"c.{n:04d}.exr", np.full((8, 16, 3), n - 1000, np.float32))
    threads = {}

    def make(cid, delay, fail=False, group=None):
        class C(AnalysisCheck):
            id = cid
            concurrency_group = group

            def analyse(self, ctx, frames):
                threads[cid] = __import__("threading").get_ident()
                _t.sleep(delay)
                if fail:
                    raise ValueError("planted")
                means = [float(a.mean()) for _i, a in frames.iter(width=8)]
                return [Candidate(self.id, 0, 0, 0, sum(means))]

            def evaluate(self, ctx, cands):
                return [ctx.finding(f"sum {c.score}", Severity.INFO, frame_start=0, frame_end=0)
                        for c in cands]
        C.__name__ = cid.replace(".", "_")
        return fake_checks(C)
    make("test.a_slow", 0.3)
    make("test.b_fail", 0.0, fail=True)
    make("test.c_fast", 0.0)
    make("test.d_grouped", 0.1, group="g")
    make("test.e_grouped", 0.0, group="g")
    checks = {c: {} for c in ("test.a_slow", "test.b_fail", "test.c_fast", "test.d_grouped",
                              "test.e_grouped", "image.nonfinite")}
    rc, rep = run(tmp_path, d, checks)
    got = [(f["check_id"], f["severity"], f["message"]) for f in rep["files"][0]["findings"]]
    assert got[0] == ("image.nonfinite", "PASS", "ok")
    assert got[1:] == [("test.a_slow", "INFO", "sum 21.0"),
                       ("test.b_fail", "ERROR", "check crashed: ValueError: planted"),
                       ("test.c_fast", "INFO", "sum 21.0"), ("test.d_grouped", "INFO", "sum 21.0"),
                       ("test.e_grouped", "INFO", "sum 21.0")]
    assert threads["test.d_grouped"] == threads["test.e_grouped"]       # one group, one thread
    assert len(set(threads.values())) >= 2
    monkeypatch.setenv("CMR_ANALYSIS_WORKERS", "1")
    rc1, rep1 = run(tmp_path, d, checks)
    assert rc1 == rc and rep1 == rep
