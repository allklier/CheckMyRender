"""offline.colour (D36) end to end on generated media: a 4-shot cut of synthetic scenes, the
final as an ACEScg EXR sequence with handles, the offline as a smaller H.264 (display Rec.709,
a burned-in box, a mild look), cut points from EDLs (job `edit` and the offline's `edit`; the
picture-cut path is covered by the surrogate validation); shot 3 of the final holds
S-Gamut3.Cine values used as ACEScg.
Needs the analysis tier (numpy, OpenImageIO, OpenCV, torch, akcommon) and ffmpeg."""
import json
import shutil
import subprocess

import pytest
import yaml

from cmr import analysis
from cmr.cli import main

TIER = ("numpy", "OpenImageIO", "cv2", "torch", "akcommon")
pytestmark = [pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not found"),
              pytest.mark.skipif(bool(analysis.missing_modules(TIER)),
                                 reason="analysis tier not installed")]
W, H, OW, OH, N, HANDLES = 384, 216, 320, 180, 30, 3
# RGB -> Y'CbCr explicitly as BT.709 limited range: ffmpeg 6.1 converts an untagged RGB input
# with the BT.601 matrix even when the output is tagged bt709 (7.1 follows the output tags),
# which made the offline's colours wrong by up to ~5 DE on 6.1 (`-h filter=scale` on 6.1.1 and
# 7.1.1: out_color_matrix bt709, out_range tv)
YUV709 = "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p"


def scene(seed, n):
    """n frames [n, H, W, 3] of display code values: a smooth colour field (low-resolution random
    colours, bicubic) with sharp shapes for the alignment, panning 3 px per frame; mid-range
    values (no clipping), distinct per seed."""
    import cv2
    import numpy as np
    rng = np.random.default_rng(seed)
    cw, ch = W + 3 * n + 8, H + 8
    field = cv2.resize(rng.uniform(0.12, 0.8, (5, 8, 3)).astype(np.float32), (cw, ch),
                       interpolation=cv2.INTER_CUBIC)
    for _ in range(14):
        c = tuple(float(v) for v in rng.uniform(0.1, 0.85, 3))
        x, y, r = int(rng.integers(0, cw)), int(rng.integers(0, ch)), int(rng.integers(6, 30))
        if rng.random() < 0.5:
            cv2.circle(field, (x, y), r, c, -1)
        else:
            cv2.rectangle(field, (x, y), (x + 2 * r, y + r), c, -1)
    return np.clip(np.stack([field[4:4 + H, 3 * k:3 * k + W] for k in range(n)]), 0.05, 0.9)


def edl(path, lengths):
    """CMX3600 with one event per shot, record from 00:00:00:00 at 24 fps (cut points only)."""
    def tc(f):
        return f"00:00:{f // 24:02d}:{f % 24:02d}"
    lines, rec = ["TITLE: OC", "FCM: NON-DROP FRAME", ""], 0
    for k, n in enumerate(lengths):
        lines.append(f"{k + 1:03d}  S{k + 1:03d} V C {tc(0)} {tc(n)} {tc(rec)} {tc(rec + n)}")
        rec += n
    path.write_text("\n".join(lines) + "\n")


def write_exr(path, arr):
    import OpenImageIO as oiio
    spec = oiio.ImageSpec(W, H, 3, oiio.HALF)
    o = oiio.ImageOutput.create(str(path))
    o.open(str(path), spec)
    o.write_image(arr)
    o.close()


