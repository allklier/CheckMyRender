"""Shot list (job.yaml `shots:` + `{shot}` placeholders, cmr.shots): CSV validation, substitution,
the row's cells mapped onto the job settings, and the two invariants: a job file without a shot
list behaves as before, and one shot row resolves to exactly the settings of the equivalent
hand-written per-shot job file. Header-only EXR frames (tests/unit/exr_bytes.py), no ffmpeg."""
import json
from argparse import Namespace
from pathlib import Path

import pytest
import yaml

from cmr import cli, shots
from cmr.cli import main
from cmr.config import ConfigError, build_spec, job_settings, job_shots
from cmr.shots import ShotRequired

from exr_bytes import write_seq

SHOTS = ["XYZ_010_020", "XYZ_010_030"]
SPEC = {"spec_version": 1,
        "job": {"folder_regex": r"^[A-Z]{3}_\d{3}_\d{3}_v(?P<version>\d{3})$",
                "filename_regex": r"^(?P<shot>[A-Z]{3}_\d{3}_\d{3})_v(?P<version>\d{3})\.#+\.exr$"},
        "video": {"fps": "24"},
        "timing": {"head_layout": [{"type": "slate", "frames": 1}, {"type": "program"}],
                   "tail_layout": []}}


def storage(root: Path, shot: str, versions=("007", "008")) -> None:
    """A fictional shot folder: version folders, a JPEG-named offline, a matte, one plate."""
    for v in versions:
        write_seq(root / shot / "render" / f"{shot}_v{v}", prefix=f"{shot}_v{v}.",
                  numbers=range(1000, 1013))
    (root / shot / "ref").mkdir(parents=True, exist_ok=True)
    for n in range(1001, 1005):
        (root / shot / "ref" / f"{shot}_ref{n}.jpg").write_bytes(b"\xff\xd8 not decoded here")
    write_seq(root / shot / "mattes", prefix="comp_matte_v01.", numbers=range(1000, 1012), width=6)
    write_seq(root / shot / "plates", prefix=f"{shot}_E01_v000.", numbers=range(1001, 1013))


JOB = {"job_version": 1, "spec": "spec.yaml", "profile": "release", "shots": "shots.csv",
       "waivers": "waivers/{shot}.yaml", "output": "reports/{shot}",
       "job": {"id": "fict_prod", "project": "9876_FictionalFilm", "handles": "8/8"},
       "input": {"folder": "STORE/{shot}/render", "pattern": "{shot}_v*", "kind": "sequence",
                 "pick": "latest"},
       "inputs": {"offline": {"file": "STORE/{shot}/ref/{shot}_ref####.jpg",
                              "colour": "lin_sgamut3cine"},
                  "mattes": [{"folder": "STORE/{shot}/mattes",
                              "pattern": "comp_matte_v01.######.exr", "channel": "R", "offset": 1}],
                  "sources": [{"file": "STORE/{shot}/plates/{shot}_E01_v000.####.exr"}]}}


def setup(tmp: Path, csv: str, job: dict | None = None, spec: dict | None = None) -> Path:
    store = tmp / "store"
    for s in SHOTS:
        storage(store, s)
    d = tmp / "job"
    d.mkdir(exist_ok=True)
    j = json.loads(json.dumps(job or JOB).replace("STORE", str(store)))
    (d / "job.yaml").write_text(yaml.safe_dump(j, sort_keys=False))
    (d / "spec.yaml").write_text(yaml.safe_dump(spec or SPEC))
    (d / "shots.csv").write_text(csv)
    return d / "job.yaml"


CSV = ("shot,frames,handles,type,notes\n"
       "XYZ_010_020,12,8/8,comp,first shot\n"
       "XYZ_010_030,151,10/10,,\n")


def hand_written(tmp: Path, shot: str, frames: int, job_extra=None, offline_offset=None) -> tuple:
    """The per-shot job file a user would have written before the shot list."""
    store = tmp / "store"
    j = json.loads(json.dumps(JOB).replace("STORE", str(store)).replace("{shot}", shot))
    del j["shots"]
    j["job"].update(job_extra or {})
    if offline_offset is not None:
        j["inputs"]["offline"]["offset"] = offline_offset
    d = tmp / f"hand_{shot}"
    d.mkdir()
    (d / "job.yaml").write_text(yaml.safe_dump(j, sort_keys=False))
    sp = json.loads(json.dumps(SPEC))
    sp["timing"]["program_duration_frames"] = frames
    (d / "spec.yaml").write_text(yaml.safe_dump(sp))
    return d / "job.yaml", d / "spec.yaml"


