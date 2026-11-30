"""Slates on EXR sequences and the comp slate template (D27 addendum), no OCR: display conversion,
ignore-region boxes (also the movie path's drawbox fill), integer / regex / date rules,
`{media.*}` and folder tokens, template validation."""
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from cmr.analysis import missing_modules
from cmr.config import ConfigError
from cmr.checks.slate import content, reader
from cmr.checks.slate.compare import compare, compare_regex, parse_date
from cmr.checks.slate.template import Template


@pytest.mark.smoke
def test_integer_regex_and_date_rules():
    assert compare("008", "8", "integer").status == "match"
    assert compare("8/8", "8 / 8", "integer").status == "match"
    assert compare("8/8", "8/10", "integer").status == "mismatch"
    assert compare("151", "15l", "integer").status == "confusable"
    assert compare("151", "150", "integer").status == "mismatch"
    assert compare_regex(r"XYZ_010_020_v008_[a-z]{2,3}", "XYZ 010-020_v008 ab").status == "match"
    assert compare_regex(r"XYZ_010_020_v008_[a-z]{2,3}", "XYZ_010_030_v008_ab").status == "mismatch"
    assert compare_regex(r"XYZ_010_020_v008_[a-z]{2,3}", "XYZ_010_020_v008").status == "mismatch"
    for text in ("2026_11_28", "2026 11 28", "2026_11.28", "20261128"):
        assert str(parse_date(text, "YYYY_MM_DD")) == "2026-11-28", text
    assert parse_date("2026_13_28", "YYYY_MM_DD") is None


@pytest.mark.smoke
def test_render_regex_escapes_tokens_and_keeps_quantifiers():
    ns = {"file": {"shot": "AB.C_01", "version": "008"}, "job": {}}
    pat = content.render_regex("{file.shot}_v{file.version}_[a-z]{2,3}", ns)
    assert pat == r"AB\.C_01_v008_[a-z]{2,3}"
    assert compare_regex(pat, "AB.C 01_v008_xy").status == "match"
    assert compare_regex(pat, "ABXC_01_v008_xy").status == "mismatch"
    assert content.render_regex("{job.missing}_x", ns) is None


@pytest.mark.smoke
def test_template_ignore_regions_and_expect_regex():
    t = Template({"template_version": 1, "fields": {
        "FILE NAME": {"expect_regex": "{file.shot}_v{file.version}_[a-z]{2,3}"},
        "VERSION": {"type": "integer", "expect": "{file.version}"}},
        "ignore_regions": [{"x0": 0.7, "y0": 0.05, "x1": 0.95, "y1": 0.4}]})
    assert t.regexes({}) == {"FILE NAME": "{file.shot}_v{file.version}_[a-z]{2,3}"}
    assert t.regexes({"FILE NAME": "exact"}) == {}          # a job expect replaces the regex
    assert t.ignore_regions[0]["x0"] == 0.7
    with pytest.raises(ConfigError, match="not both"):
        Template({"template_version": 1, "fields": {"F": {"expect": "a", "expect_regex": "b"}}})


@pytest.mark.smoke
def test_pixel_boxes_round_outward():
    assert reader.pixel_boxes([{"x0": 0.7, "y0": 0.03, "x1": 0.98, "y1": 0.4}], 1920, 1080) == \
        [(1344, 32, 538, 400)]
    assert reader.pixel_boxes([{"y0": 0.89}], 100, 100) == [(0, 89, 100, 11)]
    assert reader.pixel_boxes([], 100, 100) == []


def _ctx(seg_frames=1, n=13):
    tl = SimpleNamespace(segment=lambda k: {"type": "slate", "start": 0, "end": seg_frames - 1},
                         program_start=seg_frames, program_end=n - 1, file_frames=n)
    return SimpleNamespace(timeline=tl)


@pytest.mark.smoke
def test_media_tokens():
    assert content.media_tokens(_ctx()) == {"program_frames": 12, "frames": 13, "slate_frames": 1}


def test_folder_tokens(tmp_path):
    d = tmp_path / "SHOT_v012"
    d.mkdir()
    seq = SimpleNamespace(kind="sequence", sequence=SimpleNamespace(folder=d))
    job = {"folder_regex": r"^SHOT_v(?P<version>\d{3})$"}
    assert content.folder_tokens(seq, job) == {"version": "012"}
    assert content.folder_tokens(seq, {}) == {}
    mov = SimpleNamespace(kind="file", path=str(d / "x.mov"))
    assert content.folder_tokens(mov, job) == {"version": "012"}
    assert content.folder_tokens(seq, {"folder_regex": r"^other_v(?P<version>\d+)$"}) == {}


@pytest.mark.skipif(missing_modules(("numpy",)), reason="needs numpy")
@pytest.mark.smoke
def test_display_conversion_values():
    """S-Gamut3.Cine linear white 1.0 -> Reinhard 0.5 -> BT.1886 inverse 0.749 -> gray 191;
    the near-black background 0.004 -> 0.004^(1/2.4) ~ 0.10 -> 26; a display working space
    passes code values through."""
    import numpy as np
    from cmr.checks.offline import colourspace as cs
    from cmr.checks.slate import display
    M = cs.rgb_to_rgb("bt709", "sgamut3cine")
    rgb = np.array([[[1.0, 1.0, 1.0], [0.004, 0.004, 0.004], [12.0, 12.0, 12.0]]]) @ M.T
    g = display.to_gray(rgb.astype(np.float32), "lin_sgamut3cine")
    assert g.tolist() == [[191, 26, 247]]
    assert display.to_gray(np.full((1, 1, 3), 0.5, np.float32), "rec709").tolist() == [[128]]
    assert display.working_space({"video": {"working_space": "acescg"}})[0] == "acescg"
    assert display.working_space({})[0] == "acescg"


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not found")
def test_movie_drawbox_fill_blanks_the_region(tmp_path):
    """The movie path's ignore-region fill (`drawbox ... t=fill` before -pix_fmt gray) gives
    black inside the box and leaves the rest (ffmpeg 6.1.1 / 7.1.1 `-h filter=drawbox`)."""
    out = tmp_path / "g.pgm"
    (x, y, w, h), = reader.pixel_boxes([{"x0": 0.5, "y0": 0.5}], 64, 32)
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=white:s=64x32", "-frames:v",
                    "1", "-vf", f"drawbox=x={x}:y={y}:w={w}:h={h}:color=black:t=fill",
                    "-pix_fmt", "gray", str(out)], check=True)
    data = out.read_bytes()
    px = data[-64 * 32:]
    assert px[0] > 200 and px[31 * 64 + 63] < 20 and px[15 * 64 + 63] > 200
