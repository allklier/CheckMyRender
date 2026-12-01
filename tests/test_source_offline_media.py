"""source.colour (D41), inputs.source_offset, offline.matte (D36 addendum) and offline.content
(D42) end to end on generated media: two panning synthetic plates (S-Gamut3.Cine linear EXR), a
split-screen render with a 1-frame slate whose right half holds plate B read as ACEScg, and a
display JPEG offline (2.39 letterbox with a burn-in in the bottom bar, +2 frame offset).
Needs the analysis tier (numpy, OpenImageIO, OpenCV, torch, akcommon) and ffmpeg."""
import json
import shutil

import pytest
import yaml

from cmr import analysis
from cmr.cli import main

TIER = ("numpy", "OpenImageIO", "cv2", "torch", "akcommon")
pytestmark = [pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not found"),
              pytest.mark.skipif(bool(analysis.missing_modules(TIER)),
                                 reason="analysis tier not installed"),
              pytest.mark.slow]
W, H, N, OFF = 448, 252, 16, 2
CHECKS = ("source.colour", "inputs.source_offset", "offline.matte", "offline.content",
          "offline.colour", "inputs.coverage")


def plates():
    """Two plates [N, H, W, 3] (linear, S-Gamut3.Cine), each panning 3 px per frame: a colour
    field times a grain texture plus sharp shapes (features for the alignment)."""
    import cv2
    import numpy as np
    out = []
    for seed in (1, 2):
        rng = np.random.default_rng(seed)
        cw = W + 3 * N + 8
        field = cv2.resize(rng.uniform(0.05, 1.0, (6, 12, 3)).astype(np.float32), (cw, H),
                           interpolation=cv2.INTER_CUBIC)
        for _ in range(30):
            c = tuple(float(v) for v in rng.uniform(0.05, 1.0, 3))
            x, y, r = int(rng.integers(0, cw)), int(rng.integers(0, H)), int(rng.integers(4, 18))
            cv2.circle(field, (x, y), r, c, -1)
        tex = 2.0 ** (0.6 * cv2.GaussianBlur(rng.normal(0, 1, (H, cw)).astype(np.float32), (0, 0), 1.0))
        big = 0.4 * np.clip(field, 0.03, 1.0) * tex[..., None]
        out.append(np.stack([big[:, 3 * k:3 * k + W] for k in range(N)]).astype(np.float32))
    return out


def write_exr(path, arr):
    import OpenImageIO as oiio
    spec = oiio.ImageSpec(arr.shape[1], arr.shape[0], 3, oiio.HALF)
    o = oiio.ImageOutput.create(str(path))
    o.open(str(path), spec)
    o.write_image(arr)
    o.close()


