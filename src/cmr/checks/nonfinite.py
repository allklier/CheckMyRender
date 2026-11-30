"""`image.nonfinite`: NaN / infinite pixel values in an EXR sequence (analysis tier, D39).

The tier's built-in check (also its plumbing test): float renders can carry NaN or Inf from a
division or a bad comp node; they look black or white in some viewers and break grading.
Reads every frame (quality high) or every 5th (fast) through OpenImageIO, all channels as
stored. One finding per run of consecutive affected frames, with the worst frame's pixel
count. Off in the stock profiles: enable it per job (`image.nonfinite: {}`). SKIPPED when the
analysis tier (numpy, OpenImageIO) is not installed."""
from __future__ import annotations

from ..analysis import AnalysisCheck
from ..engine import register
from ..model import Candidate
from ..schemas import check_params


@register
class NonFinite(AnalysisCheck):
    id = "image.nonfinite"
    media_kinds = ("sequence",)
    qualities = ("fast", "high")
    params_schema = check_params()

    def analyse(self, ctx, frames):
        import numpy as np
        chans = getattr(frames, "all_channels", None) or frames.channels
        hits = {}
        for i, arr in frames.iter(step=frames.step(ctx), channels=chans):
            bad = ~np.isfinite(arr)
            if bad.any():
                hits[i] = (int(bad.any(axis=-1).sum()),
                           [c for k, c in enumerate(chans) if bad[..., k].any()])
        out, run = [], []
        for i in sorted(hits):
            if run and i - run[-1] > frames.step(ctx):
                out.append(run)
                run = []
            run.append(i)
        if run:
            out.append(run)
        return [Candidate(self.id, 0, r[0], r[-1], float(max(hits[i][0] for i in r)),
                          [{"kind": "nonfinite", "frames_hit": len(r),
                            "max_pixels": max(hits[i][0] for i in r),
                            "channels": sorted({c for i in r for c in hits[i][1]})}])
                for r in out]

    def evaluate(self, ctx, candidates):
        return [ctx.finding(f"NaN/Inf pixel values on {c.evidence[0]['frames_hit']} frame(s), up "
                            f"to {c.evidence[0]['max_pixels']} pixel(s) per frame, channel(s) "
                            f"{', '.join(c.evidence[0]['channels'])}", frame_start=c.frame_start,
                            frame_end=c.frame_end, stream=0, candidate=c,
                            evidence=c.evidence) for c in candidates]
