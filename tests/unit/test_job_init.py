"""`cmr job init SHOT_ROOT` (cmr.jobinit): read-only scan of a fictional shot folder made of
header-only EXR frames, the drafted job.yaml (valid YAML, {shot} placeholders, mattes and plates
only as commented candidates) and shots.csv (frames NOT filled in), no overwrite, never inside a
protected root."""
import os
from pathlib import Path

import pytest
import yaml

from cmr import jobinit, protect
from cmr.cli import main
from cmr.config import ConfigError, job_settings, job_shots

from exr_bytes import write_seq

SHOT = "XYZ_010_020"


def shot_folder(root: Path) -> Path:
    r = root / SHOT
    for v in ("003", "005", "008"):
        write_seq(r / "media/render/FULL" / f"{SHOT}_v{v}", prefix=f"{SHOT}_v{v}.",
                  numbers=range(1000, 1013), fps=(24, 1))
    (r / f"ref/{SHOT}_ref").mkdir(parents=True)
    for n in range(1001, 1009):
        (r / f"ref/{SHOT}_ref" / f"{SHOT}_ref{n}.jpg").write_bytes(b"x")
    (r / "ref" / f"{SHOT}_cut.mov").write_bytes(b"m")
    write_seq(r / "comp/out", prefix="comp_matte_v01.", numbers=range(1000, 1012), width=6)
    write_seq(r / "comp/out", prefix="alt_matte_v02.", numbers=range(1000, 1012), width=6,
              channels=("A",))
    write_seq(r / "plates" / f"{SHOT}_E01", prefix=f"{SHOT}_E01_v000.", numbers=range(1001, 1013))
    write_seq(r / ".hidden", prefix="x.", numbers=[1])
    return r


def tree(root: Path) -> dict:
    return {str(p.relative_to(root)): p.stat().st_mtime_ns for p in sorted(root.rglob("*"))}


@pytest.mark.smoke
def test_init_drafts_job_and_shot_list(tmp_path, capsys):
    root = shot_folder(tmp_path / "store")
    before = tree(root)
    rc = main(["--log-level", "off", "job", "init", str(root), "--job-dir", str(tmp_path / "job")])
    out = capsys.readouterr().out
    assert rc == 0 and tree(root) == before                    # read only
    assert "newest XYZ_010_020_v008 (13 frames 1000-1012" in out
    assert "offline: 2 candidate(s)" in out and "mattes: 2 candidate(s) (commented out" in out
    text = (tmp_path / "job" / "job.yaml").read_text()
    job = yaml.safe_load(text)
    store = os.path.abspath(tmp_path / "store")
    assert job["input"] == {"folder": f"{store}/{{shot}}/media/render/FULL", "pattern": "{shot}_v*",
                            "kind": "sequence", "pick": "latest"}
    # image sequence under ref/ preferred over the movie; the movie is listed as an alternative
    assert job["inputs"]["offline"]["file"] == f"{store}/{{shot}}/ref/{{shot}}_ref/{{shot}}_ref####.jpg"
    assert "{shot}_cut.mov  (movie)" in text
    assert "mattes" not in job["inputs"] and "sources" not in job["inputs"]
    assert "pattern: 'comp_matte_v01.######.exr', channel: R" in text      # RGB matte: R
    assert "pattern: 'alt_matte_v02.######.exr', channel: A" in text
    assert "{shot}/plates/{shot}_E01/{shot}_E01_v000.####.exr" in text
    assert ".hidden" not in text
    assert (job["shots"], job["output"], job["waivers"]) == ("shots.csv", "reports/{shot}",
                                                             "waivers/{shot}.yaml")
    rows = (tmp_path / "job" / "shots.csv").read_text().splitlines()
    assert rows[0] == "shot,frames,handles,type,mattes,sources,notes"
    assert rows[1].startswith(f"{SHOT},,,,") and "13 frames 1000-1012" in rows[1]
    assert "12 picture frames: CONFIRM" in rows[1]
    # the draft loads (paths resolve for the shot); frames stay to be filled in
    js = job_settings(tmp_path / "job" / "job.yaml", SHOT)
    assert js["input"]["folder"] == f"{store}/{SHOT}/media/render/FULL"
    assert job_shots(tmp_path / "job" / "job.yaml")[1][0].frames is None


def test_init_no_overwrite_and_no_versions(tmp_path, capsys):
    r = tmp_path / "store" / "AB_1"
    write_seq(r / "renders", prefix="AB_1.", numbers=range(1, 4))
    (tmp_path / "job").mkdir()
    (tmp_path / "job" / "shots.csv").write_text("keep me")
    assert main(["--log-level", "off", "job", "init", str(r), "--job-dir", str(tmp_path / "job")]) == 3
    assert "shots.csv already exist(s): not overwritten" in capsys.readouterr().err
    assert (tmp_path / "job" / "shots.csv").read_text() == "keep me"
    assert main(["--log-level", "off", "job", "init", str(r), "--job-dir", str(tmp_path / "j2")]) == 0
    text = (tmp_path / "j2" / "job.yaml").read_text()
    assert "no version folders" in text and "\n# inputs:" in text
    job = yaml.safe_load(text)
    assert "input" not in job and "inputs" not in job
    assert main(["--log-level", "off", "job", "init", str(tmp_path / "nope")]) == 3
    assert main(["--log-level", "off", "job", "init", str(r), "--shot", "a b",
                 "--job-dir", str(tmp_path / "j3")]) == 3


def test_init_never_writes_inside_a_protected_root(tmp_path):
    root = shot_folder(tmp_path / "store")
    with pytest.raises(protect.ProtectError, match="inside the protected"):
        store = os.path.abspath(tmp_path / "store")
        jobinit.run(str(root), str(root / "qc"), None, 8,
                    [protect.Root(store, os.path.realpath(store), "env")])
    assert not (root / "qc").exists()
    with pytest.raises(ConfigError):
        jobinit.run(str(root), str(tmp_path / "job"), "bad/name", 8, [])
