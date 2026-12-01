"""Shot list end to end on ffmpeg-made EXR sequences: one job file with {shot} placeholders and a
shots.csv; `cmr check --shot`, `--all-shots` (one report per shot in reports/{shot}, BATCH lines,
exit = worst, `skip` rows left out) and `--shots` with -o (a subfolder per shot). The frame count
comes from the shot list: a short render FAILs timing.frame_count."""
import json
import shutil
from pathlib import Path

import jsonschema
import pytest
import yaml

from cmr.cli import main
from cmr.schemas import REPORT_SCHEMA

from test_sequence_media import exr_seq

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not found")
PROFILE = {"profile_version": 1, "name": "shots", "checks": {
    "video.resolution": {"width": "${spec.video.width}", "height": "${spec.video.height}"},
    "timing.frame_count": {"timing": "${spec.timing}", "tolerance_frames": 0},
    "sequence.frames": {}}}
SPEC = {"spec_version": 1, "video": {"width": 160, "height": 90, "fps": "24"},
        "job": {"folder_regex": r"^[A-Z]{2}_\d{3}_v(?P<version>\d{3})$"},
        "timing": {"file_start_timecode": "01:00:00:00"}}
JOB = {"job_version": 1, "spec": "spec.yaml", "profile": "prof.yaml", "shots": "shots.csv",
       "output": "reports/{shot}", "waivers": "waivers/{shot}.yaml", "job": {"id": "fict_prod"},
       "input": {"folder": "STORE/{shot}/render", "pattern": "{shot}_v*", "kind": "sequence",
                 "pick": "latest"}}


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    root = tmp_path_factory.mktemp("shotstore")
    for shot, frames in (("AB_010", 12), ("AB_020", 10), ("AB_030", 12)):
        exr_seq(root / shot / "render" / f"{shot}_v001", frames=6)
        exr_seq(root / shot / "render" / f"{shot}_v002", frames=frames)
    return root


@pytest.fixture
def job(store, tmp_path):
    d = tmp_path / "job"
    d.mkdir()
    (d / "job.yaml").write_text(yaml.safe_dump(json.loads(json.dumps(JOB).replace("STORE", str(store)))))
    (d / "spec.yaml").write_text(yaml.safe_dump(SPEC))
    (d / "prof.yaml").write_text(yaml.safe_dump(PROFILE))
    (d / "shots.csv").write_text("shot,frames,skip,notes\nAB_010,12,,\nAB_020,12,,render is short\n"
                                 "AB_030,12,x,on hold\n")
    return d


def latest(folder: Path) -> dict:
    rep = json.loads((folder / "cmr_report_latest.json").read_text())
    jsonschema.validate(rep, REPORT_SCHEMA)
    return rep


def test_one_shot(job, capsys):
    rc = main(["check", "--job", str(job / "job.yaml"), "--shot", "AB_010"])
    rep = latest(job / "reports" / "AB_010")
    assert rc == 0 and rep["summary"]["shot"] == "AB_010" and rep["summary"]["job_id"] == "fict_prod"
    assert rep["input"]["picked"] == "AB_010_v002"
    out = capsys.readouterr()
    assert "JOB fict_prod SHOT AB_010" in out.out and "shot: AB_010 (" in out.err


def test_all_shots_batch(job, capsys):
    rc = main(["check", "--job", str(job / "job.yaml"), "--all-shots"])
    out = capsys.readouterr().out
    assert rc == 2
    a, b = latest(job / "reports" / "AB_010"), latest(job / "reports" / "AB_020")
    assert a["summary"]["worst"] == "PASS" and b["summary"]["worst"] == "FAIL"
    fc = [f for f in b["files"][0]["findings"] if f["check_id"] == "timing.frame_count"]
    assert fc[0]["severity"] == "FAIL"
    assert not (job / "reports" / "AB_030").exists()                    # skip row
    assert "skipped (shot list `skip`): AB_030" in out
    assert "  SHOT AB_010  PASS (exit 0)  report: " in out
    assert "  SHOT AB_020  FAIL (exit 2)  report: " in out
    assert out.rstrip().endswith("BATCH RESULT FAIL (exit 2)")


def test_named_shots_with_shared_output_get_subfolders(job, tmp_path):
    rc = main(["check", "--job", str(job / "job.yaml"), "--shots", "AB_030,AB_010",
               "-o", str(tmp_path / "out")])
    assert rc == 0                                         # an explicitly named skip row runs
    assert latest(tmp_path / "out" / "AB_030")["summary"]["shot"] == "AB_030"
    assert latest(tmp_path / "out" / "AB_010")["summary"]["shot"] == "AB_010"
