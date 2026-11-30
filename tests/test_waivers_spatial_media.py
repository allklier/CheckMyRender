"""Spatial waivers end to end on generated media (D17 + bbox locator, for the D37 comp checks).

No comp detector exists yet, so a TEST-ONLY check `comp.test_region` (registered here, removed
after the module) reports the boxes its profile lists: [frame_a, frame_b, x, y, w, h], with
`bbox` and `raster` in evidence[0] as the D37 contract says. The pictures differ per render:
- base: make_media testsrc2 (1920x1080 ProRes 422 HQ 10-bit);
- inregion: a white 30x12 box inside the waived region on frames 30-40 -> content changed;
- elsewhere: a large red box far from the region on frames 30-40 -> still WAIVED (a whole-frame
  fingerprint cannot tell the two apart; the region fingerprint can);
- uhd: base scaled to 3840x2160 -> the HD waiver matches the scaled bbox and crop.
"""
import json
import os
import subprocess
import tempfile
from pathlib import Path

import pytest
import yaml

import make_media
from cmr import engine, waivers
from cmr.cli import main

SPEC = str(Path(__file__).resolve().parents[1] / "tests" / "media" / "spec_test.yaml")
CID = "comp.test_region"
BOX = [30, 40, 900, 500, 40, 4]


class RegionProbe(engine.Check):
    """Test-only stand-in for a D37 detector: one finding per profile `boxes` entry."""
    id = CID

    def evaluate(self, ctx, candidates):
        v = ctx.media.video[0]
        return [ctx.finding(f"test region {x},{y},{w},{h}", stream=v["index"], frame_start=a,
                            frame_end=b, evidence=[{"bbox": [x, y, w, h],
                                                    "raster": [v["width"], v["height"]],
                                                    "score": 1.0}])
                for a, b, x, y, w, h in ctx.params["boxes"]]


@pytest.fixture(scope="module", autouse=True)
def plugin():
    engine.load_checks()
    engine.REGISTRY[CID] = RegionProbe()
    yield
    engine.REGISTRY.pop(CID, None)


@pytest.fixture(scope="module")
def media():
    out = Path(os.environ.get("CMR_TEST_MEDIA", Path(tempfile.gettempdir()) / "cmr_test_media"))
    on = "enable='between(n,30,40)'"
    m = {"base": make_media.make(out, "sw_base"),
         "inregion": make_media.make(out, "sw_inregion",
                                     vf_extra=f"drawbox=x=905:y=495:w=30:h=12:color=white:t=fill:{on}"),
         "elsewhere": make_media.make(out, "sw_elsewhere",
                                      vf_extra=f"drawbox=x=0:y=0:w=600:h=300:color=red:t=fill:{on}")}
    uhd = out / "sw_uhd" / "sw_uhd.mov"
    if not uhd.exists():
        uhd.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(m["base"]), "-map", "0:v",
                        "-vf", "scale=3840:2160:flags=bicubic", "-c:v", "prores_ks",
                        "-profile:v", "hq", str(uhd)], check=True)
    m["uhd"] = uhd
    return m


def profile(tmp_path, *boxes, name="p"):
    p = tmp_path / f"{name}.yaml"
    p.write_text(yaml.safe_dump({"profile_version": 1, "name": name, "checks": {
        CID: {"severity": "warn", "boxes": [list(b) for b in boxes]}}}))
    return str(p)


def check(f, prof, out, *extra):
    rc = main(["check", str(f), "--profile", prof, "--spec", SPEC, "--report", "json",
               "-o", str(out), *extra])
    rep = json.loads((out / "cmr_report_latest.json").read_text())
    return rc, [x for x in rep["files"][0]["findings"] if x["check_id"] == CID], rep


@pytest.mark.slow
def test_region_waiver_end_to_end(media, tmp_path, capsys):
    prof = profile(tmp_path, BOX)
    rc, (f,), _ = check(media["base"], prof, tmp_path / "r1")
    assert rc == 1 and f["severity"] == "WARN"
    assert f["evidence"][0]["bbox"] == [900, 500, 40, 4] and f["evidence"][0]["raster"] == [1920, 1080]
    main(["waive", str(tmp_path / "r1" / "cmr_report_latest.json")])
    assert "region 900,500,40,4" in capsys.readouterr().out          # the listing shows the bbox
    wfile = tmp_path / "waivers.yaml"
    assert main(["waive", str(tmp_path / "r1" / "cmr_report_latest.json"), "--all-check", CID,
                 "--reason", "known edge", "-o", str(wfile)]) == 0
    data = yaml.safe_load(wfile.read_text())
    (w,) = data["waivers"]
    assert data["waiver_version"] == 3 and w["bbox"] == [900, 500, 40, 4] and w["raster"] == [1920, 1080]
    fp = w["fingerprint"]
    assert fp["type"] == "video_region_cells" and fp["crop"] == [884, 470, 72, 64]
    assert fp["raster"] == [1920, 1080] and len(fp["values"]) == 8 and len(fp["values"][0]) == 72

    rc, (f,), rep = check(media["base"], prof, tmp_path / "r2", "--waivers", str(wfile))
    assert rc == 0 and f["severity"] == "PASS" and f["waiver"]["distance"] == 0
    assert rep["waivers"]["applied"][0]["bbox"] == [900, 500, 40, 4]

    rc, (f,), _ = check(media["elsewhere"], prof, tmp_path / "r3", "--waivers", str(wfile))
    assert rc == 0 and f["waiver_ref"] == "W0001"                       # outside the crop

    rc, (f,), rep = check(media["inregion"], prof, tmp_path / "r4", "--waivers", str(wfile))
    assert rc == 1 and f["severity"] == "WARN" and f["waiver"]["status"] == "content_changed"
    assert f["waiver"]["distance"] > waivers.DEFAULTS["region_max_rms"]

    # the detector box jitters a few pixels: same region; a box elsewhere: new finding
    rc, fs, rep = check(media["base"], profile(tmp_path, [30, 40, 903, 497, 40, 4],
                                                [30, 40, 1400, 800, 40, 4], name="p2"),
                        tmp_path / "r5", "--waivers", str(wfile))
    assert [x["severity"] for x in fs] == ["PASS", "WARN"] and rc == 1

    # UHD render of the same picture: bbox and crop scaled from the waiver's raster
    rc, (f,), _ = check(media["uhd"], profile(tmp_path, [30, 40, 1800, 1000, 80, 8], name="p3"),
                        tmp_path / "r6", "--waivers", str(wfile))
    assert f["waiver_ref"] == "W0001", f["waiver"]


