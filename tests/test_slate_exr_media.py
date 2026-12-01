"""Slate checks on EXR sequences (D27 addendum), end to end: synthetic scene-linear S-Gamut3.Cine
slates (tests/slate/make_exr_slate.py, fictional values) at 4096x2304 and 1920x1080, 1-frame
slate + 12 picture frames, the aligned label/value template with ignored thumbnail and footer
(templates/comp_job/slates/comp_slate.yaml). Clean = no slate problem; each planted error is caught by
slate.content. Needs numpy, Pillow, ffmpeg and tesseract (CMR_TESSERACT or PATH): skipped
cleanly without."""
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
TESS = os.environ.get("CMR_TESSERACT") or shutil.which("tesseract")
pytestmark = [
    pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not found"),
    pytest.mark.skipif(bool(analysis.missing_modules(("numpy", "PIL"))), reason="needs numpy + Pillow"),
    pytest.mark.skipif(not TESS, reason="tesseract not found (set CMR_TESSERACT)")]
SIZES = {"4k": (4096, 2304), "2k": (1920, 1080)}
REGEX = r"(?P<shot>[A-Z]{3}_\d{3}_\d{3})_v(?P<version>\d{3})\.#+\.exr"


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    import make_exr_slate as M
    root = Path(os.environ.get("CMR_TEST_MEDIA") or tmp_path_factory.mktemp("media")) / "exr_slate"
    out = {}
    for tag, size in SIZES.items():
        for d in [()] + [(x,) for x in sorted(M.DEFECTS)]:
            name = "+".join(d) or "clean"
            info = M.make(root / tag, size, 12, d)
            out[(tag, name)] = Path(info["folder"]) / info["pattern"]
    cfg = root / "cfg"
    cfg.mkdir(exist_ok=True)
    (cfg / "spec.yaml").write_text(yaml.safe_dump({
        "spec_version": 1, "job": {"filename_regex": REGEX},
        "video": {"fps": "24", "working_space": "lin_sgamut3cine"},
        "timing": {"head_layout": [{"type": "slate", "frames": 1}, {"type": "program"}]}}))
    (cfg / "profile.yaml").write_text(yaml.safe_dump({
        "profile_version": 1, "name": "exr_slate", "checks": {
            "filename": {"job": "${spec.job}"},
            "slate.present": {"slate": "${spec.slate}", "tesseract": TESS},
            "slate.consistency": {"slate": "${spec.slate}", "tesseract": TESS},
            "slate.content": {"slate": "${spec.slate}", "job": "${spec.job}", "tesseract": TESS,
                              "deliverables": None,
                              "date": {"mode": "window", "window_days": 30, "severity": "fail"}}}}))
    shutil.copy(HERE.parent / "templates" / "comp_job" / "slates" / "comp_slate.yaml", cfg / "slate.yaml")
    (cfg / "job.yaml").write_text(yaml.safe_dump({
        "job_version": 1, "job": {"id": "exr_slate_test", "project": "9876_FictionalFilm",
                                  "handles": "8/8"},
        "spec": "spec.yaml", "profile": "profile.yaml", "slate": {"template": "slate.yaml"}}))
    return out, cfg


def run(media, tag, name, tmp_path):
    files, cfg = media
    rc = main(["check", "--job", str(cfg / "job.yaml"), "--report", "json", "-o", str(tmp_path),
               str(files[(tag, name)])])
    rep = json.loads((tmp_path / "cmr_report_latest.json").read_text())
    return rc, rep["files"][0]["findings"]


def problems(fs):
    return [f for f in fs if f["check_id"].startswith("slate.") and f["severity"] not in ("PASS", "SKIPPED")]


@pytest.mark.slow
@pytest.mark.parametrize("tag", sorted(SIZES))
def test_clean_slate_passes(media, tag, tmp_path):
    rc, fs = run(media, tag, "clean", tmp_path)
    assert not problems(fs), [(f["check_id"], f["message"]) for f in problems(fs)]
    sev = {f["check_id"]: f["severity"] for f in fs}
    assert sev["slate.present"] == "PASS" and sev["slate.content"] == "PASS"
    assert sev["slate.consistency"] == "SKIPPED"           # 1-frame slate: nothing to compare
    assert sev["filename"] == "PASS"
    assert rc == 0