@pytest.fixture(scope="module")
def cut(tmp_path_factory):
    import cv2
    import numpy as np
    from cmr.checks.offline import colourspace as cs
    d = tmp_path_factory.mktemp("offline_colour")
    (d / "final").mkdir()
    bad = np.linalg.inv(cs.rgb_to_rgb("sgamut3cine", "ap1"))
    off = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb48le", "-s", f"{OW}x{OH}",
         "-r", "24", "-i", "-", "-vf", "drawbox=x=10:y=10:w=90:h=24:color=white:t=fill," + YUV709,
         "-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p", "-color_range", "tv",
         "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
         str(d / "offline.mov")], stdin=subprocess.PIPE)
    k, r = 1001, 1001
    for sub in ("ref", "sync"):
        (d / sub).mkdir()
    for i in range(4):
        code = scene(7 + i, N + 2 * HANDLES)
        good = cs.untone(cs.to_linear(code, "bt1886")) @ cs.rgb_to_rgb("bt709", "ap1").T
        for j, fr in enumerate(good):
            write_exr(d / "final" / f"sh.{k:04d}.exr",
                      (fr @ bad.T if i == 2 else fr).astype(np.float32))
            lin = fr @ cs.rgb_to_rgb("ap1", "bt709").T * 1.15
            img = np.clip(cv2.resize(cs.from_linear(cs.tone(lin), "bt1886").astype(np.float32),
                                     (OW, OH), interpolation=cv2.INTER_AREA), 0, 1)
            # D38 addendum: the same offline as a JPEG sequence (numbers without a separator);
            # `sync` holds every final frame (handles too) numbered from 2001
            jpg = (img[..., ::-1] * 255 + 0.5).astype(np.uint8)
            cv2.imwrite(str(d / "sync" / f"sync{k + 1000}.jpg"), jpg, [cv2.IMWRITE_JPEG_QUALITY, 95])
            k += 1
            if HANDLES <= j < HANDLES + N:
                off.stdin.write((img * 65535 + 0.5).astype("<u2").tobytes())
                cv2.imwrite(str(d / "ref" / f"sh_ref{r}.jpg"), jpg, [cv2.IMWRITE_JPEG_QUALITY, 95])
                r += 1
    off.stdin.close()
    assert off.wait() == 0
    edl(d / "final.edl", [N + 2 * HANDLES] * 4)     # cut points of the final and the offline
    edl(d / "offline.edl", [N] * 4)
    (d / "spec.yaml").write_text(yaml.safe_dump({"spec_version": 1, "video": {"fps": "24"}}))
    (d / "profile.yaml").write_text(yaml.safe_dump({"profile_version": 1, "name": "p", "checks": {
        "offline.colour": {"severity": "warn"}}}))
    (d / "job.yaml").write_text(yaml.safe_dump({
        "job_version": 1, "job": {"id": "oc"}, "spec": "spec.yaml", "profile": "profile.yaml",
        "output": "rep", "inputs": {"edit": "final.edl",
                                    "offline": {"file": "offline.mov", "edit": "offline.edl"}}}))
    return d


def findings(d, *extra):
    rc = main(["check", "--job", str(d / "job.yaml"), str(d / "final" / "sh.####.exr"), *extra])
    rep = json.loads((d / "rep" / "cmr_report_latest.json").read_text())
    return rc, [f for f in rep["files"][0]["findings"] if f["check_id"] == "offline.colour"]


@pytest.mark.slow
def test_confused_shot_is_flagged_and_named(cut):
    rc, fs = findings(cut)
    warn = [f for f in fs if f["severity"] == "WARN"]
    assert len(warn) == 1, [f["message"] for f in fs]
    f = warn[0]
    assert f["evidence"][0]["shot"] == 3
    assert "S-Gamut3.Cine footage used as ACES AP1" in f["message"]
    lo, hi = 2 * (N + 2 * HANDLES), 3 * (N + 2 * HANDLES)       # shot 3 in the final, handles incl.
    assert lo <= f["frame_start"] and f["frame_end"] < hi
    summary = [x for x in fs if x["severity"] == "PASS"][0]["evidence"][0]
    assert summary["transform"]["final"] == "acescg"
    assert len([s for s in summary["shots"] if not s.get("skip")]) == 4
    assert rc == 1


