"""job.yaml `input: {kind: sequence, pick: latest}` (D31 addendum, version folders): the picked
candidate is the version SUBFOLDER with the highest `version` group of the spec's
job.folder_regex, holding one EXR sequence. Header-only EXR frames (tests/unit/exr_bytes.py)."""
import json
import shutil
import subprocess
from pathlib import Path

import jsonschema
import pytest
import yaml

from cmr.cli import main
from cmr.config import ConfigError, job_settings, pick_input
from cmr.report import build_report
from cmr.report.console import render
from cmr.schemas import JOB_SCHEMA, REPORT_SCHEMA, SPEC_SCHEMA

from exr_bytes import write_seq

FRX = r"^SHOT_v(?P<version>\d+)$"
JOB = {"folder_regex": FRX}


def vfolders(root: Path, *versions, prefix="SHOT_v", fprefix=None) -> Path:
    for v in versions:
        write_seq(root / f"{prefix}{v}", prefix=f"{fprefix or prefix}{v}.", numbers=range(1001, 1004))
    return root


def inp(d, pattern="SHOT_v*"):
    return {"folder": str(d), "pattern": pattern, "pick": "latest", "kind": "sequence"}


@pytest.mark.smoke
def test_latest_version_folder(tmp_path):
    d = vfolders(tmp_path / "FULL", "003", "008", "010")
    (d / "SHOT_v011.mov").write_text("a file, not a folder: ignored")
    (d / ".SHOT_v012").mkdir()                                        # dot-folder: ignored
    sel = pick_input(inp(d), JOB)
    assert (sel["picked"], sel["version"], sel["conforming"], sel["kind"]) == ("SHOT_v010", 10, 3, "sequence")
    assert sel["path"] == str(d / "SHOT_v010") and sel["sequence"] == "SHOT_v010.####.exr"
    assert sel["notices"] == []


def test_unusable_older_folders_are_notices(tmp_path):
    d = vfolders(tmp_path / "FULL", "003", "010")
    (d / "SHOT_v009").mkdir()                                         # older, empty
    write_seq(d / "SHOT_v008", prefix="a.", numbers=[1])               # older, two sequences
    write_seq(d / "SHOT_v008", prefix="b.", numbers=[1])
    vfolders(d, "05_old")                                             # not the convention
    sel = pick_input(inp(d), JOB)
    assert sel["picked"] == "SHOT_v010"
    msgs = {n["file"]: n["message"] for n in sel["notices"]}
    assert set(msgs) == {"SHOT_v009", "SHOT_v008", "SHOT_v05_old"}
    assert "no EXR frames" in msgs["SHOT_v009"] and "not considered" in msgs["SHOT_v009"]
    assert "several sequences" in msgs["SHOT_v008"]
    assert "does not match job.folder_regex" in msgs["SHOT_v05_old"]
    assert all(n["severity"] == "WARN" for n in sel["notices"])


@pytest.mark.parametrize("make_bad", ["empty", "two_sequences"])
def test_unusable_newest_folder_is_an_error_never_a_fallback(tmp_path, make_bad):
    """User decision 2026-11-30: only the latest version is QC'd; never fall back to an older one."""
    d = vfolders(tmp_path / "FULL", "003", "004")
    if make_bad == "empty":
        (d / "SHOT_v009").mkdir()
    else:
        write_seq(d / "SHOT_v009", prefix="a.", numbers=[1])
        write_seq(d / "SHOT_v009", prefix="b.", numbers=[1])
    with pytest.raises(ConfigError, match=r"newest version folder SHOT_v009 \(version 9\).*does not fall back.*version 4"):
        pick_input(inp(d), JOB)


def test_folder_and_file_versions_must_agree(tmp_path):
    """job.filename_regex with a version group: a v008 folder holding v007 frames is a notice;
    the folder number still decides."""
    d = vfolders(tmp_path / "FULL", "003")
    write_seq(d / "SHOT_v008", prefix="SHOT_v007.", numbers=range(1001, 1003))
    job = {**JOB, "filename_regex": r"^SHOT_v(?P<version>\d+)\.#+\.exr$"}
    sel = pick_input(inp(d), job)
    assert sel["picked"] == "SHOT_v008" and sel["version"] == 8
    assert sel["notices"] == [{"severity": "WARN", "file": "SHOT_v008", "message":
                               "the folder says version 8 but its sequence SHOT_v007.####.exr says "
                               "version 7 (job.filename_regex): picked by the folder number"}]
    assert pick_input(inp(vfolders(tmp_path / "ok", "003", "004")), job)["notices"] == []