EXPECT = {"wrong_version": ("VERSION", "'7', expected '008'"),
          "wrong_range": ("FRAME RANGE", "'11', expected '12'"),
          "wrong_handles": ("HANDLES", "'8/10', expected '8/8'"),
          "wrong_shot": ("FILE NAME", "does not match the expected form"),
          "old_date": ("DATE", "days before the file date")}


@pytest.mark.slow
@pytest.mark.parametrize("tag", sorted(SIZES))
@pytest.mark.parametrize("defect", sorted(EXPECT))
def test_planted_error_is_caught(media, tag, defect, tmp_path):
    rc, fs = run(media, tag, defect, tmp_path)
    field, text = EXPECT[defect]
    bad = problems(fs)
    assert len(bad) == 1, [(f["check_id"], f["message"]) for f in bad]
    f = bad[0]
    assert f["check_id"] == "slate.content" and f["severity"] == "FAIL"
    assert f["evidence"][0]["kind"] == field and text in f["message"], f["message"]
    assert f["frame_start"] == 0 and rc == 2


@pytest.mark.slow
def test_version_from_the_version_folder(media, tmp_path):
    """With the spec's job.folder_regex (version folders, D31 addendum) the slate VERSION is
    compared with the FOLDER's version first: the clean slate (VERSION 8, FILE NAME ..._v008_ab)
    in a folder v007 fails on both fields, in a folder v008 passes."""
    files, cfg = media
    src = files[("2k", "clean")]
    spec = yaml.safe_load((cfg / "spec.yaml").read_text())
    spec["job"]["folder_regex"] = r"^XYZ_v(?P<version>\d{3})$"
    (cfg / "spec_folders.yaml").write_text(yaml.safe_dump(spec))
    job = yaml.safe_load((cfg / "job.yaml").read_text())
    job["spec"] = "spec_folders.yaml"
    (cfg / "job_folders.yaml").write_text(yaml.safe_dump(job))
    out = {}
    for v in ("007", "008"):
        d = tmp_path / f"XYZ_v{v}"
        d.mkdir()
        for f in src.parent.iterdir():
            os.link(f, d / f.name)
        rc = main(["check", "--job", str(cfg / "job_folders.yaml"), "--report", "json", "-o",
                   str(tmp_path / f"rep{v}"), str(d / src.name)])
        rep = json.loads((tmp_path / f"rep{v}" / "cmr_report_latest.json").read_text())
        out[v] = problems(rep["files"][0]["findings"])
    got = {f["evidence"][0]["kind"]: f for f in out["007"]}
    assert sorted(got) == ["FILE NAME", "VERSION"] and all(f["severity"] == "FAIL" for f in out["007"])
    assert "'8', expected '007'" in got["VERSION"]["message"]
    assert "_v007_" in got["FILE NAME"]["message"]
    assert out["008"] == []


