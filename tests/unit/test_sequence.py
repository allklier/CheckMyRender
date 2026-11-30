"""Image sequences (D5) without decoding: the pure-Python EXR header reader, argument forms,
the folder scan (gaps, duplicates, padding) and header consistency, on header-only files."""
import os
import shutil
import subprocess
from fractions import Fraction
from pathlib import Path

import pytest

from cmr import exr, sequence
from cmr.checks.sequence import SequenceFrames, SequenceHeaders
from cmr.engine import CheckContext, Timeline
from cmr.model import Severity

from exr_bytes import header, packed_tc, write_seq


@pytest.mark.smoke
def test_header_reader_fields(tmp_path):
    f = tmp_path / "a.exr"
    f.write_bytes(header(width=64, height=36, channels=("A", "B", "G", "R"), ptype="float",
                         compression="piz", data_window=(2, 3, 50, 30), fps=(24000, 1001),
                         timecode=packed_tc(1, 2, 3, 4, drop=True)))
    h = exr.read_header(f)
    assert h["channels"] == [{"name": c, "type": "float"} for c in "ABGR"]
    assert (h["width"], h["height"], h["compression"]) == (64, 36, "piz")
    assert h["data_window"] == [2, 3, 50, 30] and h["display_window"] == [0, 0, 63, 35]
    assert h["fps"] == Fraction(24000, 1001) and h["timecode"] == "01:02:03;04"
    assert h["pixel_types"] == ["float"] and not (h["tiled"] or h["multipart"] or h["deep"])


def test_timecode_bcd():
    assert exr.timecode_from_packed(0x01000000) == ("01:00:00:00", False)   # OpenImageIO wrote this
    assert exr.timecode_from_packed(packed_tc(23, 59, 59, 29)) == ("23:59:59:29", False)
    assert exr.timecode_from_packed(packed_tc(0, 10, 0, 2, True))[1] is True


def test_header_reader_rejects(tmp_path):
    (tmp_path / "x.exr").write_bytes(b"not an exr file at all")
    with pytest.raises(exr.EXRError, match="magic"):
        exr.read_header(tmp_path / "x.exr")
    (tmp_path / "cut.exr").write_bytes(header()[:40])
    with pytest.raises(exr.EXRError, match="cut short"):
        exr.read_header(tmp_path / "cut.exr")


def test_header_reader_long_header(tmp_path):
    """A header longer than the first 64 KiB read (e.g. big metadata strings)."""
    big = header()[:-1] + exr_attr("comments", "string", b"x" * 100_000) + b"\0"
    (tmp_path / "big.exr").write_bytes(big)
    assert exr.read_header(tmp_path / "big.exr")["attributes"]["comments"] == "x" * 100_000


def exr_attr(name, atype, value):
    import struct
    return name.encode() + b"\0" + atype.encode() + b"\0" + struct.pack("<i", len(value)) + value


def test_header_reader_matches_ffmpeg_file(tmp_path):
    """A real file from ffmpeg's exr encoder (half, zip1): channels, size, compression, fps."""
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not found")
    f = tmp_path / "f.%04d.exr"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=48x32:r=24",
                    "-frames:v", "1", "-vf", "format=gbrpf32le", "-c:v", "exr", "-format", "half",
                    "-compression", "zip1", "-start_number", "7", str(f)], check=True)
    h = exr.read_header(tmp_path / "f.0007.exr")
    assert [c["name"] for c in h["channels"]] == ["B", "G", "R"] and h["pixel_types"] == ["half"]
    assert (h["width"], h["height"], h["compression"], h["fps"]) == (48, 32, "zips", 24)


@pytest.mark.smoke
@pytest.mark.parametrize("arg,expect", [
    ("d/sh.####.exr", ("sh.", ".exr", 4)), ("d/sh.%04d.exr", ("sh.", ".exr", 4)),
    ("d/sh.%d.exr", ("sh.", ".exr", 0)), ("d/sh_v002.1001.exr", ("sh_v002.", ".exr", None)),
    ("d/SH.1001.EXR", ("SH.", ".EXR", None)), ("d/100%.#.exr", ("100%.", ".exr", 1)),
    ("d/100%%.%04d.exr", ("100%.", ".exr", 4))])
def test_parse_arg_forms(arg, expect):
    folder, prefix, suffix, pad = sequence.parse_arg(arg)
    assert (folder, prefix, suffix, pad) == (Path("d"), *expect)


def test_is_sequence_arg(tmp_path):
    assert sequence.is_sequence_arg("x/a.####.exr") and sequence.is_sequence_arg(tmp_path)
    assert not sequence.is_sequence_arg("x/spot#1.mov") and not sequence.is_sequence_arg("x/a%d.mov")


