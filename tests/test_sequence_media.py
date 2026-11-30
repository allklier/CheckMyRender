"""EXR sequences end to end (D5) on ffmpeg-made sequences: `cmr check` on a pattern, one frame
and a folder; the main-pass checks see sequence frame indices also across a gap (frame links);
header differences, file-only checks SKIPPED, sequence checks left out of movie runs, report
schema 1.6 `files[].sequence`."""
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import jsonschema
import pytest
import yaml

from cmr.cli import main
from cmr.schemas import REPORT_SCHEMA

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not found")
BLACK = "drawbox=x=0:y=0:w=iw:h=ih:c=black:t=fill:enable='between(n,20,35)'"
PROFILE = {"profile_version": 1, "name": "seqtest", "checks": {
    "video.resolution": {"width": "${spec.video.width}", "height": "${spec.video.height}"},
    "video.fps": {"expect": "${spec.video.fps}"},
    "video.codec": {"codec": "exr"},
    "decode.errors": {}, "video.black_runs": {"max_black_run_frames": 12}, "video.blanking": {},
    "timing.frame_count": {"timing": "${spec.timing}"},
    "sequence.frames": {}, "sequence.headers": {}}}
SPEC = {"spec_version": 1, "video": {"width": 160, "height": 90, "fps": "24"},
        "timing": {"file_start_timecode": "01:00:00:00", "program_duration_frames": 48}}


def exr_seq(folder: Path, frames=48, start=1001, vf="", size="160x90", fmt="half"):
    folder.mkdir(parents=True, exist_ok=True)
    chain = (vf + "," if vf else "") + "format=gbrpf32le"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s={size}:r=24",
                    "-frames:v", str(frames), "-vf", chain, "-c:v", "exr", "-format", fmt,
                    "-compression", "zip1", "-start_number", str(start),
                    str(folder / "sh.%04d.exr")], check=True)
    return folder


@pytest.fixture(scope="module")
def media():
    out = Path(os.environ.get("CMR_TEST_MEDIA", Path(tempfile.gettempdir()) / "cmr_test_media"))
    root = out / "sequences"
    shutil.rmtree(root, ignore_errors=True)
    clean = exr_seq(root / "clean")
    gap = exr_seq(root / "gap", vf=BLACK)
    for n in (1005, 1006):
        (gap / f"sh.{n:04d}.exr").unlink()
    odd = exr_seq(root / "odd", frames=12)
    exr_seq(root / "odd_tmp", frames=1, start=1009, size="80x40", fmt="float")
    shutil.move(root / "odd_tmp" / "sh.1009.exr", odd / "sh.1009.exr")
    return {"clean": clean, "gap": gap, "odd": odd, "root": root}


@pytest.fixture
def cfg(tmp_path):
    (tmp_path / "spec.yaml").write_text(yaml.safe_dump(SPEC))
    (tmp_path / "prof.yaml").write_text(yaml.safe_dump(PROFILE))
    return ["--no-job", "--spec", str(tmp_path / "spec.yaml"), "--profile",
            str(tmp_path / "prof.yaml"), "--report", "json", "-o", str(tmp_path / "rep"),
            "--max-findings", "0"]


def report(tmp_path):
    rep = json.loads((tmp_path / "rep" / "cmr_report_latest.json").read_text())
    jsonschema.validate(rep, REPORT_SCHEMA)
    return rep


def by_check(rep, cid):
    return [f for f in rep["files"][0]["findings"] if f["check_id"] == cid]


