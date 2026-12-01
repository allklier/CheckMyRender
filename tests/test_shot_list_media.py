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


@pytest.mark.smoke
def test_parallel_shots_match_sequential(job, tmp_path, capsys):
    """--jobs 2: identical reports, the same BATCH lines in shot-list
    order, exit = worst; a shot whose render is missing is a config error for that shot only."""
    (job / "shots.csv").write_text("shot,frames,skip,notes\nAB_010,12,,\nAB_020,12,,short\n"
                                   "AB_030,12,,\nAB_099,12,,no render\n")
    args = ["check", "--job", str(job / "job.yaml"), "--all-shots"]
    rc1 = main(args + ["-o", str(tmp_path / "seq")])
    seq = capsys.readouterr().out
    rc2 = main(args + ["-o", str(tmp_path / "par"), "--jobs", "2"])
    cap = capsys.readouterr()
    assert rc1 == rc2 == 3                         # AB_099: config error (exit 3) is the worst
    for shot in ("AB_010", "AB_020", "AB_030"):
        a, b = latest(tmp_path / "seq" / shot), latest(tmp_path / "par" / shot)
        assert a == b, shot              # reports carry no run stamp
    batch = lambda out: [l.split("  report: ")[0] for l in out.splitlines()
                         if l.startswith(("  SHOT", "BATCH RESULT"))]
    assert batch(seq) == batch(cap.out)
    assert [l for l in batch(cap.out) if l.startswith("  SHOT")] == [
        "  SHOT AB_010  PASS (exit 0)", "  SHOT AB_020  FAIL (exit 2)",
        "  SHOT AB_030  PASS (exit 0)", "  SHOT AB_099  ERROR (exit 3)  config error: "
        + [l for l in cap.out.splitlines() if l.startswith("  SHOT AB_099")][0].split(
            "config error: ", 1)[1]]
    assert cap.out.count("=== SHOT ") == 4 and cap.out.count("JOB fict_prod SHOT") == 3
    assert "config error:" in cap.err              # the shot's own stderr block is replayed


@pytest.mark.smoke
def test_parallel_shots_log_one_file_one_run(job, tmp_path, capsys):
    """Workers append to the parent's log with the parent's run id (no rotation in workers)."""
    import os
    from cmr import log
    logf = tmp_path / "cmr.log"
    rc = main(["check", "--job", str(job / "job.yaml"), "--shots", "AB_010,AB_030",
               "--jobs", "2", "-o", str(tmp_path / "out"), "--log-file", str(logf)])
    capsys.readouterr()
    assert rc == 0
    lines = logf.read_text().splitlines()
    runs = {l.split(" run=")[1].split()[0] for l in lines if " run=" in l}
    pids = {l.split("[")[1].split("/")[0] for l in lines if "file done in" in l}
    assert len(runs) == 1 and len(pids) == 2 and str(os.getpid()) not in pids
    assert any("batch: 2 workers" in l for l in lines)
    assert not list(tmp_path.glob("cmr.log.*"))
    assert log.run_id() == runs.pop()
