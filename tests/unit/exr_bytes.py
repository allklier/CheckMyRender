"""Header-only OpenEXR files for tests (no pixel data: enough for cmr.exr.read_header and the
sequence scan, not for decoding). Layout per the OpenEXR file layout: magic, version 2,
attributes `name\\0 type\\0 int32 size value`, terminating NUL."""
import struct

PTYPE = {"uint": 0, "half": 1, "float": 2}
COMP = {"none": 0, "rle": 1, "zips": 2, "zip": 3, "piz": 4, "dwaa": 8}


def _attr(name, atype, value: bytes) -> bytes:
    return name.encode() + b"\0" + atype.encode() + b"\0" + struct.pack("<i", len(value)) + value


def packed_tc(hh, mm, ss, ff, drop=False) -> int:
    bcd = lambda v: ((v // 10) << 4) | (v % 10)
    return bcd(ff) | (0x40 if drop else 0) | (bcd(ss) << 8) | (bcd(mm) << 16) | (bcd(hh) << 24)


def header(width=64, height=36, channels=("B", "G", "R"), ptype="half", compression="zip",
           data_window=None, fps=None, timecode=None, flags=0) -> bytes:
    ch = b"".join(c.encode() + b"\0" + struct.pack("<iB3xii", PTYPE[ptype], 0, 1, 1)
                  for c in channels) + b"\0"
    dw = data_window or (0, 0, width - 1, height - 1)
    out = b"\x76\x2f\x31\x01" + struct.pack("<I", 2 | flags)
    out += _attr("channels", "chlist", ch)
    out += _attr("compression", "compression", bytes([COMP[compression]]))
    out += _attr("dataWindow", "box2i", struct.pack("<4i", *dw))
    out += _attr("displayWindow", "box2i", struct.pack("<4i", 0, 0, width - 1, height - 1))
    out += _attr("lineOrder", "lineOrder", b"\0")
    out += _attr("pixelAspectRatio", "float", struct.pack("<f", 1.0))
    if fps:
        out += _attr("framesPerSecond", "rational", struct.pack("<iI", *fps))
    if timecode is not None:
        out += _attr("timeCode", "timecode", struct.pack("<II", timecode, 0))
    return out + b"\0"


def write_seq(folder, prefix="sh.", suffix=".exr", numbers=range(1001, 1011), width=4, **kw):
    """Header-only frames `prefix + number (zero-padded to width) + suffix`; kw per header()
    or a callable n -> kw dict."""
    folder.mkdir(parents=True, exist_ok=True)
    for n in numbers:
        args = kw["per_frame"](n) if "per_frame" in kw else kw
        (folder / f"{prefix}{n:0{width}d}{suffix}").write_bytes(header(**args))
