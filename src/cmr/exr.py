"""OpenEXR header reader in pure Python (D5 sequences): no OpenImageIO needed in the core.

Reads only the header (the attribute list at the start of the file), so checking the
headers of every frame of a long sequence costs milliseconds per frame. Format (OpenEXR
file layout, "Technical Introduction" / "OpenEXR File Layout"): magic 20000630 (bytes
76 2f 31 01), a 4-byte version field (low byte = 2; flag 0x200 tiled, 0x400 long names,
0x800 deep data, 0x1000 multi-part), then attributes `name\\0 type\\0 int32 size value`
until an empty name. Multi-part files: only the first part's header is read (`parts` says
whether there are more). Verified against OpenImageIO 3.2.2 on files written by ffmpeg 6.1.1
(exr encoder) and by OpenImageIO (tests/unit/test_exr_header.py).
"""
from __future__ import annotations

import struct
from fractions import Fraction
from pathlib import Path

MAGIC = b"\x76\x2f\x31\x01"
PIXEL_TYPES = {0: "uint", 1: "half", 2: "float"}
COMPRESSION = {0: "none", 1: "rle", 2: "zips", 3: "zip", 4: "piz", 5: "pxr24", 6: "b44",
               7: "b44a", 8: "dwaa", 9: "dwab"}
MAX_HEADER = 1 << 20     # a header larger than 1 MiB is treated as unreadable


class EXRError(ValueError):
    pass


def _cstr(buf: bytes, pos: int) -> tuple[str, int]:
    end = buf.index(b"\0", pos)
    return buf[pos:end].decode("latin-1"), end + 1


def _chlist(v: bytes) -> list[dict]:
    out, pos = [], 0
    while pos < len(v) and v[pos] != 0:
        name, pos = _cstr(v, pos)
        ptype, plinear, xs, ys = struct.unpack_from("<iB3xii", v, pos)
        pos += 16
        out.append({"name": name, "type": PIXEL_TYPES.get(ptype, f"unknown_{ptype}"),
                    "x_sampling": xs, "y_sampling": ys})
    return out


def timecode_from_packed(time_and_flags: int) -> tuple[str, bool]:
    """SMPTE 12M packed BCD (the EXR `timecode` attribute's first uint32) -> ("HH:MM:SS:FF",
    drop). Bits: 0-3 frame units, 4-5 frame tens, 6 drop flag, 8-11/12-14 seconds,
    16-19/20-22 minutes, 24-27/28-29 hours."""
    t = time_and_flags

    def bcd(shift, units_bits, tens_bits):
        return ((t >> (shift + 4)) & ((1 << tens_bits) - 1)) * 10 + ((t >> shift) & 0xF)
    ff, ss, mm, hh = bcd(0, 4, 2), bcd(8, 4, 3), bcd(16, 4, 3), bcd(24, 4, 2)
    drop = bool(t & 0x40)
    return f"{hh:02d}:{mm:02d}:{ss:02d}{';' if drop else ':'}{ff:02d}", drop


def _value(atype: str, v: bytes):
    if atype == "chlist":
        return _chlist(v)
    if atype == "compression":
        return COMPRESSION.get(v[0], f"unknown_{v[0]}")
    if atype == "box2i":
        x0, y0, x1, y1 = struct.unpack("<4i", v)
        return [x0, y0, x1, y1]
    if atype == "rational":
        n, d = struct.unpack("<iI", v)
        return f"{n}/{d}"
    if atype == "timecode":
        tf, ud = struct.unpack("<II", v)
        return {"packed": tf, "user": ud, "timecode": timecode_from_packed(tf)[0],
                "drop": timecode_from_packed(tf)[1]}
    if atype == "int":
        return struct.unpack("<i", v)[0]
    if atype == "float":
        return struct.unpack("<f", v)[0]
    if atype == "string":
        return v.decode("utf-8", "replace")
    if atype == "lineOrder":
        return {0: "increasing_y", 1: "decreasing_y", 2: "random_y"}.get(v[0], v[0])
    if atype == "tiledesc":
        xs, ys, mode = struct.unpack("<IIB", v)
        return {"x_size": xs, "y_size": ys, "mode": mode}
    return None   # other types: name and size are kept, the value is not decoded


def read_header(path: str | Path) -> dict:
    """The first part's header: {version, tiled, deep, multipart, attributes {name: value},
    types {name: type}} plus the summary keys checks compare: `channels` ([{name, type}]),
    `compression`, `data_window` / `display_window` ([x0, y0, x1, y1] inclusive), `width` /
    `height` (display window), `pixel_types` (sorted set of channel types), `fps` (Fraction or
    None, attribute framesPerSecond), `timecode` ("HH:MM:SS:FF" or None, attribute timeCode).
    EXRError when the file is not an OpenEXR file or the header is cut short."""
    with open(path, "rb") as f:
        buf = f.read(65536)
        if buf[:4] != MAGIC:
            raise EXRError("not an OpenEXR file (magic number)")
        flags = struct.unpack_from("<I", buf, 4)[0]
        attrs, types, pos = {}, {}, 8
        while True:
            try:
                if buf[pos] == 0:
                    break
                name, p2 = _cstr(buf, pos)
                atype, p3 = _cstr(buf, p2)
                (size,) = struct.unpack_from("<i", buf, p3)
                if size < 0 or p3 + 4 + size > MAX_HEADER:
                    raise EXRError(f"attribute {name!r}: bad size {size}")
                if p3 + 4 + size > len(buf):
                    raise IndexError
                v = buf[p3 + 4:p3 + 4 + size]
                types[name] = atype
                try:
                    attrs[name] = _value(atype, v)
                except (struct.error, IndexError, ValueError):
                    attrs[name] = None
                pos = p3 + 4 + size
            except (IndexError, ValueError, struct.error) as e:
                if isinstance(e, EXRError):
                    raise
                more = f.read(65536)          # header longer than what was read so far
                if not more or len(buf) >= MAX_HEADER:
                    raise EXRError("header cut short") from None
                buf += more
    chans = attrs.get("channels") or []
    dw, dsp = attrs.get("dataWindow"), attrs.get("displayWindow")
    # the standard name is framesPerSecond; OpenImageIO 3.2 writes "FramesPerSecond" as given
    fps = next((v for k, v in attrs.items() if k.lower() == "framespersecond" and v), None)
    tc = attrs.get("timeCode")
    return {
        "version": flags & 0xFF, "tiled": bool(flags & 0x200), "deep": bool(flags & 0x800),
        "multipart": bool(flags & 0x1000), "attributes": attrs, "types": types,
        "channels": [{"name": c["name"], "type": c["type"]} for c in chans],
        "pixel_types": sorted({c["type"] for c in chans}),
        "compression": attrs.get("compression"),
        "data_window": dw, "display_window": dsp,
        "width": dsp[2] - dsp[0] + 1 if dsp else None,
        "height": dsp[3] - dsp[1] + 1 if dsp else None,
        "fps": Fraction(fps) if fps and not fps.endswith("/0") else None,
        "timecode": tc["timecode"] if isinstance(tc, dict) else None,
    }
