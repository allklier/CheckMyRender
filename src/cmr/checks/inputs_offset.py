"""`inputs.matte_offset` (D38 addendum): is each job matte paired with the right render frame?

A matte's frame offset (`inputs.mattes[N].offset`, render frame = matte frame + offset) is
easy to get wrong: a slate inserted after the comp shifts the render numbering by one, handles
by more. This check measures the offset from the pictures (numbers only, D34): on a few render
frames of the program, the matte's edges (gradient magnitude of the alpha) are correlated with
the render's edges (gradient magnitude of log2 luminance) for every candidate offset in
configured +-`search`; the offset with the highest mean correlation wins when it beats the
runner-up by `min_margin` (relative). Mattes of a static element (no motion: every offset
scores the same) cannot be measured and say so.

Findings per matte: configured and measured agree -> PASS with the scores; configured but the
pictures show another offset -> `mismatch_severity` (WARN); not configured -> INFO with the
measured value (pairing then uses 0); not measurable -> INFO. Analysis tier (numpy,
OpenImageIO); off in the stock profiles (enable it in a job profile next to comp.*).
Cost: `frames` render reads + up to frames x (2 search + 1) matte reads (channel only), both
reduced to `width` px; measured in src/cmr/checks/comp/CLAUDE.md ("Matte offsets")."""
from __future__ import annotations

from ..analysis import AnalysisCheck, FrameMissing
from ..engine import register
from ..model import Candidate, Severity
from ..schemas import check_params

DEFAULTS = {"search": 3, "frames": {"high": 6, "fast": 3}, "width": 512, "min_margin": 0.05}
LUMA = (0.2126, 0.7152, 0.0722)      # weights only for an edge map (exact primaries do not matter)


def edges_log_luma(rgb):
    """Gradient magnitude of log2 luminance (exposure-invariant edge strength); float32 [h, w]."""
    import numpy as np
    y = np.nan_to_num(rgb[..., :3]) @ np.array(LUMA, np.float32) if rgb.shape[-1] >= 3 \
        else np.nan_to_num(rgb[..., 0])
    return _grad(np.log2(np.maximum(y, 1e-4)))


def edges_alpha(a):
    import numpy as np
    return _grad(np.clip(np.nan_to_num(a), 0.0, 1.0))


def _grad(x):
    import numpy as np
    gx = np.zeros_like(x)
    gy = np.zeros_like(x)
    gx[:, 1:-1] = x[:, 2:] - x[:, :-2]
    gy[1:-1, :] = x[2:, :] - x[:-2, :]
    return np.sqrt(gx * gx + gy * gy).astype(np.float32)


def similarity(e, g) -> float | None:
    """Cosine similarity of two edge maps; None when the matte has no edge here."""
    import numpy as np
    ee, gg = float((e * e).sum()), float((g * g).sum())
    if ee < 1e-6 or gg < 1e-6:
        return None
    return float((e * g).sum() / np.sqrt(ee * gg))


def measure(frames, final_numbers, matte, mseq, msrc, samples, search, width, min_margin):
    """-> {centre, scores {offset: mean similarity}, frames [render numbers used], best,
    runner_up, margin, measured (offset or None), reason}. `final_numbers(i)` = render frame
    number of file frame i as MatteInput.pair counts it (EXR: first + i; movie: matte first + i)."""
    import numpy as np
    centre = matte.offset or 0
    cands = list(range(centre - search, centre + search + 1))
    cache = {}

    def alpha_edges(num):
        if num not in cache:
            k = num - mseq.first
            cache[num] = None if num not in mseq.names else \
                edges_alpha(msrc.read(k, channels=(matte.channel,), width=width)[..., 0])
        return cache[num]

    per = {d: [] for d in cands}
    used = []
    for i in samples:
        try:
            g = edges_log_luma(frames.read(i, width=width))
        except FrameMissing:
            continue
        r = final_numbers(i)
        es = {d: alpha_edges(r - d) for d in cands}
        if any(e is None or e.shape != g.shape for e in es.values()):
            continue                 # every candidate needs its matte frame: compare like with like
        sims = {d: similarity(e, g) for d, e in es.items()}
        if any(v is None for v in sims.values()):
            continue
        used.append(r)
        for d, v in sims.items():
            per[d].append(v)
    out = {"centre": centre, "search": search, "frames": used, "scores": {}, "measured": None}
    if not used:
        out["reason"] = ("no render frame with a matte edge for every candidate offset (or the "
                         "matte's raster differs from the render's)")
        return out
    scores = {d: float(np.mean(v)) for d, v in per.items()}
    out["scores"] = {str(d): round(v, 4) for d, v in scores.items()}
    order = sorted(scores, key=scores.get, reverse=True)
    best, second = order[0], order[1]
    margin = (scores[best] - scores[second]) / max(scores[best], 1e-9)
    out.update(best=best, runner_up=second, margin=round(margin, 4))
    if margin < min_margin:
        out["reason"] = (f"no clear best offset (margin {margin:.3f} < {min_margin}): the matte "
                         f"barely moves over the frames sampled")
    elif best in (cands[0], cands[-1]):
        out["reason"] = f"best offset {best:+d} lies on the edge of the search range"
    else:
        out["measured"] = best
    return out


