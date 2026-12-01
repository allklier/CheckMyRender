"""`inputs.coverage` (D38 addendum, user decision 2026-11-30): which render PICTURE frames have a
paired frame in each job input (every matte, every source plate, the offline), after the input's frame offset.

One INFO finding per input and run (not per check: every check that uses an input shares
this line), e.g.
    matte comp_matte_v01.######.exr: 151 of 151 picture frames (offset +1)
    matte comp_matte_v01.######.exr: frames 1001-1120 of 1001-1151 (offset +1); 1121-1151
        without a matte frame
    offline: 135 of 151 picture frames (offset +8); 1001-1008, 1144-1151 not in the offline
Never WARN/FAIL for partial coverage (mattes legitimately cover part of a shot; a short render
is timing.frame_count's job); frames without a pair are always named as compact ranges.
Picture frames = the program range of the head/tail layout (D7), as render frame numbers (an
EXR sequence's numbers; a movie's file frame indices). Pairing as the checks pair: mattes by
`MatteInput.pair` (number - offset), sources (D41) the same way; the offline by number - offset (offline.colour itself
places shots by picture; the line states what the configured offset covers). Core check: no
analysis tier needed (sequence scans, ffprobe for a movie offline)."""
from __future__ import annotations

from ..engine import Skip, register, Check
from ..model import Severity
from ..schemas import check_params


def ranges(numbers: list[int]) -> str:
    """[1001, 1002, 1003, 1010] -> '1001-1003, 1010'."""
    out, run = [], []
    for n in sorted(numbers):
        if run and n == run[-1] + 1:
            run.append(n)
            continue
        if run:
            out.append(run)
        run = [n]
    if run:
        out.append(run)
    return ", ".join(f"{r[0]}-{r[-1]}" if len(r) > 1 else str(r[0]) for r in out)


def describe(what: str, picture: list[int], paired: list[int], offset, missing_word: str) -> str:
    off = f"offset {offset:+d}" if offset is not None else "offset not given: 0"
    missing = [n for n in picture if n not in set(paired)]
    if not missing:
        return f"{what}: {len(paired)} of {len(picture)} picture frames ({off})"
    head = f"{what}: {len(paired)} of {len(picture)} picture frames ({off})" if not paired or \
        len(paired) != paired[-1] - paired[0] + 1 else \
        f"{what}: frames {paired[0]}-{paired[-1]} of {picture[0]}-{picture[-1]} ({off})"
    return f"{head}; {ranges(missing)} {missing_word}"


@register
class InputsCoverage(Check):
    id = "inputs.coverage"
    media_kinds = ("file", "sequence")
    qualities = ("fast", "high")
    default_severity = "info"
    params_schema = check_params()

    def evaluate(self, ctx, candidates):
        inputs = ctx.inputs
        if inputs is None or not (inputs.has("mattes") or inputs.has("offline")
                                  or inputs.has("sources")):
            raise Skip("no job inputs (mattes, offline, sources) to cover")
        tl = ctx.timeline
        a = tl.program_start or 0
        b = tl.program_end if tl.program_end is not None else (tl.file_frames or 0) - 1
        seq = ctx.media.sequence if ctx.media.kind == "sequence" else None
        base = seq.first if seq is not None else 0
        idx = list(range(a, b + 1))
        picture = [base + i for i in idx]
        out = []
        for m in inputs.mattes:
            mseq = m.sequence()
            paired = [base + i for i in idx if m.pair(ctx.media, i, mseq) is not None]
            msg = describe(f"matte {m.pattern}", picture, paired, m.offset, "without a matte frame")
            out.append(self._f(ctx, msg, a, b, {"input": "matte", "pattern": m.pattern,
                                                "offset": m.offset, "picture": len(picture),
                                                "paired": len(paired)}))
        for s in inputs.sources:          # D41: source plates, paired like mattes
            sseq = s.sequence()
            paired = [base + i for i in idx if s.pair(ctx.media, i, sseq) is not None]
            msg = describe(f"source {s.name}", picture, paired, s.offset, "without a source frame")
            out.append(self._f(ctx, msg, a, b, {"input": "source", "file": s.name,
                                                "offset": s.offset, "picture": len(picture),
                                                "paired": len(paired)}))
        off = inputs.offline
        if off:
            have = self._offline_numbers(ctx, off)
            k = off.get("offset") or 0
            paired = [n for n in picture if (n - k) in have]
            msg = describe("offline", picture, paired, off.get("offset"), "not in the offline")
            out.append(self._f(ctx, msg, a, b, {"input": "offline", "offset": off.get("offset"),
                                                "picture": len(picture), "paired": len(paired)}))
        return out

    def _f(self, ctx, msg, a, b, ev):
        return ctx.finding(msg, Severity.INFO, frame_start=a, frame_end=b,
                           evidence=[{"kind": "coverage", **ev}])

    @staticmethod
    def _offline_numbers(ctx, off) -> set[int]:
        """Frame numbers the offline has: an image sequence's numbers; a movie's file frame
        indices 0..N-1 (N from ffprobe through cmr's own probe + timeline)."""
        if off.get("sequence"):
            from ..sequence import IMAGE_EXTS, open_sequence
            return set(open_sequence(off["file"], read_headers=False, exts=IMAGE_EXTS).frames)
        from pathlib import Path
        from ..engine import build_timeline
        from ..media import probe
        n = build_timeline(probe(Path(off["file"]), ctx.ffprobe_bin), {}).file_frames or 0
        return set(range(n))
