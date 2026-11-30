"""'Does it decode': stderr of the single pass (-v error) + decoded vs. probed frame count.
ffmpeg's decoder messages carry no frame number, so findings are file-level
(no timecode) unless the frame count is short, which is located at the first
missing frame."""
from __future__ import annotations

from ..engine import Check, register
from ..schemas import check_params


@register
class DecodeErrors(Check):
    id = "decode.errors"
    params_schema = check_params(max_lines={"type": "integer", "minimum": 0})
    needs = frozenset({"probe", "decode"})
    media_kinds = ("file", "sequence")   # D5: also image sequences

    def evaluate(self, ctx, candidates):
        pi, tl, out = ctx.passinfo, ctx.timeline, []
        if pi is None or not pi.ran:
            msg = "; ".join(pi.stderr) if pi else "single pass did not run"
            return [ctx.finding(f"file was not decoded: {msg}")]
        max_lines = int(ctx.params.get("max_lines", 20))
        if pi.returncode != 0 or pi.stderr:
            out.append(ctx.finding(
                f"{len(pi.stderr)} decoder error line(s), ffmpeg exit {pi.returncode} "
                "(ffmpeg does not report the frame)", evidence=[{"stderr": pi.stderr[:max_lines]}]))
        seq = getattr(ctx.media, "sequence", None)
        if seq is not None:    # D5: the frames that exist (gaps are sequence.frames' finding)
            if pi.decoded_frames != len(seq.frames):
                out.append(ctx.finding(f"decoded {pi.decoded_frames or 0} frames of "
                                       f"{len(seq.frames)} in the sequence",
                                       expected=len(seq.frames), actual=pi.decoded_frames or 0))
        elif tl.file_frames is not None and pi.decoded_frames != tl.file_frames:
            n = pi.decoded_frames or 0
            first = min(n, tl.file_frames - 1)
            out.append(ctx.finding(f"decoded {n} frames, container says {tl.file_frames}",
                                   expected=tl.file_frames, actual=n,
                                   frame_start=first, frame_end=tl.file_frames - 1))
        return out