@register
class MatteOffset(AnalysisCheck):
    id = "inputs.matte_offset"
    requires_modules = ("numpy",)
    requires_inputs = ("mattes",)
    qualities = ("fast", "high")
    default_severity = "warn"
    params_schema = check_params(
        search={"type": "integer", "minimum": 1, "maximum": 50},
        frames={"type": "integer", "minimum": 1},
        width={"type": "integer", "minimum": 64},
        min_margin={"type": "number", "minimum": 0},
        mismatch_severity={"type": "string", "pattern": "^(?i:info|warn|fail)$"})

    def analyse(self, ctx, frames):
        p = ctx.params
        n = p.get("frames", DEFAULTS["frames"][ctx.quality])
        tl = ctx.timeline
        a = tl.program_start if tl.program_start is not None else 0
        b = tl.program_end if tl.program_end is not None else frames.count - 1
        avail = [i for i in frames.available if a <= i <= b] or list(frames.available)
        samples = [avail[round(k * (len(avail) - 1) / max(1, n - 1))] for k in range(min(n, len(avail)))]
        samples = sorted(set(samples))
        out = []
        for idx, m in enumerate(ctx.inputs.mattes):
            mseq = m.sequence()
            # render "numbers" as MatteInput.pair counts them: an EXR final its frame numbers,
            # a movie final file frame i = matte first + i at offset 0
            first = ctx.media.sequence.first if ctx.media.kind == "sequence" else mseq.first
            res = measure(frames, lambda i, f=first: f + i, m, mseq, m.frames(), samples,
                          p.get("search", DEFAULTS["search"]), p.get("width", DEFAULTS["width"]),
                          p.get("min_margin", DEFAULTS["min_margin"]))
            res.update(matte=idx, pattern=m.pattern, configured=m.offset)
            lo, hi = (min(samples), max(samples)) if samples else (0, 0)
            out.append(Candidate(self.id, 0, lo, hi, float(res.get("margin") or 0.0),
                                 [{"kind": "matte_offset", **res}]))
        return out

    def evaluate(self, ctx, candidates):
        out = []
        sign = lambda x: f"{x:+d}"
        for c in candidates:
            e = c.evidence[0]
            who = f"matte {e['matte'] + 1} ({e['pattern']})"
            cfg, got = e["configured"], e["measured"]
            kw = dict(frame_start=c.frame_start, frame_end=c.frame_end, stream=0, candidate=c,
                      evidence=c.evidence)
            if got is None:
                out.append(ctx.finding(f"{who}: frame offset not measurable: {e['reason']}",
                                       Severity.INFO, **kw))
            elif cfg is None:
                note = "" if got == 0 else f"; pairing uses 0: set inputs.mattes[{e['matte']}].offset: {got}"
                out.append(ctx.finding(
                    f"{who}: frame offset measured {sign(got)} (render frame = matte frame "
                    f"{sign(got)}; margin {e['margin']:.2f}){note}", Severity.INFO, **kw))
            elif got == cfg:
                out.append(ctx.finding(f"{who}: configured frame offset {sign(cfg)} confirmed by "
                                       f"the pictures (margin {e['margin']:.2f})", Severity.PASS, **kw))
            else:
                sev = ctx.params.get("mismatch_severity")
                out.append(ctx.finding(
                    f"{who}: configured frame offset {sign(cfg)} but the pictures show {sign(got)} "
                    f"(edge match {e['scores'][str(got)]:.3f} vs {e['scores'][str(cfg)]:.3f}); "
                    f"comp checks pair with the configured offset",
                    Severity.parse(sev) if sev else None, **kw))
        return out