@pytest.mark.smoke
def test_scan_gaps_and_forms(tmp_path):
    write_seq(tmp_path / "s", numbers=[1001, 1002, 1003, 1006, 1007, 1010])
    (tmp_path / "s" / "._sh.1004.exr").write_bytes(b"AppleDouble")   # ignored
    (tmp_path / "s" / "other.txt").write_text("x")
    for arg in ("sh.####.exr", "sh.%04d.exr", "sh.1006.exr", ""):
        seq = sequence.open_sequence(tmp_path / "s" / arg if arg else tmp_path / "s")
        assert (seq.first, seq.last, seq.length, seq.padding) == (1001, 1010, 10, 4)
        assert seq.missing == [1004, 1005, 1008, 1009]
        assert seq.runs(seq.missing) == [(1004, 1005), (1008, 1009)]
        assert seq.display == "sh.####.exr" and seq.printf == "sh.%04d.exr"


def test_scan_padding_duplicates_and_errors(tmp_path):
    write_seq(tmp_path / "u", numbers=[8, 9, 10, 11], width=1)          # unpadded
    seq = sequence.open_sequence(tmp_path / "u" / "sh.#.exr")
    assert seq.padding == 0 and seq.printf == "sh.%d.exr" and not seq.odd_names
    write_seq(tmp_path / "m", numbers=range(1001, 1005))
    write_seq(tmp_path / "m", numbers=[1005], width=5)                  # sh.01005.exr
    write_seq(tmp_path / "m", numbers=[1002], width=5)                  # duplicate number
    seq = sequence.open_sequence(tmp_path / "m" / "sh.####.exr")
    assert seq.padding is None and seq.printf is None
    assert seq.odd_names == ["sh.01002.exr", "sh.01005.exr"]
    assert seq.duplicates == {1002: ["sh.01002.exr", "sh.1002.exr"]}
    write_seq(tmp_path / "two", prefix="a.", numbers=[1])
    write_seq(tmp_path / "two", prefix="b.", numbers=[1])
    with pytest.raises(sequence.SequenceError, match="several sequences"):
        sequence.open_sequence(tmp_path / "two")
    with pytest.raises(sequence.SequenceError, match="no frames"):
        sequence.open_sequence(tmp_path / "u" / "nope.####.exr")
    with pytest.raises(sequence.SequenceError, match="no EXR frames"):
        sequence.open_sequence(_empty(tmp_path))


def _empty(tmp_path):
    d = tmp_path / "empty"
    d.mkdir()
    return d


def test_header_issues_and_identity(tmp_path):
    def per(n):
        kw = {"timecode": packed_tc(1, 0, 0, n - 1001)}
        if n in (1004, 1005):
            kw.update(width=32)
        if n == 1008:
            kw.update(compression="piz", channels=("A", "B", "G", "R"))
        return kw
    write_seq(tmp_path / "h", numbers=range(1001, 1011), per_frame=per)
    (tmp_path / "h" / "sh.1009.exr").write_bytes(b"garbage")
    seq = sequence.open_sequence(tmp_path / "h")
    assert list(seq.unreadable) == [1009]
    iss = {(i["key"], tuple(i["frames"])) for i in seq.header_issues()}
    assert ("size", (1004, 1005)) in iss and ("compression", (1008,)) in iss
    assert ("channels", (1008,)) in iss and not any(k == "data_window" for k, _ in iss)
    ch = next(i for i in seq.header_issues() if i["key"] == "channels")
    assert (ch["expected"], ch["actual"]) == ("B:half G:half R:half", "A:half B:half G:half R:half")
    ident = sequence.identity(seq)
    assert ident["frames"] == 10 and ident["size"] == sum(
        (tmp_path / "h" / n).stat().st_size for n in os.listdir(tmp_path / "h"))


def _ctx(check_id, seq, tc_frames=None):
    media = type("M", (), {"kind": "sequence", "sequence": seq})()
    tl = Timeline(Fraction(24), False, seq.length, 86400 if tc_frames is None else tc_frames,
                  "file", 0, 0, 0, seq.length - 1)
    return CheckContext(check_id, media, {}, {}, Severity.FAIL, tl)


def test_sequence_checks(tmp_path):
    def per(n):
        tc = packed_tc(1, 0, 0, n - 1001) if n != 1007 else packed_tc(1, 0, 5, 0)
        return {"timecode": tc, "width": 32 if n == 1003 else 64}
    write_seq(tmp_path / "c", numbers=[1001, 1002, 1003, 1006, 1007, 1008], per_frame=per)
    seq = sequence.open_sequence(tmp_path / "c")
    fr = SequenceFrames().evaluate(_ctx("sequence.frames", seq), [])
    assert [(f.message, f.frame_start, f.frame_end, f.severity) for f in fr] == [
        ("missing frames 1004-1005 (2)", 3, 4, Severity.FAIL)]
    hd = SequenceHeaders().evaluate(_ctx("sequence.headers", seq), [])
    msgs = sorted(f.message for f in hd)
    assert any(m.startswith("size differs from frame 1001 on frame(s) 1003: 32x36") for m in msgs)
    tcs = [f for f in hd if f.evidence[0]["kind"] == "timecode"]
    assert [(f.frame_start, f.frame_end) for f in tcs] == [(6, 6)]
