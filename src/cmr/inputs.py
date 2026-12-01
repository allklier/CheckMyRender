"""Extra job inputs (D38): job.yaml `inputs:` -> JobInputs, handed to every check as
`ctx.inputs` (None when the job file has no `inputs:` block).

    inputs:
      edit: edit/cut_v3.edl                 # CMX3600 EDL, FCP7 XML (xmeml) or FCPXML
      offline:
        file: offline/offline_v3.mov        # the editorial offline: a movie file, or an image
                                            # sequence (offline/sh010_ref####.jpg, .%04d., one
                                            # frame or a folder; JPEG/PNG/TIFF/EXR)
        edit: offline/offline_v3.xml        # its edit (optional)
        colour: rec709                      # default: display-referred Rec.709 / BT.1886 (D36)
        offset: 8                           # render frame = offline frame + offset (default 0)
        matte: {aspect: 2.39}               # expected letterbox/pillarbox (or `none`; D36 addendum)
        ignore_regions:                     # more areas to leave out (frame fractions)
          - {x0: 0.0, y0: 0.0, x1: 0.2, y1: 0.1}
      mattes:                               # EXR sequences, paired with the final by frame number
        - {folder: ../precomp/mattes, pattern: "sh010_matte.####.exr", channel: A, offset: 1}
      sources:                              # source plates (D41): EXR sequences
        - {file: ../plates/sh010_e01.####.exr, colour: lin_sgamut3cine, offset: 0}

Frame offsets (D38 addendum): `offset` = render frame - input frame, by frame NUMBER (a
sequence's number, a movie's file frame index); integer, may be negative. Handles: an offline
cut without the render's 8-frame head handle -> offset 8; a slate inserted in the render after
the comp -> the comp's mattes need offset 1.

Paths resolve like the job's other paths (absolute, `~`, else relative to the job file) and
must exist (config error otherwise, exit 3); every key is optional, unknown keys are config
errors (config.JOB_SCHEMA). Parsing of edits needs akcommon (analysis tier), loaded lazily.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

DEFAULT_OFFLINE_COLOUR = "rec709"   # display-referred Rec.709 primaries / BT.1886 (D36 default)
DEFAULT_MATTE_CHANNEL = "A"


def is_image_sequence(arg: str) -> bool:
    """An offline argument that names an image sequence (D38 addendum): a folder, a `#` or
    printf (`%04d`) pattern, or one frame with an image extension (sequence.IMAGE_EXTS)."""
    from .sequence import IMAGE_EXTS
    p = Path(arg).expanduser()
    return (p.is_dir() or "#" in p.name or bool(re.search(r"%0?\d*d", p.name))
            or p.suffix.lower() in IMAGE_EXTS)


class InputError(ValueError):
    """An input cannot be used for this file (e.g. edit rate differs from the file's)."""


@dataclass
class MatteInput:
    folder: str
    pattern: str
    channel: str = DEFAULT_MATTE_CHANNEL
    offset: int | None = None               # render frame = matte frame + offset (None = 0,
                                            # not given: measured offsets are only reported)

    @property
    def path(self) -> Path:
        return Path(self.folder) / self.pattern

    def sequence(self):
        """cmr.sequence.SequenceInfo of the matte (frames scanned, headers read)."""
        from .sequence import open_sequence
        return open_sequence(self.path)

    def frames(self):
        """analysis.ExrFrames of the matte; read(..., channels=(self.channel,))."""
        from .analysis import ExrFrames
        return ExrFrames(self.sequence())

    def pair(self, media, final_index: int, matte_seq) -> int | None:
        """Matte FILE frame index for the final's file frame index, by frame number minus the
        offset: an EXR final pairs render number R with matte number R - offset; a movie final
        pairs file frame i with the matte's (first + i - offset). None = no such matte frame."""
        n = (media.sequence.first + final_index) if media.kind == "sequence" \
            else matte_seq.first + final_index
        n -= self.offset or 0
        return n - matte_seq.first if n in matte_seq.names else None


@dataclass
class SourceInput:
    """A source plate (D41): an EXR sequence the render was comped from. `colour` = its colour
    space name (None = the render's working space); render frame = source frame + offset."""
    file: str
    colour: str | None = None
    offset: int | None = None
    role: str | None = None                 # "base": the background plate (D41 addendum)

    @property
    def name(self) -> str:
        """The sequence's name (name.####.exr), also when `file` is a folder or one frame."""
        from .sequence import SequenceError, open_sequence
        try:
            return open_sequence(self.file, read_headers=False).display
        except (SequenceError, OSError):
            return Path(self.file).name

    def sequence(self):
        from .sequence import open_sequence
        return open_sequence(self.file)

    def frames(self):
        from .analysis import ExrFrames
        return ExrFrames(self.sequence())

    def pair(self, media, final_index: int, seq) -> int | None:
        """Source FILE frame index for the render's file frame index (as MatteInput.pair)."""
        n = (media.sequence.first + final_index) if media.kind == "sequence" \
            else seq.first + final_index
        n -= self.offset or 0
        return n - seq.first if n in seq.names else None


@dataclass
class JobInputs:
    edit: str | None = None
    offline: dict | None = None            # {file, edit (or None), colour, offset, sequence
                                           #  [, matte, ignore_regions]}
    mattes: list[MatteInput] = field(default_factory=list)
    sources: list[SourceInput] = field(default_factory=list)

    @classmethod
    def from_settings(cls, d: dict | None) -> "JobInputs | None":
        """From config.job_settings()["inputs"] (paths already resolved and checked)."""
        if not d:
            return None
        return cls(edit=d.get("edit"), offline=d.get("offline"),
                   mattes=[MatteInput(m["folder"], m["pattern"], m.get("channel") or
                                      DEFAULT_MATTE_CHANNEL, m.get("offset"))
                           for m in d.get("mattes") or []],
                   sources=[SourceInput(s["file"], s.get("colour"), s.get("offset"), s.get("role"))
                            for s in d.get("sources") or []])

    def base_index(self) -> int | None:
        """The background (base) plate: the entry with `role: base`, else the first; None
        without sources."""
        if not self.sources:
            return None
        return next((i for i, s in enumerate(self.sources) if s.role == "base"), 0)

    def has(self, name: str) -> bool:
        return bool({"edit": self.edit, "offline": self.offline, "mattes": self.mattes,
                     "sources": self.sources}.get(name))

    def given(self) -> dict:
        """For the report (1.6 `inputs.given`; `sources` only when given)."""
        out = {"edit": self.edit, "offline": self.offline,
               "mattes": [{"folder": m.folder, "pattern": m.pattern, "channel": m.channel,
                           "offset": m.offset} for m in self.mattes]}
        if self.sources:
            out["sources"] = [{"file": s.file, "colour": s.colour, "offset": s.offset,
                               **({"role": s.role} if s.role else {})} for s in self.sources]
        return out

    def read_edit(self, which: str = "edit", fps: Fraction | None = None):
        """akcommon.editorial.editxml.Edit of the job edit (`which="edit"`) or the offline's
        edit (`"offline"`); `fps` = the rate used when the file does not state one (EDL)."""
        from akcommon.editorial.editxml import read_edit
        path = self.edit if which == "edit" else (self.offline or {}).get("edit")
        if not path:
            raise InputError(f"no {which} edit given")
        return read_edit(path, fps)

    def cuts(self, timeline, which: str = "edit") -> list[int]:
        """Cut points of the edit as FILE frames of the file being checked: sorted frames f
        where a cut lies between f-1 and f (every event's record in and out, all tracks),
        inside 1..file_frames-1. Placement: an EDL by record timecode (file frame = record TC -
        the file's start TC, when the file has a timecode source); otherwise the edit's first
        frame = the program start (D7), else file frame 0. InputError when the edit's rate is
        not the file's. UNVERIFIED on real exports (akcommon editxml: one Premiere xmeml)."""
        edit = self.read_edit(which, timeline.fps)
        if Fraction(edit.fps) != Fraction(timeline.fps):
            raise InputError(f"{which} edit rate {edit.fps} differs from the file's {timeline.fps}")
        if edit.format == "edl" and timeline.tc_source != "none":
            off = edit.record_start - timeline.start_frame
        else:
            off = timeline.program_start or 0
        n = timeline.file_frames
        pts = {e.rec_in + off for e in edit.events} | {e.rec_out + off for e in edit.events}
        return sorted(f for f in pts if 0 < f and (n is None or f < n))
