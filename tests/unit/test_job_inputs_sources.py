"""job.yaml `inputs.sources` (D41), `inputs.offline.matte` / `ignore_regions` (D36 addendum) and
`job.shot_type` (D42): schema, path resolution, defaults, JobInputs, SourceInput.pair."""
from types import SimpleNamespace as NS

import pytest
import yaml

from cmr.config import ConfigError, job_settings
from cmr.inputs import JobInputs, SourceInput

from exr_bytes import write_seq


def job(tmp_path, inputs, **extra):
    (tmp_path / "job.yaml").write_text(yaml.safe_dump({"job_version": 1, "inputs": inputs, **extra}))
    return tmp_path / "job.yaml"


@pytest.fixture
def files(tmp_path):
    write_seq(tmp_path / "plates" / "a", prefix="pa.", numbers=range(1001, 1005))
    write_seq(tmp_path / "plates" / "b", prefix="pb.", numbers=range(1001, 1005))
    (tmp_path / "off.mov").write_bytes(b"x")
    return tmp_path


@pytest.mark.smoke
def test_sources_resolve_and_default(files):
    js = job_settings(job(files, {"sources": [
        {"file": "plates/a/pa.####.exr", "colour": "lin_sgamut3cine", "offset": 0},
        {"file": "plates/b"}]}, job={"id": "x1", "shot_type": "split_screen"}))
    s = js["inputs"]["sources"]
    assert s[0] == {"file": str(files / "plates/a/pa.####.exr"), "colour": "lin_sgamut3cine",
                    "offset": 0}
    assert s[1] == {"file": str(files / "plates/b"), "colour": None, "offset": None}
    ji = JobInputs.from_settings(js["inputs"])
    assert ji.has("sources") and not ji.has("mattes") and len(ji.given()["sources"]) == 2
    seq = ji.sources[1].sequence()
    assert (seq.first, seq.last) == (1001, 1004)
    assert "sources" not in JobInputs.from_settings({"edit": "e"}).given()


def test_sources_errors(files):
    with pytest.raises(ConfigError, match="sources\\[0\\].file"):
        job_settings(job(files, {"sources": [{"file": "plates/none.####.exr"}]}))
    (files / "x.jpg").write_bytes(b"x")
    with pytest.raises(ConfigError, match="not an image sequence"):
        job_settings(job(files, {"sources": [{"file": "x.jpg"}]}))
    with pytest.raises(ConfigError, match="invalid"):
        job_settings(job(files, {"sources": [{"file": "plates/b", "channel": "R"}]}))
    with pytest.raises(ConfigError, match="invalid"):
        job_settings(job(files, {"sources": []}, job={"shot_type": "splitscreen"}))


@pytest.mark.smoke
def test_offline_matte_and_ignore_regions(files):
    js = job_settings(job(files, {"offline": {"file": "off.mov", "matte": {"aspect": 2.39},
                                              "ignore_regions": [{"x0": 0, "y0": 0, "x1": 0.2, "y1": 0.1}]}}))
    assert js["inputs"]["offline"]["matte"] == {"aspect": 2.39}
    assert js["inputs"]["offline"]["ignore_regions"][0]["x1"] == 0.2
    assert job_settings(job(files, {"offline": {"file": "off.mov", "matte": "none"}}))["inputs"][
        "offline"]["matte"] == "none"
    assert "matte" not in job_settings(job(files, {"offline": {"file": "off.mov"}}))["inputs"]["offline"]
    for bad in ({"aspect": 0}, "letterbox", {"aspect": 2.39, "size": 1}):
        with pytest.raises(ConfigError, match="invalid"):
            job_settings(job(files, {"offline": {"file": "off.mov", "matte": bad}}))
    with pytest.raises(ConfigError, match="x1 > x0"):
        job_settings(job(files, {"offline": {"file": "off.mov", "ignore_regions": [
            {"x0": 0.5, "y0": 0, "x1": 0.2, "y1": 0.1}]}}))


@pytest.mark.smoke
def test_source_pair_by_number_minus_offset():
    seq = NS(first=1001, names={n: "x" for n in range(1001, 1011)})
    media = NS(kind="sequence", sequence=NS(first=1000))
    assert SourceInput("f").pair(media, 1, seq) == 0              # render 1001 = source 1001
    assert SourceInput("f", offset=2).pair(media, 3, seq) == 0    # render 1003 = source 1001
    assert SourceInput("f", offset=2).pair(media, 1, seq) is None


@pytest.mark.smoke
def test_base_role(files):
    srcs = [{"file": "plates/a/pa.####.exr"}, {"file": "plates/b", "role": "base"}]
    ji = JobInputs.from_settings(job_settings(job(files, {"sources": srcs}))["inputs"])
    assert ji.base_index() == 1 and ji.given()["sources"][1]["role"] == "base"
    assert "role" not in ji.given()["sources"][0]
    first = JobInputs.from_settings(job_settings(job(files, {"sources": srcs[:1]}))["inputs"])
    assert first.base_index() == 0 and JobInputs().base_index() is None
    with pytest.raises(ConfigError, match="only one entry"):
        job_settings(job(files, {"sources": [dict(s, role="base") for s in srcs]}))
    with pytest.raises(ConfigError, match="invalid"):
        job_settings(job(files, {"sources": [{"file": "plates/b", "role": "background"}]}))
