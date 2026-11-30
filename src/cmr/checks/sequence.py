"""Image sequence integrity (D5): `sequence.frames` (missing frames, duplicate frame numbers,
mixed padding) and `sequence.headers` (unreadable EXR headers, header fields that differ from
the first frame, timecode attribute continuity). Sequence-only checks: a movie run leaves them
out (engine, Check.media_kinds). Pure Python on the data cmr.sequence collected at probe time.

Frame ranges are FILE frame indices (frame number - first number, D6); messages and evidence
also carry the sequence frame numbers, which are what a compositor sees."""
from __future__ import annotations

from ..engine import Check, register
from ..model import Severity
from ..schemas import SEV_PARAM, check_params
from ..timecode import TimecodeError, tc_to_frames


@register
class SequenceFrames(Check):
    id = "sequence.frames"
    media_kinds = ("sequence",)
    params_schema = check_params(naming_severity=SEV_PARAM)

    def evaluate(self, ctx, candidates):
        seq, out = ctx.media.sequence, []
        for a, b in seq.runs(seq.missing):
            out.append(ctx.finding(
                f"missing frame{'s' if b > a else ''} {a}" + (f"-{b} ({b - a + 1})" if b > a else ""),
                frame_start=a - seq.first, frame_end=b - seq.first, stream=0,
                evidence=[{"kind": "missing", "frame_numbers": [a, b], "count": b - a + 1}]))
        naming = Severity.parse(ctx.params.get("naming_severity", "warn"))
        for n, names in sorted(seq.duplicates.items()):
            out.append(ctx.finding(
                f"frame {n} exists {len(names)} times: {', '.join(names)}", naming,
                frame_start=n - seq.first, frame_end=n - seq.first, stream=0,
                evidence=[{"kind": "duplicate", "frame_numbers": [n, n], "names": names}]))
        if seq.odd_names:
            out.append(ctx.finding(
                f"mixed frame-number padding: {len(seq.odd_names)} name(s) differ from the "
                f"rest, e.g. {', '.join(seq.odd_names[:3])}", naming,
                evidence=[{"kind": "padding", "names": seq.odd_names[:50]}]))
        return out


@register
class SequenceHeaders(Check):
    id = "sequence.headers"
    media_kinds = ("sequence",)
    params_schema = check_params(timecode={"type": "boolean"})

    def evaluate(self, ctx, candidates):
        seq, out = ctx.media.sequence, []
        for n, err in sorted(seq.unreadable.items()):
            out.append(ctx.finding(f"frame {n}: header not readable: {err}",
                                   frame_start=n - seq.first, frame_end=n - seq.first, stream=0,
                                   evidence=[{"kind": "unreadable", "frame_numbers": [n, n]}]))
        for iss in seq.header_issues():
            for a, b in seq.runs(iss["frames"]):
                out.append(ctx.finding(
                    f"{iss['key']} differs from frame {seq.first} on frame(s) {a}"
                    + (f"-{b}" if b > a else "") + f": {iss['actual']} (first frame: {iss['expected']})",
                    frame_start=a - seq.first, frame_end=b - seq.first, stream=0,
                    expected=iss["expected"], actual=iss["actual"],
                    evidence=[{"kind": iss["key"], "frame_numbers": [a, b]}]))
        if ctx.params.get("timecode", True):
            out += self._timecode(ctx, seq)
        return out

    @staticmethod
    def _timecode(ctx, seq):
        """Every frame's timeCode attribute = the first frame's + its offset (only when the
        first frame has one); frames without the attribute are not judged."""
        tl = ctx.timeline
        first = (seq.headers.get(seq.first) or {}).get("timecode")
        if not first:
            return []
        bad = []
        try:
            t0 = tc_to_frames(first, tl.fps, tl.drop)
            for n in seq.frames:
                tc = (seq.headers.get(n) or {}).get("timecode")
                if tc and tc_to_frames(tc, tl.fps, tl.drop) != t0 + (n - seq.first):
                    bad.append(n)
        except TimecodeError as e:
            return [ctx.finding(f"timecode attribute not usable: {e}", Severity.WARN)]
        return [ctx.finding(f"timeCode attribute does not follow the frame numbers on frame(s) "
                            f"{a}" + (f"-{b}" if b > a else ""), frame_start=a - seq.first,
                            frame_end=b - seq.first, stream=0,
                            evidence=[{"kind": "timecode", "frame_numbers": [a, b]}])
                for a, b in seq.runs(bad)]