@pytest.mark.slow
def test_comp_job_template_set_end_to_end(media, tmp_path):
    """templates/comp_job as a user would fill it in: one production job file with {shot}
    paths and a shot list row (frames 12, handles 8/8 = offline offset 8), the latest version
    folder picked by `input:`, a JPEG offline sequence, an EXR matte with offset 1. Every check
    of the shipped profile runs or SKIPs (analysis tier missing) without ERROR; the clean slate
    passes."""
    import numpy as np
    from PIL import Image
    files, _ = media
    src = files[("2k", "clean")]
    job_dir = tmp_path / "job"
    shutil.copytree(HERE.parent / "templates" / "comp_job", job_dir)
    full = tmp_path / "FULL"
    for v in ("007", "008"):                      # v008 is the latest: holds the clean slate
        d = full / f"XYZ_010_020_v{v}"
        d.mkdir(parents=True)
        for f in src.parent.iterdir():
            os.link(f, d / f.name)
    (tmp_path / "ref").mkdir()
    for n in range(1001, 1005):
        Image.fromarray(np.full((54, 96, 3), 120, np.uint8)).save(tmp_path / "ref" / f"XYZ_010_020_ref{n}.jpg")
    (tmp_path / "mattes").mkdir()
    for n in range(1000, 1012):
        (tmp_path / "mattes" / f"comp_matte_v01.{n:06d}.exr").write_bytes(
            (src.parent / f"XYZ_010_020_v008.{n + 1:04d}.exr").read_bytes())
    spec = yaml.safe_load((job_dir / "spec_comp_exr.yaml").read_text())
    spec["video"].update(width=1920, height=1080)
    assert "program_duration_frames" not in spec["timing"]      # per shot, from shots.csv
    (job_dir / "spec_comp_exr.yaml").write_text(yaml.safe_dump(spec))
    (job_dir / "shots.csv").write_text("shot,frames,handles,type,notes\nXYZ_010_020,12,8/8,,\n"
                                       "XYZ_010_030,,8/8,,not rendered yet\n")
    job = yaml.safe_load((job_dir / "job.yaml").read_text())
    assert job["shots"] == "shots.csv" and job["input"]["pattern"] == "{shot}_v*"
    job["input"]["folder"] = str(full)
    job["inputs"]["offline"]["file"] = str(tmp_path / "ref" / "{shot}_ref####.jpg")
    job["inputs"]["mattes"][0].update(folder=str(tmp_path / "mattes"), channel="R")
    for k, src_plate in enumerate(job["inputs"]["sources"]):     # D41 plates: the render's frames
        pd = tmp_path / "plates" / f"E0{k + 1}"
        pd.mkdir(parents=True)
        for n in range(1001, 1013):
            os.link(src.parent / f"XYZ_010_020_v008.{n:04d}.exr", pd / f"XYZ_010_020_E0{k + 1}_v000.{n:04d}.exr")
        src_plate["file"] = str(pd / f"{{shot}}_E0{k + 1}_v000.####.exr")
    job["inputs"]["offline"]["matte"] = "none"        # the stand-in offline is a flat grey frame
    (job_dir / "job.yaml").write_text(yaml.safe_dump(job))
    prof = yaml.safe_load((job_dir / "profile_comp_qc.yaml").read_text())
    for k in ("slate.present", "slate.consistency", "slate.content"):
        prof["checks"][k]["tesseract"] = TESS
    (job_dir / "profile_comp_qc.yaml").write_text(yaml.safe_dump(prof))
    main(["check", "--job", str(job_dir / "job.yaml"), "--shot", "XYZ_010_020"])
    rep = json.loads((job_dir / "reports" / "XYZ_010_020" / "cmr_report_latest.json").read_text())
    assert rep["input"]["version"] == 8 and rep["summary"]["shot"] == "XYZ_010_020"
    assert rep["spec"]["job"]["path"] == str(job_dir / "job.yaml")
    fs = rep["files"][0]["findings"]
    assert not [f for f in fs if f["severity"] == "ERROR"], [(f["check_id"], f["message"]) for f in fs
                                                              if f["severity"] == "ERROR"]
    assert not problems(fs), [(f["check_id"], f["message"]) for f in problems(fs)]
    ran = {f["check_id"] for f in fs}
    assert {"slate.present", "slate.content", "inputs.matte_offset",
            "sequence.frames", "filename", "offline.matte", "offline.content",
            "source.colour", "inputs.source_offset"} <= ran
    assert not {c for c in ran if c.startswith("comp.")}, ran   # comp.* off (user 2026-12-01)
    assert "offline.colour" not in ran                            # off (user 2026-12-01: noise)
    sev = {f["check_id"]: f["severity"] for f in fs}
    assert sev["timing.frame_count"] == "PASS"                   # 12 from the shot list row
