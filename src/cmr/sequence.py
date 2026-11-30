"""Image sequences as one media unit (D5): argument forms, folder scan, gaps, naming/padding,
header consistency. Pure Python (headers via cmr.exr); the ffmpeg main pass reads the
sequence through the image2 demuxer (media.ffmpeg_input).

Argument forms (`cmr check ARG`, job `inputs.mattes`):
- a printf pattern   `DIR/shot.%04d.exr`
- a hash pattern     `DIR/shot.####.exr` (number of `#` = padding; the padding found on disk is
                     what counts: a different width is reported, not rejected)
- one frame          `DIR/shot.1001.exr` (an .exr file always means "its sequence")
- a folder           `DIR/` holding the frames of exactly ONE sequence
The frame number is the LAST digit run before the extension (`shot_v002.1001.exr` -> 1001;
`shot_ref1001.jpg` -> 1001: no separator needed). Finals and mattes: OpenEXR only (.exr, any
case; DPX would need its own header reader). The job's offline (D38 addendum) may also be a
JPEG/PNG/TIFF sequence (`IMAGE_EXTS`; no headers read, decoded by ffmpeg's image2).

Time model (D6): file frame index = frame number - first frame number, so a gap keeps its
place on the timeline (timecodes stay continuous); `frames` lists the numbers that exist.
"""
from __future__ import annotations

import hashlib
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from . import exr
from .textnorm import nfc

EXTS = (".exr",)
IMAGE_EXTS = (".exr", ".jpg", ".jpeg", ".png", ".tif", ".tiff")   # offline sequences (D38)
_PRINTF = re.compile(r"%(0?)(\d*)d")
_HASHES = re.compile(r"#+")
_NUMBERED = re.compile(r"^(.*?)(\d+)(\.[A-Za-z0-9]+)$")
# header fields that must be equal on every frame (exr.read_header keys; `size` = display
# window WxH; `data_window` is compared only when the size is equal; `channels` as "R:half ...")
HEADER_KEYS = ("size", "data_window", "channels", "compression", "tiled", "deep", "multipart")


def _fields(h: dict) -> dict:
    out = {k: h.get(k) for k in HEADER_KEYS}
    out["size"] = f"{h.get('width')}x{h.get('height')}"
    out["channels"] = " ".join(f"{c['name']}:{c['type']}" for c in h.get("channels", []))
    out["data_window"] = " ".join(map(str, h.get("data_window") or []))
    return out


class SequenceError(ValueError):
    """The argument names no usable sequence (nothing found, several sequences in a folder)."""


@dataclass
class SequenceInfo:
    folder: Path
    prefix: str                      # name part before the frame number
    suffix: str                      # extension incl. the dot, as on disk
    padding: int | None              # digits of every name; 0 = unpadded; None = inconsistent
    frames: list[int]                # frame numbers that exist, ascending
    names: dict[int, str]            # frame number -> file name (first name for duplicates)
    duplicates: dict[int, list[str]] = field(default_factory=dict)   # number -> several names
    odd_names: list[str] = field(default_factory=list)   # names whose padding differs
    headers: dict[int, dict] = field(default_factory=dict)        # number -> exr.read_header()
    unreadable: dict[int, str] = field(default_factory=dict)      # number -> error text

    @property
    def first(self) -> int:
        return self.frames[0]

    @property
    def last(self) -> int:
        return self.frames[-1]

    @property
    def length(self) -> int:
        """Frames on the timeline, first..last inclusive (gaps included)."""
        return self.last - self.first + 1

    @property
    def missing(self) -> list[int]:
        have = set(self.frames)
        return [n for n in range(self.first, self.last + 1) if n not in have]

    @property
    def display(self) -> str:
        """`shot.####.exr` (hash per padding digit; `#` alone when unpadded or inconsistent)."""
        return f"{self.prefix}{'#' * (self.padding or 1)}{self.suffix}"

    @property
    def printf(self) -> str | None:
        """image2 pattern when every name has one padding (`shot.%04d.exr`), else None."""
        if self.padding is None or self.duplicates:
            return None
        esc = lambda s: s.replace("%", "%%")
        num = f"%0{self.padding}d" if self.padding else "%d"
        return f"{esc(self.prefix)}{num}{esc(self.suffix)}"

    def path(self, number: int) -> Path:
        return self.folder / self.names[number]

    def runs(self, numbers: list[int]) -> list[tuple[int, int]]:
        """Consecutive runs of frame numbers: [1003, 1004, 1009] -> [(1003, 1004), (1009, 1009)]."""
        out: list[list[int]] = []
        for n in sorted(numbers):
            if out and n == out[-1][1] + 1:
                out[-1][1] = n
            else:
                out.append([n, n])
        return [(a, b) for a, b in out]

    def header_issues(self) -> list[dict]:
        """Header fields that differ from the first readable frame: [{key, expected, actual,
        frames [numbers]}], one entry per key and differing value."""
        readable = [n for n in self.frames if n in self.headers]
        if not readable:
            return []
        ref = _fields(self.headers[readable[0]])
        out: dict[tuple, dict] = {}
        for n in readable[1:]:
            h = _fields(self.headers[n])
            for k in HEADER_KEYS:
                if k == "data_window" and h["size"] != ref["size"]:
                    continue
                if h.get(k) != ref.get(k):
                    key = (k, repr(h.get(k)))
                    out.setdefault(key, {"key": k, "expected": ref.get(k), "actual": h.get(k),
                                         "frames": []})["frames"].append(n)
        return list(out.values())

    def summary(self) -> dict:
        """For the report (files[].sequence) and the log: no picture data."""
        h = self.headers.get(self.first, {})
        return {"folder": str(self.folder), "pattern": self.display, "first": self.first,
                "last": self.last, "length": self.length, "existing": len(self.frames),
                "missing": len(self.missing), "padding": self.padding,
                "duplicates": len(self.duplicates), "odd_names": len(self.odd_names),
                "unreadable_headers": len(self.unreadable),
                "channels": [c["name"] for c in h.get("channels", [])],
                "pixel_types": h.get("pixel_types"), "compression": h.get("compression"),
                "timecode": h.get("timecode"),
                "fps": str(h["fps"]) if h.get("fps") else None}


