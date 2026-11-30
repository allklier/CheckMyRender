"""comp.spill, comp.matte_chatter, comp.matte_holes (D37): invariant gates on synthetic comps
(smoke) and the temporal frame-triple plumbing (cuts, gaps, fast step). Needs numpy + OpenCV
(analysis tier); skipped cleanly without."""
import sys
from pathlib import Path

import pytest

from cmr import analysis

sys.path.insert(0, str(Path(__file__).parent))
pytestmark = pytest.mark.skipif(analysis.missing_modules(("numpy", "cv2")),
                                reason="analysis tier: no numpy/OpenCV")


def check(cid):
    from cmr import engine
    engine.load_checks()
    return engine.REGISTRY[cid]


def thr(cid):
    return check(cid).defaults["threshold"]


def on_truth(r, truth):
    return truth[r.ys, r.xs].mean() >= 0.3


@pytest.mark.smoke
@pytest.mark.parametrize("with_matte", [False, True])
def test_spill_clean_vs_planted(with_matte):
    import synth
    from cmr.checks.comp import core
    t = thr("comp.spill")
    for defect in ("clean", "spill"):
        C, a, truth = synth.comp(defect)[0]
        regs = core.spill_regions(0, C, core.SpillCfg(), alphas=[a] if with_matte else None)
        hits = [r for r in regs if r.score >= t]
        if defect == "clean":
            assert not hits, [(r.score, r.features) for r in regs]
        else:
            assert hits and all(on_truth(r, truth) and r.features["hue"] == "green" for r in hits)


def triples(defect, with_matte):
    import synth
    fr = synth.comp(defect, n=3)
    return [(k, C, [a] if with_matte else []) for k, (C, a, _t) in enumerate(fr)], fr[1][2]


@pytest.mark.smoke
@pytest.mark.parametrize("with_matte", [False, True])
def test_temporal_clean_gives_nothing(with_matte):
    from cmr.checks.comp import core
    it, _ = triples("clean", with_matte)
    for fn, cfg, cid in ((core.chatter_regions, core.ChatterCfg(), "comp.matte_chatter"),
                         (core.holes_regions, core.HolesCfg(), "comp.matte_holes")):
        regs = fn(1, it[0], it[1], it[2], cfg)
        assert not [r for r in regs if r.score >= thr(cid)], (cid, [(r.score, r.features) for r in regs])


@pytest.mark.smoke
def test_hole_found_with_matte_and_located_without():
    from cmr.checks.comp import core
    it, truth = triples("holes", True)
    regs = core.holes_regions(1, it[0], it[1], it[2], core.HolesCfg())
    assert [r for r in regs if r.score >= thr("comp.matte_holes") and on_truth(r, truth)]
    it, truth = triples("holes", False)
    regs = core.holes_regions(1, it[0], it[1], it[2], core.HolesCfg())
    assert regs and all(on_truth(r, truth) for r in regs)


@pytest.mark.smoke
def test_chatter_found_with_matte():
    from cmr.checks.comp import core
    it, truth = triples("chatter", True)
    regs = core.chatter_regions(1, it[0], it[1], it[2], core.ChatterCfg())
    assert [r for r in regs if r.score >= thr("comp.matte_chatter") and on_truth(r, truth)]


@pytest.mark.smoke
def test_temporal_run_frames_uses_consecutive_frames_of_one_shot(monkeypatch):
    chk = check("comp.matte_holes")
    seen = []
    monkeypatch.setattr(chk, "frame_regions",
                        lambda i, lin, al, st, p: seen.append((st["prev"][0], i, st["next"][0])) or [])
    items = [(i, None, []) for i in range(12) if i != 7]          # frame 7 missing, cut at 4
    chk.run_frames(iter(items), {"cuts": [4], "step": 1}, {})
    assert seen == [(0, 1, 2), (1, 2, 3), (4, 5, 6), (8, 9, 10), (9, 10, 11)]
    seen.clear()
    chk.run_frames(iter([(i, None, []) for i in range(12)]), {"cuts": [], "step": 5}, {})
    assert seen == [(4, 5, 6), (9, 10, 11)]