@pytest.mark.smoke
@pytest.mark.parametrize("form", ["sh.####.exr", "sh.%04d.exr", "sh.1017.exr", ""])
def test_clean_sequence_all_forms(media, cfg, tmp_path, form):
    arg = str(media["clean"] / form) if form else str(media["clean"])
    assert main(["check", *cfg, arg]) == 0
    rep = report(tmp_path)
    assert rep["schema_version"] == "1.6"
    seq = rep["files"][0]["sequence"]
    assert (seq["first"], seq["last"], seq["length"], seq["missing"]) == (1001, 1048, 48, 0)
    assert seq["pattern"] == "sh.####.exr" and seq["pixel_types"] == ["half"]
    assert rep["files"][0]["timeline"]["file_frames"] == 48
    skipped = {f["check_id"] for f in rep["files"][0]["findings"] if f["severity"] == "SKIPPED"}
    assert skipped == {"video.codec"}
    assert by_check(rep, "video.codec")[0]["message"].startswith("not applicable to an image sequence")
    assert by_check(rep, "video.fps")[0]["severity"] == "PASS"    # EXR framesPerSecond 24/1


def test_gap_keeps_frame_numbers(media, cfg, tmp_path):
    """Frames 1005-1006 missing: image2 would stop there, so the pass reads frame links; the
    black frames (encoder frames 20-35 = numbers 1021-1036) are still file frames 20-35."""
    assert main(["check", *cfg, str(media["gap"] / "sh.####.exr")]) == 2
    rep = report(tmp_path)
    miss = by_check(rep, "sequence.frames")
    assert [(f["frame_start"], f["frame_end"], f["timecode_start"]) for f in miss] == [
        (4, 5, "01:00:00:04")]
    assert miss[0]["evidence"][0]["frame_numbers"] == [1005, 1006]
    blk = [f for f in by_check(rep, "video.black_runs") if f["severity"] != "PASS"]
    assert [(f["frame_start"], f["frame_end"]) for f in blk] == [(20, 35)]
    assert by_check(rep, "decode.errors")[0]["severity"] == "PASS"   # 46 of 46 frames decoded
    assert by_check(rep, "timing.frame_count")[0]["severity"] == "PASS"   # 48 on the timeline


def test_header_difference_reported(media, cfg, tmp_path):
    main(["check", *cfg, str(media["odd"])])
    rep = report(tmp_path)
    hd = {f["evidence"][0]["kind"]: f for f in by_check(rep, "sequence.headers")}
    assert set(hd) == {"size", "channels"}      # both written with zip1
    assert hd["size"]["frame_start"] == 8 and hd["size"]["actual"] == "80x40"
    assert hd["channels"]["actual"] == "B:float G:float R:float"


def test_movie_run_leaves_sequence_checks_out(tmp_path):
    """A movie file with sequence.* in the profile: no SKIPPED lines for them (D5)."""
    mov = tmp_path / "m.mov"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x48:r=24",
                    "-frames:v", "12", "-c:v", "prores_ks", str(mov)], check=True)
    prof = {"profile_version": 1, "name": "p", "checks": {
        "sequence.frames": {}, "sequence.headers": {}, "decode.errors": {}}}
    (tmp_path / "p.yaml").write_text(yaml.safe_dump(prof))
    (tmp_path / "s.yaml").write_text(yaml.safe_dump({"spec_version": 1}))
    assert main(["check", "--no-job", "--spec", str(tmp_path / "s.yaml"), "--profile",
                 str(tmp_path / "p.yaml"), "--report", "json", "-o", str(tmp_path / "rep"),
                 str(mov)]) == 0
    rep = report(tmp_path)
    assert [f["check_id"] for f in rep["files"][0]["findings"]] == ["decode.errors"]
    assert "sequence" not in rep["files"][0]


def test_probe_and_errors(media, tmp_path, capsys):
    assert main(["probe", str(media["clean"] / "sh.####.exr")]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["kind"] == "sequence" and d["sequence"]["length"] == 48
    assert d["video"][0]["fps"] == "24/1" and d["video"][0]["channels"] == ["B", "G", "R"]
    assert main(["probe", str(tmp_path / "nothing.####.exr")]) == 3
    assert "no frames matching nothing.#.exr" in capsys.readouterr().err