@pytest.mark.slow
def test_category_region_end_to_end(media, tmp_path, capsys):
    wfile = tmp_path / "w.yaml"
    assert main(["waive", "--category", CID, "--region", "850,450,200,100", "--raster", "1920x1080",
                 "--max-severity", "warn", "--reason", "window frame", "-o", str(wfile)]) == 0
    assert "region 850,450,200,100 on 1920x1080 <= WARN" in capsys.readouterr().out
    assert yaml.safe_load(wfile.read_text())["waiver_version"] == 3
    prof = profile(tmp_path, BOX, [30, 40, 100, 100, 40, 4])
    rc, fs, rep = check(media["base"], prof, tmp_path / "r1", "--waivers", str(wfile))
    (wc,) = rep["files"][0]["waived_by_category"]          # the box inside the region
    assert wc["waiver_id"] == "W0001" and wc["count"] == 1
    assert rc == 1 and [(x["severity"], x["evidence"][0]["bbox"][0]) for x in fs] == [("WARN", 100)]
    assert rep["waivers"]["applied"][0]["region"] == [850, 450, 200, 100]
    # option validation
    for args, msg in ((["--region", "1,2,3"], "x,y,w,h"), (["--raster", "1920x1080"], "needs --region"),
                      (["--region", "0,0,0,5"], "region")):
        assert main(["waive", "--category", CID, *args, "--max-severity", "warn", "--reason", "r",
                     "-o", str(tmp_path / "x.yaml")]) == 3
        assert msg in capsys.readouterr().err
    assert main(["waive", "--category", "audio.clipping", "--region", "0,0,9,9", "--max-severity",
                 "warn", "--reason", "r", "-o", str(tmp_path / "x.yaml")]) == 3
    assert "picture checks" in capsys.readouterr().err
    assert main(["waive", str(tmp_path / "r1" / "cmr_report_latest.json"), "--region", "0,0,9,9"]) == 3
    assert "only with --category" in capsys.readouterr().err


@pytest.mark.slow
def test_ffmpeg_crop_equals_python_crop(media, tmp_path):
    """The region values come from `extractplanes=y,crop=...:exact=1` (yuv) and
    `crop=...:exact=1,extractplanes=r+g+b` (rgb): byte-identical to slicing the full native
    plane in Python, so ffmpeg only copies pixels (build independence of the region values)."""
    rgb = tmp_path / "rgb.mov"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(media["base"]), "-map", "0:v",
                    "-frames:v", "1", "-c:v", "png", "-pix_fmt", "rgb24", str(rgb)], check=True)
    x, y, w, h = 885, 471, 73, 63                                   # odd on purpose (4:2:2 source)
    for f, planes, bps in ((media["base"], "extractplanes=y", 2), (rgb, None, 1)):
        run = lambda vf: subprocess.run(["ffmpeg", "-v", "error", "-i", str(f), "-frames:v", "1",
                                         "-vf", vf, "-f", "rawvideo", "-"],
                                        capture_output=True, check=True).stdout
        if planes:
            full, crop = run(planes), run(f"{planes},crop=w={w}:h={h}:x={x}:y={y}:exact=1")
            rows = [full[((y + r) * 1920 + x) * bps:((y + r) * 1920 + x + w) * bps] for r in range(h)]
        else:
            stack = "extractplanes=r+g+b[r][g][b];[r][g][b]vstack=inputs=3"
            full, crop = run(stack), run(f"crop=w={w}:h={h}:x={x}:y={y}:exact=1,{stack}")
            rows = [full[((p * 1080 + y + r) * 1920 + x):((p * 1080 + y + r) * 1920 + x + w)]
                    for p in range(3) for r in range(h)]
        assert crop == b"".join(rows), f
