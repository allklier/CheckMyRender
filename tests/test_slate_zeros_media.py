"""Slate fonts with narrow zeros (D27 addendum 2), end to end on EXR sequences: synthetic
scene-linear slates (tests/slate/make_exr_slate.py, fictional values) whose VALUES are drawn in
a font with a narrow zero (make_exr_slate.NARROW_ZERO_FONT: Ubuntu Condensed, zero half as wide
as the label font's O) at 4096x2304 and 1920x1080, with zero-heavy shot names and versions,
through templates/comp_job/slates/comp_slate.yaml. Clean slates give no WARN/FAIL; a planted
wrong version, shot (FILE NAME / SHOT NAME) or frame range still FAILs. Needs numpy, Pillow,
ffmpeg, tesseract (CMR_TESSERACT or PATH) and the font: skipped cleanly without."""
import json
import os
import shutil
import sys
from pathlib import Path

import pytest
import yaml

from cmr import analysis
from cmr.cli import main

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE / "slate"))
import make_exr_slate as M     # noqa: E402

TESS = os.environ.get("CMR_TESSERACT") or shutil.which("tesseract")
pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not found"),
    pytest.mark.skipif(bool(analysis.missing_modules(("numpy", "PIL"))), reason="needs numpy + Pillow"),
    pytest.mark.skipif(not TESS, reason="tesseract not found (set CMR_TESSERACT)"),
    pytest.mark.skipif(not M.font_exists(M.NARROW_ZERO_FONT), reason="narrow-zero font not installed")]
SIZES = {"4k": (4096, 2304), "2k": (1920, 1080)}
REGEX = r"(?P<shot>[A-Z]{3}_\d{3}_\d{3})_v(?P<version>\d{3})\.#+\.exr"
CLEAN = [("XYZ_007_060", 5), ("XYZ_000_100", 1), ("XYZ_067_060", 8), ("XYZ_040_000", 10)]
# planted: slate field -> wrong value (on XYZ_007_060 v005, 12 picture frames)
PLANTED = {"VERSION": "6", "SHOT NAME": "XYZ_007_070", "FILE NAME": "XYZ_007_070_v005_ab",
           "FRAME RANGE": "10"}


@pytest.fixture(scope="module")
def setup(tmp_path_factory):
    root = Path(os.environ.get("CMR_TEST_MEDIA") or tmp_path_factory.mktemp("media")) / "exr_slate_zeros"
    files = {}
    for tag, size in SIZES.items():
        for shot, ver in CLEAN:
            info = M.make(root / tag / f"{shot}_v{ver:03d}", size, 12, (), shot=shot, version=ver,
                          value_font=M.NARROW_ZERO_FONT)
            files[(tag, shot)] = Path(info["folder"]) / info["pattern"]
        for field, val in PLANTED.items():
            info = M.make(root / tag / f"planted_{field.replace(' ', '_')}", size, 12, (),
                          shot="XYZ_007_060", version=5, value_font=M.NARROW_ZERO_FONT,
                          overrides={field: val})
            files[(tag, field)] = Path(info["folder"]) / info["pattern"]
    cfg = root / "cfg"
    cfg.mkdir(exist_ok=True)
    (cfg / "spec.yaml").write_text(yaml.safe_dump({
        "spec_version": 1, "job": {"filename_regex": REGEX},
        "video": {"fps": "24", "working_space": "lin_sgamut3cine"},
        "timing": {"head_layout": [{"type": "slate", "frames": 1}, {"type": "program"}]}}))
    (cfg / "profile.yaml").write_text(yaml.safe_dump({
        "profile_version": 1, "name": "exr_slate_zeros", "checks": {
            "slate.present": {"slate": "${spec.slate}", "tesseract": TESS},
            "slate.content": {"slate": "${spec.slate}", "job": "${spec.job}", "tesseract": TESS,
                              "deliverables": None, "date": {"mode": "ignore"}}}}))
    shutil.copy(HERE.parent / "templates" / "comp_job" / "slates" / "comp_slate.yaml", cfg / "slate.yaml")
    (cfg / "job.yaml").write_text(yaml.safe_dump({
        "job_version": 1, "job": {"id": "exr_slate_zeros", "project": "9876_FictionalFilm",
                                  "handles": "8/8"},
        "spec": "spec.yaml", "profile": "profile.yaml", "slate": {"template": "slate.yaml"}}))
    return files, cfg


def run(setup, key, tmp_path):
    files, cfg = setup
    rc = main(["check", "--job", str(cfg / "job.yaml"), "--report", "json", "-o", str(tmp_path),
               str(files[key])])
    rep = json.loads((tmp_path / "cmr_report_latest.json").read_text())
    return rc, [f for f in rep["files"][0]["findings"] if f["check_id"].startswith("slate.")
                and f["severity"] not in ("PASS", "SKIPPED")]


@pytest.mark.parametrize("tag", sorted(SIZES))
@pytest.mark.parametrize("shot", [s for s, _ in CLEAN])
def test_clean_narrow_zero_slate_has_no_warn_or_fail(setup, tag, shot, tmp_path):
    rc, fs = run(setup, (tag, shot), tmp_path)
    bad = [(f["evidence"][0]["kind"], f["severity"], f["message"]) for f in fs
           if f["severity"] in ("WARN", "FAIL", "ERROR")]
    assert not bad and rc == 0, bad


@pytest.mark.parametrize("tag", sorted(SIZES))
@pytest.mark.parametrize("field", sorted(PLANTED))
def test_planted_wrong_value_still_fails(setup, tag, field, tmp_path):
    rc, fs = run(setup, (tag, field), tmp_path)
    fails = {f["evidence"][0]["kind"] for f in fs if f["severity"] == "FAIL"}
    assert field in fails and rc == 2, [(f["evidence"][0]["kind"], f["severity"], f["message"])
                                         for f in fs]