def comparable(js: dict) -> dict:
    return {k: v for k, v in js.items() if k not in ("path", "dir", "shot", "spec", "waivers",
                                                     "output")}


@pytest.mark.smoke
def test_one_row_equals_the_hand_written_job_file(tmp_path):
    """Invariant: a shot row resolves to exactly the settings and merged spec of the equivalent
    per-shot job file (paths with the shot name, handles, type, offline offset = head handle)."""
    jp = setup(tmp_path, CSV)
    js = job_settings(jp, "XYZ_010_020")
    spec, _ = build_spec(js["spec"], jp, shot="XYZ_010_020")
    hj, hs = hand_written(tmp_path, "XYZ_010_020", 12, {"handles": "8/8", "shot_type": "comp"},
                          offline_offset=8)
    hjs = job_settings(hj)
    hspec, _ = build_spec(hs, hj)
    assert comparable(js) == comparable(hjs)
    assert spec == hspec
    assert spec["timing"]["program_duration_frames"] == 12
    assert js["waivers"] == str(jp.parent / "waivers" / "XYZ_010_020.yaml")
    assert js["output"] == str(jp.parent / "reports" / "XYZ_010_020")
    assert js["shot"] == {"name": "XYZ_010_020", "row": 2, "csv": str(jp.parent / "shots.csv"),
                          "skip": False, "frames": 12}
    # the other row: other handles, so another default offline offset; type left to inference
    js2 = job_settings(jp, "XYZ_010_030")
    assert js2["inputs"]["offline"]["offset"] == 10 and js2["inputs"]["mattes"][0]["offset"] == 1
    spec2, _ = build_spec(js2["spec"], jp, shot="XYZ_010_030")
    assert spec2["job"]["handles"] == "10/10" and "shot_type" not in spec2["job"]
    assert spec2["timing"]["program_duration_frames"] == 151


@pytest.mark.smoke
def test_without_shot_list_unchanged_and_strict(tmp_path):
    """Invariant: a job file without `shots:` loads as before; it takes no --shot and must not
    use {shot} placeholders."""
    setup(tmp_path, CSV)
    hj, hs = hand_written(tmp_path, "XYZ_010_020", 12)
    js = job_settings(hj)
    assert js["shot"] is None and js["input"]["folder"].endswith("XYZ_010_020/render")
    with pytest.raises(ConfigError, match="has no shot list"):
        job_settings(hj, "XYZ_010_020")
    j = yaml.safe_load(hj.read_text())
    j["output"] = "reports/{shot}"
    hj.write_text(yaml.safe_dump(j))
    with pytest.raises(ConfigError, match=r"uses \['\{shot\}'\] but has no shot list"):
        job_settings(hj)


def test_shot_required_and_unknown_shot(tmp_path):
    jp = setup(tmp_path, CSV)
    with pytest.raises(ShotRequired, match="2 shot.*--shot NAME, --shots A,B or --all-shots"):
        job_settings(jp)
    with pytest.raises(ConfigError, match=r"shot 'XYZ_999' is not in the shot list .*XYZ_010_020, XYZ_010_030"):
        job_settings(jp, "XYZ_999")
    csvp, rows, data = job_shots(jp)
    assert [r.name for r in rows] == SHOTS and data["shots"] == "shots.csv"