@pytest.mark.slow
def test_unknown_colour_name_is_a_configuration_error(cut, tmp_path):
    job = yaml.safe_load((cut / "job.yaml").read_text())
    job["inputs"]["offline"]["colour"] = "rec7o9"
    (cut / "job_bad.yaml").write_text(yaml.safe_dump(job))
    main(["check", "--job", str(cut / "job_bad.yaml"), str(cut / "final" / "sh.####.exr")])
    rep = json.loads((cut / "rep" / "cmr_report_latest.json").read_text())
    f = [x for x in rep["files"][0]["findings"] if x["check_id"] == "offline.colour"]
    assert f[0]["severity"] == "ERROR" and "unknown colour space 'rec7o9'" in f[0]["message"]


def _job(d, name, offline):
    job = yaml.safe_load((d / "job.yaml").read_text())
    job["inputs"]["offline"] = offline
    (d / name).write_text(yaml.safe_dump(job))
    return d / name


def findings_job(d, job):
    rc = main(["check", "--job", str(job), str(d / "final" / "sh.####.exr")])
    rep = json.loads((d / "rep" / "cmr_report_latest.json").read_text())
    return rc, [f for f in rep["files"][0]["findings"] if f["check_id"] == "offline.colour"]


@pytest.mark.slow
def test_jpeg_sequence_offline_with_handles(cut):
    """D38 addendum: a JPEG sequence offline (`sh_ref1001.jpg`, no separator) works like the
    movie; the offline lacks the 3-frame handles, so each shot has its own offset (3, 9, 15,
    21): a configured 3 is confirmed on shot 1 and WARNed for shots 2-4."""
    rc, fs = findings_job(cut, _job(cut, "job_jpg.yaml", {"file": "ref/sh_ref####.jpg",
                                                          "edit": "offline.edl", "offset": 3}))
    named = [f for f in fs if f["severity"] == "WARN" and f["evidence"][0].get("kind") == "shot"]
    assert [f["evidence"][0]["shot"] for f in named] == [3], [f["message"] for f in fs]
    assert "S-Gamut3.Cine footage used as ACES AP1" in named[0]["message"]
    off = [f for f in fs if f["evidence"][0].get("kind") == "offset"]
    assert len(off) == 1 and off[0]["severity"] == "WARN", [f["message"] for f in fs]
    assert "configured +3 but the pictures show +9, +15, +21 (shot(s) 2, 3, 4)" in off[0]["message"]
    summary = [x for x in fs if x["severity"] == "PASS"][0]["evidence"][0]
    assert summary["offline_source"]["kind"] == "sequence"
    assert summary["offline_source"]["first"] == 1001
    assert [x["offset"] for x in summary["offset"]["per_shot"]] == [3, 9, 15, 21]


@pytest.mark.slow
def test_jpeg_sequence_offset_measured(cut):
    """An offline in sync with the render (every frame, numbered 2001..): one offset, -1000.
    Not configured -> INFO with the value; configured right -> no offset finding; configured
    wrong -> WARN."""
    _, fs = findings_job(cut, _job(cut, "job_s1.yaml", {"file": "sync"}))
    off = [f for f in fs if f["evidence"][0].get("kind") == "offset"]
    assert [f["severity"] for f in off] == ["INFO"], [f["message"] for f in fs]
    assert "measured -1000" in off[0]["message"]
    _, fs = findings_job(cut, _job(cut, "job_s2.yaml", {"file": "sync/sync2001.jpg", "offset": -1000}))
    assert not [f for f in fs if f["evidence"][0].get("kind") == "offset"]
    _, fs = findings_job(cut, _job(cut, "job_s3.yaml", {"file": "sync/sync%04d.jpg", "offset": -999}))
    off = [f for f in fs if f["evidence"][0].get("kind") == "offset"]
    assert [f["severity"] for f in off] == ["WARN"]
    assert "configured -999 but the pictures show -1000" in off[0]["message"]
