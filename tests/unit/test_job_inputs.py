"""job.yaml `inputs:` (D38): strict schema, path resolution and existence, defaults, JobInputs,
edit cut points (needs akcommon: skipped without it)."""
from fractions import Fraction
from pathlib import Path

import pytest
import yaml

from cmr.config import ConfigError, job_settings
from cmr.engine import Timeline
from cmr.inputs import JobInputs, MatteInput

from exr_bytes import write_seq

EDL = """TITLE: TEST
FCM: NON-DROP FRAME

001  A001 V C 00:00:10:00 00:00:11:00 01:00:00:00 01:00:01:00
002  A002 V C 00:00:20:00 00:00:20:12 01:00:01:00 01:00:01:12
003  A003 V C 00:00:30:00 00:00:31:00 01:00:01:12 01:00:02:12
"""


def job(tmp_path, inputs, **extra):
    (tmp_path / "job.yaml").write_text(yaml.safe_dump({"job_version": 1, "inputs": inputs, **extra}))
    return tmp_path / "job.yaml"


@pytest.fixture
def files(tmp_path):
    (tmp_path / "edit").mkdir()
    (tmp_path / "edit" / "cut.edl").write_text(EDL)
    (tmp_path / "off.mov").write_bytes(b"x")
    write_seq(tmp_path / "pre" / "mattes", prefix="m.", numbers=range(1001, 1005))
    return tmp_path


@pytest.mark.smoke
def test_inputs_resolve_and_default(files):
    js = job_settings(job(files, {"edit": "edit/cut.edl", "offline": {"file": "off.mov"},
                                  "mattes": [{"folder": "pre/mattes", "pattern": "m.####.exr"}]}))
    i = js["inputs"]
    assert i["edit"] == str(files / "edit" / "cut.edl")
    assert i["offline"] == {"file": str(files / "off.mov"), "edit": None, "colour": "rec709"}
    assert i["mattes"] == [{"folder": str(files / "pre" / "mattes"), "pattern": "m.####.exr",
                            "channel": "A"}]
    ji = JobInputs.from_settings(i)
    assert ji.has("edit") and ji.has("offline") and ji.has("mattes")
    assert ji.given()["mattes"][0]["channel"] == "A"
    seq = ji.mattes[0].sequence()
    assert (seq.first, seq.last) == (1001, 1004)
    assert job_settings(_nojob(files))["inputs"] is None


def _nojob(tmp_path):
    (tmp_path / "j2.yaml").write_text(yaml.safe_dump({"job_version": 1}))
    return tmp_path / "j2.yaml"


@pytest.mark.parametrize("inputs,msg", [
    ({"edits": "x"}, "Additional properties"),
    ({"offline": {"file": "off.mov", "lut": "x"}}, "Additional properties"),
    ({"offline": {"edit": "edit/cut.edl"}}, "'file' is a required property"),
    ({"mattes": [{"folder": "pre/mattes"}]}, "'pattern' is a required property"),
    ({"mattes": [{"folder": "pre/mattes", "pattern": "a/m.####.exr"}]}, "does not match"),
    ({"offline": {"file": "off.mov", "colour": "Rec 709"}}, "does not match"),
    ({"edit": "edit/missing.edl"}, "edit .* not found"),
    ({"offline": {"file": "nope.mov"}}, "offline.file .* not found"),
    ({"mattes": [{"folder": "nowhere", "pattern": "m.####.exr"}]}, r"mattes\[0\].folder .* not found"),
    ({"mattes": [{"folder": "pre/mattes", "pattern": "m.mov"}]}, r"mattes\[0\].pattern"),
])
def test_inputs_strict(files, inputs, msg):
    with pytest.raises(ConfigError, match=msg):
        job_settings(job(files, inputs))


def test_matte_pairing(files):
    m = MatteInput(str(files / "pre" / "mattes"), "m.####.exr")
    seq = m.sequence()
    final_seq = type("S", (), {"first": 1002})()
    final = type("M", (), {"kind": "sequence", "sequence": final_seq})()
    assert [MatteInput.pair(final, i, seq) for i in range(4)] == [1, 2, 3, None]
    movie = type("M", (), {"kind": "file", "sequence": None})()
    assert [MatteInput.pair(movie, i, seq) for i in (0, 3, 4)] == [0, 3, None]


def test_edit_cuts(files):
    pytest.importorskip("akcommon.editorial.editxml")
    ji = JobInputs(edit=str(files / "edit" / "cut.edl"))
    # file starts at 00:59:58:00 (TC source file): record 01:00:00:00 = file frame 48
    tl = Timeline(Fraction(24), False, 200, 86400 - 48, "file", 0, 0, 0, 199)
    assert ji.cuts(tl) == [48, 72, 84, 108]
    # no timecode: the edit's first frame = program start
    tl2 = Timeline(Fraction(24), False, 100, 0, "none", 10, 0, 10, 99)
    assert ji.cuts(tl2) == [10, 34, 46, 70]
    with pytest.raises(Exception, match="no offline edit"):
        ji.read_edit("offline")