@pytest.mark.parametrize("csv, match", [
    ("shot,frames,lenght\nA,1,2\n", r"unknown column\(s\) \['lenght'\].*own columns start with `x_`"),
    ("shot,handles\nA,8/8\n", r"missing column\(s\) \['frames'\]"),
    ("shot,frames,Shot\nA,1,B\n", r"duplicate column"),
    ("shot,frames\nA,1\n\nA,2\n", r"shot A is listed twice \(rows 2 and 4\)"),
    ("shot,frames\nA,0\n", r"row 2 \(shot A\): frames '0' must be at least 1"),
    ("shot,frames\nA,ten\n", r"row 2 \(shot A\): frames 'ten' is not a whole number"),
    ("shot,frames,handles\nA,1,8-8\n", r"handles '8-8': give head/tail like 8/8"),
    ("shot,frames,type\nA,1,splitscreen\n", r"type 'splitscreen': one of plain, split_screen, comp"),
    ("shot,frames,skip\nA,1,maybe\n", r"skip 'maybe'"),
    ("shot,frames\n,1\n", r"row 2: the `shot` cell is empty"),
    ("shot,frames\nA/B,1\n", r"shot name 'A/B'"),
    ("shot,frames\nA,1,extra\n", r"row 2: 3 cells, the header has 2"),
    ("", r"is empty"),
])
def test_csv_validation(tmp_path, csv, match):
    p = tmp_path / "shots.csv"
    p.write_text(csv)
    with pytest.raises(ConfigError, match=match):
        shots.load(p)


def test_csv_headers_normalised_user_columns_and_skip(tmp_path):
    p = tmp_path / "shots.csv"
    p.write_text("﻿Shot,Frames,Matte Offset,Offline Offset,Skip,Notes,x_Artist\n"
                 "A,10,2,-3,x,anything,jk\nB, 12 ,,,no,,\n")
    a, b = shots.load(p)
    assert (a.frames, a.matte_offset, a.offline_offset, a.skip, a.cells["x_artist"]) == (10, 2, -3, True, "jk")
    assert (b.frames, b.matte_offset, b.skip) == (12, None, False)
    assert shots.substitute({"x": "{shot}_{shot.x_artist}", "y_regex": "^{shot}.v\\d{3}$"},
                            a) == {"x": "A_jk", "y_regex": "^A.v\\d{3}$"}
    s = shots.Shot("A.1", 2, "f.csv", cells={"x_artist": ""})
    assert shots.substitute({"folder_regex": "^{shot}_v$", "p": "{shot}"}, s) == \
        {"folder_regex": r"^A\.1_v$", "p": "A.1"}      # escaped only in *_regex keys
    with pytest.raises(ConfigError, match=r"`x_artist` is empty but the job file uses \{shot.x_artist\}"):
        shots.substitute("{shot.x_artist}", s)
    with pytest.raises(ConfigError, match="no column 'nope'"):
        shots.substitute("{shot.nope}", s)
    assert shots.substitute(r"\d{3} {file.shot} {job.handles}", s) == r"\d{3} {file.shot} {job.handles}"


def test_cells_override_the_job_file(tmp_path):
    """A set cell overrides the job file's value (production default); blank = the job file's."""
    jp = setup(tmp_path, "shot,frames,handles,matte_offset,offline_offset,type\n"
                         "XYZ_010_020,12,4/4,2,5,split_screen\n"
                         "XYZ_010_030,12,,,,\n")
    js = job_settings(jp, "XYZ_010_020")
    assert js["inputs"]["mattes"][0]["offset"] == 2 and js["inputs"]["offline"]["offset"] == 5
    spec, _ = build_spec(js["spec"], jp, shot="XYZ_010_020")
    assert spec["job"]["handles"] == "4/4" and spec["job"]["shot_type"] == "split_screen"
    js2 = job_settings(jp, "XYZ_010_030")      # blank cells: the job file's values
    assert js2["inputs"]["mattes"][0]["offset"] == 1 and js2["inputs"]["offline"]["offset"] is None
    assert build_spec(js2["spec"], jp, shot="XYZ_010_030")[0]["job"]["handles"] == "8/8"
    # an offline offset in the job file wins over the head-handle default
    j = yaml.safe_load(jp.read_text())
    j["inputs"]["offline"]["offset"] = 7
    jp.write_text(yaml.safe_dump(j))
    (jp.parent / "shots.csv").write_text("shot,frames,handles\nXYZ_010_020,12,8/8\n")
    assert job_settings(jp, "XYZ_010_020")["inputs"]["offline"]["offset"] == 7