def test_errors(tmp_path):
    d = vfolders(tmp_path / "FULL", "4", "04", "03")
    with pytest.raises(ConfigError, match=r"several folders have the same version number: version 4: SHOT_v04, SHOT_v4"):
        pick_input(inp(d), JOB)
    with pytest.raises(ConfigError, match=r"needs the spec's job.folder_regex .*the spec has none"):
        pick_input(inp(d), {})
    with pytest.raises(ConfigError, match="has none"):
        pick_input(inp(d), {"folder_regex": r"^SHOT_v\d+$"})
    with pytest.raises(ConfigError, match="not a valid regular expression"):
        pick_input(inp(d), {"folder_regex": "(("})
    e = tmp_path / "empty"
    (e / "SHOT_v001").mkdir(parents=True)
    with pytest.raises(ConfigError, match=r"no folder .* holds one EXR sequence \(the pattern found: SHOT_v001\)"):
        pick_input(inp(e), JOB)


def test_schemas_job_settings_and_report(tmp_path):
    jsonschema.validate({"spec_version": 1, "job": {"folder_regex": FRX}}, SPEC_SCHEMA)
    j = {"job_version": 1, "input": {"folder": "FULL", "pattern": "SHOT_v*", "kind": "sequence"}}
    jsonschema.validate(j, JOB_SCHEMA)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**j, "input": {**j["input"], "kind": "folder"}}, JOB_SCHEMA)
    (tmp_path / "job.yaml").write_text(yaml.safe_dump(j))
    assert job_settings(tmp_path / "job.yaml")["input"]["kind"] == "sequence"
    (tmp_path / "job.yaml").write_text(yaml.safe_dump({"job_version": 1, "input": {"folder": "x"}}))
    assert "kind" not in job_settings(tmp_path / "job.yaml")["input"]     # default: files
    sel = pick_input(inp(vfolders(tmp_path / "FULL", "003", "008")), JOB)
    rep = build_report([], "p", ["x"], "s", "0" * 64, "ffmpeg", "warn", input_sel=sel)
    jsonschema.validate(rep, REPORT_SCHEMA)
    assert rep["input"]["kind"] == "sequence" and rep["input"]["sequence"] == "SHOT_v008.####.exr"
    assert ("INPUT SHOT_v008/SHOT_v008.####.exr (version 8, highest of 2 version folders matching "
            "job.folder_regex)") in render(rep)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not found")
def test_check_picks_latest_version_folder_end_to_end(tmp_path):
    """`cmr check` without FILE: the job's input picks FULL/SHOT_v008 and checks its sequence."""
    full = tmp_path / "FULL"
    for v in ("003", "008"):
        (full / f"SHOT_v{v}").mkdir(parents=True)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=64x36:r=24",
                        "-frames:v", "4", "-vf", "format=gbrpf32le", "-c:v", "exr", "-format", "half",
                        "-start_number", "1001", str(full / f"SHOT_v{v}/SHOT_v{v}.%04d.exr")], check=True)
    (tmp_path / "spec.yaml").write_text(yaml.safe_dump({
        "spec_version": 1, "job": {"folder_regex": FRX,
                                   "filename_regex": r"^SHOT_v(?P<version>\d+)\.#+\.exr$"},
        "video": {"width": 64, "height": 36, "fps": "24"}}))
    (tmp_path / "prof.yaml").write_text(yaml.safe_dump({"profile_version": 1, "name": "t", "checks": {
        "video.resolution": {"width": "${spec.video.width}", "height": "${spec.video.height}"},
        "filename": {"job": "${spec.job}"}, "sequence.frames": {}}}))
    (tmp_path / "job.yaml").write_text(yaml.safe_dump({
        "job_version": 1, "job": {"id": "t1"}, "spec": "spec.yaml", "profile": "prof.yaml",
        "output": "rep", "input": {"folder": "FULL", "pattern": "SHOT_v*", "kind": "sequence"}}))
    assert main(["check", "--job", str(tmp_path / "job.yaml")]) == 0
    rep = json.loads((tmp_path / "rep/cmr_report_latest.json").read_text())
    jsonschema.validate(rep, REPORT_SCHEMA)
    assert rep["input"]["picked"] == "SHOT_v008" and rep["input"]["version"] == 8
    f = rep["files"][0]
    assert f["sequence"]["pattern"] == "SHOT_v008.####.exr" and f["sequence"]["existing"] == 4