@pytest.fixture(scope="module")
def job(tmp_path_factory):
    import cv2
    import numpy as np
    from cmr.checks.offline import colourspace as cs
    d = tmp_path_factory.mktemp("source_offline")
    a, b = plates()
    for name, p in (("A", a), ("B", b)):
        (d / name).mkdir()
        for k in range(N):
            write_exr(d / name / f"pl{name}.{1001 + k:04d}.exr", p[k])
    x = (np.arange(W) + 0.5) / W
    w = np.clip((x - 0.5) / 0.04 + 0.5, 0, 1).astype(np.float32)[None, :, None]
    bad = cs.rgb_to_rgb("ap1", "sgamut3cine").T.astype(np.float32)
    (d / "final").mkdir()
    write_exr(d / "final" / "sh.1000.exr", np.zeros((H, W, 3), np.float32))
    for k in range(N):
        write_exr(d / "final" / f"sh.{1001 + k:04d}.exr", a[k] * (1 - w) + (b[k] @ bad) * w)
    (d / "ref").mkdir()
    bar = int(round((1 - (W / H) / 2.39) / 2 * H))
    for k in range(OFF, N):                        # offline 1001 = render 1003 (offset +2)
        clean = a[k] * (1 - w) + b[k] * w          # the editor's temp comp: correct colour
        lin = clean @ cs.rgb_to_rgb("sgamut3cine", "bt709").T * 1.2
        img = (np.clip(cs.from_linear(cs.tone(lin), "bt1886"), 0, 1)[..., ::-1] * 255 + 0.5).astype(np.uint8)
        img[:bar] = 0
        img[H - bar:] = 0
        cv2.putText(img, f"REF {1001 + k - OFF}", (int(0.4 * W), H - bar // 3), cv2.FONT_HERSHEY_SIMPLEX,
                    0.5, (230, 230, 230), 1, cv2.LINE_AA)
        cv2.imwrite(str(d / "ref" / f"sh_ref{1001 + k - OFF}.jpg"), img, [cv2.IMWRITE_JPEG_QUALITY, 92])
    (d / "s.yaml").write_text(yaml.safe_dump({"spec_version": 1, "video": {
        "fps": "24", "working_space": "lin_sgamut3cine"}, "timing": {
        "head_layout": [{"type": "slate", "frames": 1}, {"type": "program"}]}}))
    (d / "p.yaml").write_text(yaml.safe_dump({"profile_version": 1, "name": "p", "checks": {
        c: {} for c in CHECKS}}))
    return d


def run(d, matte, src_offset=0, tag="r", base_b=False):
    off = {"file": "ref/sh_ref####.jpg", "offset": OFF}
    if matte is not None:
        off["matte"] = matte
    (d / f"{tag}.yaml").write_text(yaml.safe_dump({"job_version": 1, "inputs": {
        "offline": off, "sources": [{"file": "A/plA.####.exr", "offset": 0},
                                    {"file": "B", "colour": "lin_sgamut3cine", "offset": src_offset,
                                     **({"role": "base"} if base_b else {})}]}}))
    rc = main(["check", "--spec", str(d / "s.yaml"), "--profile", str(d / "p.yaml"), "--job",
               str(d / f"{tag}.yaml"), "--report", "json", "-o", str(d / f"rep_{tag}"),
               "--max-findings", "0", str(d / "final")])
    rep = json.loads((d / f"rep_{tag}" / "cmr_report_latest.json").read_text())
    by = {}
    for f in rep["files"][0]["findings"]:
        by.setdefault(f["check_id"], []).append(f)
    return rc, by


def test_split_screen_confusion_offset_matte_content(job):
    rc, by = run(job, {"aspect": 2.39})
    sc = {f["evidence"][0].get("source"): f for f in by["source.colour"] if f["evidence"][0].get("kind") == "source"}
    assert sc[1]["severity"] == "PASS", sc[1]["message"]
    assert sc[2]["severity"] == "WARN" and "read as ACES AP1" in sc[2]["message"], sc[2]["message"]
    assert 0.3 < sc[1]["evidence"][0]["share"] < 0.6 and 0.3 < sc[2]["evidence"][0]["share"] < 0.6
    (base,) = [f for f in by["source.colour"] if f["evidence"][0].get("kind") == "base"]
    assert base["severity"] == "PASS" and base["evidence"][0]["source"] == 1    # first entry
    assert base["evidence"][0]["share"] >= 0.40
    off = {f["evidence"][0]["source"]: f for f in by["inputs.source_offset"]}
    assert off[0]["severity"] == "PASS" and off[1]["severity"] == "PASS", [f["message"] for f in off.values()]
    (m,) = by["offline.matte"]
    assert m["severity"] == "PASS" and "2.39" in m["message"]
    content = [f for f in by["offline.content"] if f["evidence"][0]["kind"] == "content"]
    assert len(content) == 1 and content[0]["severity"] == "PASS", content[0]["message"]
    assert content[0]["evidence"][0]["share"] > 0.8 and "split screen" in content[0]["message"]
    assert "inferred: 2 source plates" in content[0]["message"]
    assert not [f for f in by["offline.colour"] if f["severity"] in ("WARN", "FAIL")]  # one shot
    assert [f for f in by["offline.colour"] if f["severity"] == "INFO" and "informational" in f["message"]]
    assert len(by["inputs.coverage"]) == 3 and rc == 1


def test_wrong_offset_and_matte_declarations(job):
    rc, by = run(job, "none", src_offset=1, tag="wrong")
    off = {f["evidence"][0]["source"]: f for f in by["inputs.source_offset"]}
    assert off[1]["severity"] == "WARN" and "configured frame offset +1 but the pictures show +0" \
        in off[1]["message"], off[1]["message"]
    (m,) = by["offline.matte"]
    assert m["severity"] == "WARN" and "declared none" in m["message"]
    rc, by = run(job, None, tag="undeclared", base_b=True)
    (base,) = [f for f in by["source.colour"] if f["evidence"][0].get("kind") == "base"]
    assert base["evidence"][0]["source"] == 2 and base["evidence"][0]["role"] == "set"
    assert base["severity"] == "PASS"
    (m,) = by["offline.matte"]
    assert m["severity"] == "INFO" and "aspect: 2.39" in m["message"], m["message"]