def test_offset_columns_need_the_input(tmp_path):
    job = json.loads(json.dumps(JOB))
    del job["inputs"]
    jp = setup(tmp_path, "shot,frames,matte_offset\nXYZ_010_020,12,1\n", job=job)
    with pytest.raises(ConfigError, match=r"shot XYZ_010_020 \(.*row 2\): matte_offset is set but the job file has no inputs.mattes"):
        job_settings(jp, "XYZ_010_020")
    (jp.parent / "shots.csv").write_text("shot,frames,offline_offset\nXYZ_010_020,12,1\n")
    with pytest.raises(ConfigError, match="offline_offset is set but the job file has no inputs.offline"):
        job_settings(jp, "XYZ_010_020")


def test_frames_rules(tmp_path):
    jp = setup(tmp_path, "shot,frames\nXYZ_010_020,\nXYZ_010_030,12\n")
    js = job_settings(jp, "XYZ_010_020")          # paths are fine; the count is not
    with pytest.raises(ConfigError, match=r"row 2\): `frames` is empty: the expected picture frame count"):
        build_spec(js["spec"], jp, shot="XYZ_010_020")
    sp = json.loads(json.dumps(SPEC))
    sp["timing"]["program_duration_frames"] = 151
    (jp.parent / "spec.yaml").write_text(yaml.safe_dump(sp))
    assert build_spec(js["spec"], jp, shot="XYZ_010_020")[0]["timing"]["program_duration_frames"] == 151
    with pytest.raises(ConfigError, match=r"set in both the spec \(151\) and the shot list \(frames 12"):
        build_spec(js["spec"], jp, shot="XYZ_010_030")


def test_missing_path_names_the_shot(tmp_path):
    jp = setup(tmp_path, "shot,frames\nXYZ_010_020,12\nXYZ_099_000,12\n")
    with pytest.raises(ConfigError, match=r"shot XYZ_099_000 \(.*row 3\): job inputs: offline.file: folder .*XYZ_099_000/ref not found"):
        job_settings(jp, "XYZ_099_000")


def test_waive_takes_the_shot_from_the_report(tmp_path, monkeypatch):
    jp = setup(tmp_path, CSV)
    rep = tmp_path / "r.json"
    rep.write_text(json.dumps({"summary": {"shot": "XYZ_010_030", "job_id": "fict_prod"}}))
    a = Namespace(job=str(jp), job_dir=None, no_job=False, output=None, any_job=False,
                  report=str(rep), shot=None)
    cli._waive_job(a)
    assert a.output == str(jp.parent / "waivers" / "XYZ_010_030.yaml") and a.stamp == "fict_prod"
    a = Namespace(job=str(jp), job_dir=None, no_job=False, output=None, any_job=False,
                  report=str(rep), shot="XYZ_010_020")
    with pytest.raises(ConfigError, match="report is from shot 'XYZ_010_030' but --shot says"):
        cli._waive_job(a)
    a = Namespace(job=str(jp), job_dir=None, no_job=False, output=None, any_job=False,
                  report=None, shot=None)        # --category: no report, so --shot is needed
    with pytest.raises(ShotRequired):
        cli._waive_job(a)


def test_shots_list(tmp_path, capsys):
    jp = setup(tmp_path, "shot,frames,handles,skip\nXYZ_010_020,12,8/8,\nXYZ_010_030,,,x\n"
                         "XYZ_099_000,12,,\n")
    (jp.parent / "spec.yaml").write_text(yaml.safe_dump(SPEC))
    rc = main(["shots", "list", "--job", str(jp)])
    out = capsys.readouterr().out
    assert rc == 3
    assert "SHOTS " in out and "3 shot(s)" in out
    assert "XYZ_010_020  (row 2)  frames 12  handles 8/8" in out
    assert "picks    XYZ_010_020_v008 (version 8 of 2)" in out
    assert "12 frames 1000-1011" in out and "4 frames 1001-1004  offset 8" in out
    assert "XYZ_010_030  (row 3)  frames MISSING  SKIP" in out and "frames is empty (required)" in out
    assert "problem: shot XYZ_099_000" in out
    assert "1 of 3 shot(s) ready; 2 with problems" in out
    assert main(["shots", "list", "--job", str(jp), "XYZ_010_020"]) == 0