def is_sequence_arg(path: str | Path) -> bool:
    """True when `path` names a sequence: a folder, or a name with a sequence extension (.exr:
    a pattern or one frame). A movie name with `#` or `%` in it is not a sequence."""
    p = Path(path)
    return p.suffix.lower() in EXTS or p.is_dir()


def _scan(folder: Path, prefix: str, suffix: str) -> dict[int, list[str]]:
    rx = re.compile(re.escape(prefix) + r"(\d+)" + re.escape(suffix) + "$")
    by_num: dict[int, list[str]] = {}
    for n in sorted(os.listdir(folder)):
        if n.startswith("."):         # macOS AppleDouble `._x` files
            continue
        m = rx.fullmatch(nfc(n))
        if m and (folder / n).is_file():
            by_num.setdefault(int(m.group(1)), []).append(n)
    return by_num


def _from_folder(folder: Path, exts=EXTS) -> tuple[str, str]:
    groups = Counter()
    for n in os.listdir(folder):
        m = _NUMBERED.match(nfc(n))
        if m and m.group(3).lower() in exts and not n.startswith(".") and (folder / n).is_file():
            groups[(m.group(1), m.group(3))] += 1
    if not groups:
        kind = "EXR" if exts == EXTS else "image"
        raise SequenceError(f"no {kind} frames in folder {folder}")
    if len(groups) > 1:
        names = ", ".join(f"{p}#{s} ({c} files)" for (p, s), c in sorted(groups.items()))
        raise SequenceError(f"folder {folder} holds several sequences ({names}): give a pattern "
                            "like DIR/name.####.exr")
    return next(iter(groups))


def parse_arg(path: str | Path, exts=EXTS) -> tuple[Path, str, str, int | None]:
    """-> (folder, prefix, suffix, padding asked for or None). SequenceError when the argument
    is not a sequence form. `exts`: extensions a one-frame name or a folder may have."""
    p = Path(path)
    if p.is_dir():
        return (p, *_from_folder(p, exts), None)
    name = nfc(p.name)
    m = _PRINTF.search(name)
    if m:
        pad = int(m.group(2)) if m.group(2) else 0
        return p.parent, name[:m.start()].replace("%%", "%"), name[m.end():].replace("%%", "%"), pad
    m = _HASHES.search(name)
    if m:
        return p.parent, name[:m.start()], name[m.end():], len(m.group(0))
    m = _NUMBERED.match(name)
    if m and m.group(3).lower() in exts:
        return p.parent, m.group(1), m.group(3), None
    ext = "exr" if exts == EXTS else "jpg"
    raise SequenceError(f"{path}: not an image sequence (use DIR/name.####.{ext}, "
                        f"DIR/name.%04d.{ext}, one frame DIR/name.1001.{ext}, or a folder)")


def open_sequence(path: str | Path, read_headers: bool = True, exts=EXTS) -> SequenceInfo:
    """Scan the folder for the sequence `path` names; read every frame's EXR header (EXR
    only: other image types have no header reader, `headers` stays empty)."""
    folder, prefix, suffix, _ = parse_arg(path, exts)
    if not folder.is_dir():
        raise SequenceError(f"folder {folder} not found")
    by_num = _scan(folder, prefix, suffix)
    if not by_num:
        raise SequenceError(f"no frames matching {prefix}#{suffix} in {folder}")
    names = {n: ns[0] for n, ns in by_num.items()}
    dups = {n: ns for n, ns in by_num.items() if len(ns) > 1}
    digits = {x: _digits(x, prefix, suffix) for ns in by_num.values() for x in ns}
    wset = Counter(len(d) for d in digits.values())
    odd: list[str] = []
    if len(wset) == 1:
        padding = next(iter(wset))          # every name has the same number of digits
    elif not any(len(d) > 1 and d.startswith("0") for d in digits.values()):
        padding = 0                         # 1, 2, ..., 10: unpadded numbering
    else:
        common = wset.most_common(1)[0][0]
        padding = None
        odd = sorted(x for x, d in digits.items() if len(d) != common)
    seq = SequenceInfo(folder, prefix, suffix, padding, sorted(by_num), names, dups, odd)
    if read_headers and suffix.lower() in EXTS:
        for n in seq.frames:
            try:
                seq.headers[n] = exr.read_header(seq.path(n))
            except (OSError, exr.EXRError) as e:
                seq.unreadable[n] = str(e)
    return seq


def _digits(name: str, prefix: str, suffix: str) -> str:
    return name[len(prefix):len(name) - len(suffix)]


def identity(seq: SequenceInfo) -> dict:
    """Like engine.file_identity for a sequence: total size, frame count, sha256 of the first
    MiB of the first frame and the last MiB of the last frame."""
    size = sum(seq.path(n).stat().st_size for n in seq.frames)
    h = hashlib.sha256()
    with seq.path(seq.first).open("rb") as f:
        h.update(f.read(1 << 20))
    with seq.path(seq.last).open("rb") as f:
        f.seek(0, 2)
        f.seek(max(0, f.tell() - (1 << 20)))
        h.update(f.read())
    return {"size": size, "frames": len(seq.frames), "sha256_head_tail_1MiB": h.hexdigest()}
