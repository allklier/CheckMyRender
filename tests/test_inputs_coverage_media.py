"""inputs.coverage (D38 addendum, user decision 2026-11-30): one INFO line per job input naming
the render picture frames that have a paired input frame after the offset, and the ones that
do not as compact ranges. Core only (ffmpeg EXR final; header-only matte frames; dummy JPEG
names for the offline sequence: only numbers are read)."""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from cmr.cli import main
from cmr.checks.inputs_coverage import ranges

sys.path.insert(0, str(Path(__file__).parent / "unit"))
from exr_bytes import write_seq  # noqa: E402


@pytest.mark.smoke
def test_ranges():
    assert ranges([1003, 1001, 1002, 1010, 1012, 1013]) == "1001-1003, 1010, 1012-1013"
    assert ranges([]) == ""


@pytest.fixture(scope="module")
def job(tmp_path_factory):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not found")
    d = tmp_path_factory.mktemp("coverage")
    (d / "final").mkdir()
    # render 1000 (slate) + picture 1001-1012
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=gray:s=64x36:r=24",
                    "-frames:v", "13", "-c:v", "exr", "-start_number", "1000",
                    str(d / "final" / "sh.%04d.exr")], check=True)
    write_seq(d / "short", prefix="m.", numbers=range(1000, 1006), width=6)    # 1001-1006 covered
    write_seq(d / "full", prefix="f.", numbers=range(1000, 1012), width=6)
    write_seq(d / "gap", prefix="g.", numbers=[n for n in range(1000, 1012) if n not in (1004, 1005)],
              width=6)
    (d / "ref").mkdir()
    for n in range(1001, 1005):                  # offline 1001-1004 = render 1003-1006 (+2)
        (d / "ref" / f"sh_ref{n}.jpg").write_bytes(b"x")
    (d / "s.yaml").write_text(yaml.safe_dump({"spec_version": 1, "video": {"fps": "24"}, "timing": {
        "head_layout": [{"type": "slate", "frames": 1}, {"type": "program"}]}}))
    (d / "p.yaml").write_text(yaml.safe_dump({"profile_version": 1, "name": "p", "checks": {
        "inputs.coverage": {}}}))
    (d / "job.yaml").write_text(yaml.safe_dump({"job_version": 1, "spec": "s.yaml", "profile": "p.yaml",
        "output": "rep", "inputs": {
            "offline": {"file": "ref/sh_ref####.jpg", "offset": 2},
            "mattes": [{"folder": "short", "pattern": "m.######.exr", "offset": 1},
                       {"folder": "gap", "pattern": "g.######.exr", "offset": 1},
                       {"folder": "gap", "pattern": "g.######.exr"},
                       {"folder": "full", "pattern": "f.######.exr", "offset": 1}]}}))
    return d


def test_coverage_lines(job):
    rc = main(["check", "--job", str(job / "job.yaml"), str(job / "final")])
    rep = json.loads((job / "rep" / "cmr_report_latest.json").read_text())
    fs = [f for f in rep["files"][0]["findings"] if f["check_id"] == "inputs.coverage"]
    assert [f["severity"] for f in fs] == ["INFO"] * 5 and rc == 0
    msgs = [f["message"] for f in fs]
    assert msgs[0] == ("matte m.######.exr: frames 1001-1006 of 1001-1012 (offset +1); 1007-1012 "
                       "without a matte frame")
    assert msgs[1] == ("matte g.######.exr: 10 of 12 picture frames (offset +1); 1005-1006 "
                       "without a matte frame")
    assert msgs[2] == ("matte g.######.exr: 9 of 12 picture frames (offset not given: 0); 1004-1005, "
                       "1012 without a matte frame")
    assert msgs[3] == "matte f.######.exr: 12 of 12 picture frames (offset +1)"
    assert msgs[4] == ("offline: frames 1003-1006 of 1001-1012 (offset +2); 1001-1002, 1007-1012 "
                       "not in the offline")
    assert all(f["frame_start"] == 1 and f["frame_end"] == 12 for f in fs)    # program range
    assert fs[0]["evidence"][0] == {"kind": "coverage", "input": "matte", "pattern": "m.######.exr",
                                    "offset": 1, "picture": 12, "paired": 6}


def test_coverage_lines_for_source_plates(job):
    """D41: one INFO line per source plate (paired by number - offset, like mattes), between the
    matte lines and the offline line."""
    write_seq(job / "plates", prefix="pl.", numbers=range(1001, 1009))     # 1001-1008
    (job / "job_src.yaml").write_text(yaml.safe_dump({
        "job_version": 1, "spec": "s.yaml", "profile": "p.yaml", "output": "rep_src", "inputs": {
            "mattes": [{"folder": "full", "pattern": "f.######.exr", "offset": 1}],
            "sources": [{"file": "plates/pl.####.exr"}, {"file": "plates", "offset": 2}],
            "offline": {"file": "ref/sh_ref####.jpg", "offset": 2}}}))
    rc = main(["check", "--job", str(job / "job_src.yaml"), str(job / "final")])
    rep = json.loads((job / "rep_src" / "cmr_report_latest.json").read_text())
    msgs = [f["message"] for f in rep["files"][0]["findings"] if f["check_id"] == "inputs.coverage"]
    assert rc == 0 and len(msgs) == 4
    assert msgs[1] == ("source pl.####.exr: frames 1001-1008 of 1001-1012 (offset not given: 0); "
                       "1009-1012 without a source frame")
    assert msgs[2] == ("source pl.####.exr: frames 1003-1010 of 1001-1012 (offset +2); 1001-1002, "
                       "1011-1012 without a source frame")
    assert msgs[3].startswith("offline:")
    assert rep["inputs"]["given"]["sources"][1]["offset"] == 2