def test_check_needs_a_shot_and_batch_reports_config_errors(tmp_path, capsys):
    """No ffmpeg work: every shot fails at config time (unknown profile), the batch goes on and
    reports each shot; exit = worst."""
    j = json.loads(json.dumps(JOB))
    j["profile"] = "no_such_profile.yaml"
    jp = setup(tmp_path, CSV + "XYZ_010_040,12,,,\n", job=j)
    assert main(["check", "--job", str(jp)]) == 3
    assert "--shot NAME, --shots A,B or --all-shots" in capsys.readouterr().err
    assert main(["check", "--job", str(jp), "--all-shots", "x.exr"]) == 3
    assert "FILE arguments do not go with" in capsys.readouterr().err
    rc = main(["check", "--job", str(jp), "--all-shots"])
    out = capsys.readouterr().out
    assert rc == 3
    assert "=== SHOT XYZ_010_020 (1 of 3) ===" in out
    assert "  SHOT XYZ_010_040  ERROR (exit 3)  config error: shot XYZ_010_040" in out
    assert "  SHOT XYZ_010_020  ERROR (exit 3)  config error: profile " in out
    assert out.rstrip().endswith("BATCH RESULT ERROR (exit 3)")
    assert main(["check", "--job", str(jp), "--shots", "XYZ_010_020,XYZ_777"]) == 3
    assert "shot 'XYZ_777' is not in the shot list" in capsys.readouterr().err


def test_base_column_sets_role_base(tmp_path):
    """shots.csv `base` sets `role: base` on the named source (order kept, other roles
    cleared); a shot without a base cell and a job without roles: the first source is base."""
    from cmr.inputs import JobInputs
    j = json.loads(json.dumps(JOB))
    j["inputs"]["sources"].append({"file": "STORE/{shot}/plates2/{shot}_E02_v000.####.exr"})
    jp = setup(tmp_path, "shot,frames,base\nXYZ_010_020,12,E02\nXYZ_010_030,12,\n", job=j)
    for s in SHOTS:
        write_seq(tmp_path / "store" / s / "plates2", prefix=f"{s}_E02_v000.", numbers=range(1001, 1013))
    src = lambda sh: job_settings(jp, sh)["inputs"]["sources"]
    names = lambda sh: [Path(x["file"]).name for x in src(sh)]
    base = lambda sh: JobInputs.from_settings(job_settings(jp, sh)["inputs"]).base_index()
    assert names("XYZ_010_020") == ["XYZ_010_020_E01_v000.####.exr", "XYZ_010_020_E02_v000.####.exr"]
    assert [x.get("role") for x in src("XYZ_010_020")] == [None, "base"] and base("XYZ_010_020") == 1
    assert "role" not in src("XYZ_010_030")[0] and base("XYZ_010_030") == 0   # blank: first source
    j["inputs"]["sources"][0]["role"] = "base"              # the job names E01; the shot says E02
    jp.write_text(yaml.safe_dump(json.loads(json.dumps(j).replace("STORE", str(tmp_path / "store")))))
    assert [x.get("role") for x in src("XYZ_010_020")] == [None, "base"]
    assert base("XYZ_010_030") == 0
    for cell, match in (("2", None), ("3", r"base 3: the job file has 2 source"),
                        ("_v000", r"matches 2 source file names"), ("E09", r"matches 0 source")):
        (jp.parent / "shots.csv").write_text(f"shot,frames,base\nXYZ_010_020,12,{cell}\n")
        if match is None:
            assert base("XYZ_010_020") == 1
        else:
            with pytest.raises(ConfigError, match=match):
                job_settings(jp, "XYZ_010_020")


def _two_plate_job(tmp_path, csv):
    j = json.loads(json.dumps(JOB))
    j["inputs"]["sources"].append({"file": "STORE/{shot}/plates2/{shot}_E02_v000.####.exr",
                                   "role": "base"})
    jp = setup(tmp_path, csv, job=j)
    # only XYZ_010_020 has an E02 plate: XYZ_010_030 must select E01 alone
    write_seq(tmp_path / "store" / "XYZ_010_020" / "plates2", prefix="XYZ_010_020_E02_v000.",
              numbers=range(1001, 1013))
    return jp


@pytest.mark.smoke
def test_mattes_and_sources_columns(tmp_path):
    """shots.csv `mattes` (`none` = no mattes) and `sources` (`;`-separated plates by number or
    file-name text): one job file covers shots with and without mattes and with one or two
    plates; unselected plates need not exist; the inferred type counts the selected plates;
    the base must be a selected plate (the first selected one when the job's base is dropped)."""
    from types import SimpleNamespace
    from cmr.checks.offline.check import shot_type
    from cmr.inputs import JobInputs
    jp = _two_plate_job(tmp_path, "shot,frames,mattes,sources,base\n"
                                  "XYZ_010_020,12,,,\n"
                                  "XYZ_010_030,12,none,E01,\n")
    js = job_settings(jp, "XYZ_010_020")
    ji = JobInputs.from_settings(js["inputs"])
    assert len(js["inputs"]["mattes"]) == 1 and len(ji.sources) == 2 and ji.base_index() == 1
    assert shot_type(SimpleNamespace(spec={}, inputs=ji))[0] == "split_screen"
    js = job_settings(jp, "XYZ_010_030")         # no matte, one plate (its E02 does not exist)
    ji = JobInputs.from_settings(js["inputs"])
    assert js["inputs"]["mattes"] == [] and [Path(s["file"]).name for s in js["inputs"]["sources"]] \
        == ["XYZ_010_030_E01_v000.####.exr"]
    assert js["inputs"]["sources"][0]["role"] == "base" and ji.base_index() == 0
    assert shot_type(SimpleNamespace(spec={}, inputs=ji)) == ("plain", "inferred: 1 source plate")
    for cells, match in (("1;2,", None), ("E02;1,2", None), ("E02,1", "base '1' is plate 1 .* not one of the shot's sources 'E02'"),
                         ("1;E01,", "selects plate\\(s\\) \\[1\\] more than once"),
                         ("3,", "sources 3: the job file has 2 source"),
                         ("1;,", "no empty entries"), ("_v000,", "sources '_v000' matches 2")):
        (jp.parent / "shots.csv").write_text(f"shot,frames,sources,base\nXYZ_010_020,12,{cells}\n")
        if match is None:
            src = job_settings(jp, "XYZ_010_020")["inputs"]["sources"]
            assert len(src) == 2 and [x.get("role") for x in src] == [None, "base"]
        else:
            with pytest.raises(ConfigError, match=r"row 2"):
                job_settings(jp, "XYZ_010_020")
            with pytest.raises(ConfigError, match=match):
                job_settings(jp, "XYZ_010_020")
    for csv, match in (("shot,frames,mattes\nXYZ_010_020,12,no\n", "mattes 'no': `none`"),
                       ("shot,frames,mattes,matte_offset\nXYZ_010_020,12,none,2\n",
                        "matte_offset is set but mattes is `none`")):
        (jp.parent / "shots.csv").write_text(csv)
        with pytest.raises(ConfigError, match=match):
            job_settings(jp, "XYZ_010_020")
    job = json.loads(json.dumps(JOB))
    del job["inputs"]["sources"]
    jp2 = setup(tmp_path / "b", "shot,frames,sources\nXYZ_010_020,12,E01\n", job=job)
    with pytest.raises(ConfigError, match="sources is set but the job file has no inputs.sources"):
        job_settings(jp2, "XYZ_010_020")


def test_shots_list_shows_the_shots_inputs(tmp_path, capsys):
    jp = _two_plate_job(tmp_path, "shot,frames,mattes,sources\nXYZ_010_020,12,,\n"
                                  "XYZ_010_030,12,none,E01\n")
    assert main(["shots", "list", "--job", str(jp)]) == 0
    out = capsys.readouterr().out
    blk = out.split("XYZ_010_030  (row 3)")[1]
    assert "XYZ_010_030  (row 3)  frames 12  mattes none  sources E01" in out
    assert "matte " not in blk and blk.count("  source ") == 1 and "E01_v000" in blk
    assert "(base)" in blk
    first = out.split("XYZ_010_030  (row 3)")[0]
    assert first.count("  source ") == 2 and first.count("  matte ") == 1
