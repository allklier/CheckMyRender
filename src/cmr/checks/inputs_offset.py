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


def measure(frames, final_numbers, matte, mseq, msrc, samples, search, width, min_margin,
            edges=None):
    """-> {centre, scores {offset: mean similarity}, frames [render numbers used], best,
    runner_up, margin, measured (offset or None), reason}. `final_numbers(i)` = render frame
    number of file frame i as MatteInput.pair counts it (EXR: first + i; movie: matte first + i).
    `matte` = the input (its `offset` is the search centre); `edges(k)` = edge map of the
    input's file frame k (default: alpha edges of the matte's channel)."""
    import numpy as np
    centre = matte.offset or 0
    cands = list(range(centre - search, centre + search + 1))
    cache = {}
    if edges is None:
        def edges(k):
            return edges_alpha(msrc.read(k, channels=(matte.channel,), width=width)[..., 0])

    def alpha_edges(num):
        if num not in cache:
            cache[num] = None if num not in mseq.names else edges(num - mseq.first)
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


def covered(first, inp, seq, search):
    """ok(i) for _samples: render file frame i has an input frame for every candidate offset."""
    centre = inp.offset or 0
    return lambda i: all((first + i - d) in seq.names
                         for d in range(centre - search, centre + search + 1))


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

    frames_default = DEFAULTS["frames"]

    def _samples(self, ctx, frames, ok=None):
        """Evenly spaced program frames; with `ok`, only render file frames i for which ok(i)
        (every candidate input frame exists). Without that filter the program's first and last
        frames were always sampled, and on an input that covers exactly the program the +-search
        window runs off its ends there: every sample was dropped ("not measurable")."""
        n = ctx.params.get("frames", self.frames_default[ctx.quality])
        tl = ctx.timeline
        a = tl.program_start if tl.program_start is not None else 0
        b = tl.program_end if tl.program_end is not None else frames.count - 1
        avail = [i for i in frames.available if a <= i <= b] or list(frames.available)
        if ok is not None:
            avail = [i for i in avail if ok(i)] or avail
        samples = [avail[round(k * (len(avail) - 1) / max(1, n - 1))] for k in range(min(n, len(avail)))]
        return sorted(set(samples))

    def _who(self, e):
        return f"matte {e['matte'] + 1} ({e['pattern']})", f"inputs.mattes[{e['matte']}].offset", \
            "matte"

    def analyse(self, ctx, frames):
        p = ctx.params
        out = []
        for idx, m in enumerate(ctx.inputs.mattes):
            mseq = m.sequence()
            # render "numbers" as MatteInput.pair counts them: an EXR final its frame numbers,
            # a movie final file frame i = matte first + i at offset 0
            first = ctx.media.sequence.first if ctx.media.kind == "sequence" else mseq.first
            samples = self._samples(ctx, frames, covered(first, m, mseq,
                                                         p.get("search", DEFAULTS["search"])))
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
            who, key, kind = self._who(e)
            cfg, got = e["configured"], e["measured"]
            kw = dict(frame_start=c.frame_start, frame_end=c.frame_end, stream=0, candidate=c,
                      evidence=c.evidence)
            if got is None:
                out.append(ctx.finding(f"{who}: frame offset not measurable: {e['reason']}",
                                       Severity.INFO, **kw))
            elif cfg is None:
                note = "" if got == 0 else f"; pairing uses 0: set {key}: {got}"
                out.append(ctx.finding(
                    f"{who}: frame offset measured {sign(got)} (render frame = {kind} frame "
                    f"{sign(got)}; margin {e['margin']:.2f}){note}", Severity.INFO, **kw))
            elif got == cfg:
                out.append(ctx.finding(f"{who}: configured frame offset {sign(cfg)} confirmed by "
                                       f"the pictures (margin {e['margin']:.2f})", Severity.PASS, **kw))
            else:
                sev = ctx.params.get("mismatch_severity")
                out.append(ctx.finding(
                    f"{who}: configured frame offset {sign(cfg)} but the pictures show {sign(got)} "
                    f"({'misfit' if kind == 'source' else 'edge match'} {e['scores'][str(got)]:.3f} "
                    f"vs {e['scores'][str(cfg)]:.3f}); "
                    f"{'comp checks pair' if kind == 'matte' else 'source.colour pairs'} with "
                    f"the configured offset",
                    Severity.parse(sev) if sev else None, **kw))
        return out


PLATE_QUANTILE = 25      # percentile of the per-tile misfit (the best-matching quarter of tiles)


def measure_plate(frames, final_numbers, plate, seq, read_ll, samples, search, width, min_margin):
    """measure() for a source plate (D41): per candidate offset the 25th percentile over tiles
    of the plate's misfit to the render (1 - R^2 of a per-tile log-luminance fit, source/colour
    .tile_misfit: exposure- and colour-change-invariant inside a tile); per offset the mean over
    the frames; the LOWEST wins when it is below the runner-up by `min_margin` (relative to the
    runner-up). A split screen measures too: the plate's part of the frame decides the
    quantile. Same result keys as measure(); `scores` are misfits (lower = better)."""
    import numpy as np
    from .source.colour import log_luma, tile_misfit
    centre = plate.offset or 0
    cands = list(range(centre - search, centre + search + 1))
    cache = {}

    def ll(num):
        if num not in cache:
            cache[num] = None if num not in seq.names else read_ll(num - seq.first)
        return cache[num]
    per = {d: [] for d in cands}
    used = []
    for i in samples:
        try:
            g = log_luma(frames.read(i, width=width)[..., :3])
        except FrameMissing:
            continue
        r = final_numbers(i)
        es = {d: ll(r - d) for d in cands}
        if any(e is None or e.shape != g.shape for e in es.values()):
            continue
        used.append(r)
        for d, e in es.items():
            per[d].append(float(np.percentile(tile_misfit(g, e)[0], PLATE_QUANTILE)))
    out = {"centre": centre, "search": search, "frames": used, "scores": {}, "measured": None,
           "score": "misfit (lower = better)"}
    if not used:
        out["reason"] = ("no render frame with a plate frame for every candidate offset (or the "
                         "plate's raster differs from the render's)")
        return out
    scores = {d: float(np.mean(v)) for d, v in per.items()}
    out["scores"] = {str(d): round(v, 5) for d, v in scores.items()}
    order = sorted(scores, key=scores.get)
    best, second = order[0], order[1]
    margin = (scores[second] - scores[best]) / max(scores[second], 1e-9)
    out.update(best=best, runner_up=second, margin=round(margin, 4))
    if margin < min_margin:
        out["reason"] = (f"no clear best offset (margin {margin:.3f} < {min_margin}): the plate "
                         f"barely changes over the frames sampled")
    elif best in (cands[0], cands[-1]):
        out["reason"] = f"best offset {best:+d} lies on the edge of the search range"
    else:
        out["measured"] = best
    return out


@register
class SourceOffset(MatteOffset):
    """`inputs.source_offset` (D41): the offset of each source plate (`inputs.sources[N].offset`)
    measured like the mattes', with a plate score (measure_plate: per-tile log-luminance misfit,
    the plate decoded to linear light from its declared colour space). A split screen still
    measures (the plate's part of the frame decides); a plate without motion over +-search
    frames cannot be measured (INFO)."""
    id = "inputs.source_offset"
    requires_modules = ("numpy",)
    requires_inputs = ("sources",)
    # plates are RGB and usually full size (a 4K EXR read is ~0.3 s; each sample reads up to
    # 2 x search + 1 plate frames): fewer samples than for mattes
    frames_default = {"high": 4, "fast": 2}

    def taps(self, ctx):
        out = super().taps(ctx)
        for s in ctx.inputs.sources:          # unknown colour space name = configuration error
            _space(ctx, s)
        return out

    def analyse(self, ctx, frames):
        p = ctx.params
        width = p.get("width", DEFAULTS["width"])
        out = []
        for idx, s in enumerate(ctx.inputs.sources):
            sseq = s.sequence()
            ssrc = s.frames()
            space = _space(ctx, s)
            first = ctx.media.sequence.first if ctx.media.kind == "sequence" else sseq.first
            samples = self._samples(ctx, frames, covered(first, s, sseq,
                                                         p.get("search", DEFAULTS["search"])))

            def read_ll(k, ssrc=ssrc, space=space):
                from .source.colour import log_luma, to_linear
                return log_luma(to_linear(ssrc.read(k, width=width)[..., :3], space))
            res = measure_plate(frames, lambda i, f=first: f + i, s, sseq, read_ll, samples,
                                p.get("search", DEFAULTS["search"]), width,
                                p.get("min_margin", DEFAULTS["min_margin"]))
            res.update(source=idx, file=s.name, configured=s.offset)
            lo, hi = (min(samples), max(samples)) if samples else (0, 0)
            out.append(Candidate(self.id, 0, lo, hi, float(res.get("margin") or 0.0),
                                 [{"kind": "source_offset", **res}]))
        return out

    def _who(self, e):
        return f"source {e['source'] + 1} ({e['file']})", f"inputs.sources[{e['source']}].offset", \
            "source"


def _space(ctx, s):
    """The source's declared colour space (D41; default = the render's working space)."""
    from ..config import ConfigError
    from .offline import colourspace as cs
    from .offline.check import final_space_name
    name = s.colour or final_space_name(ctx)[0]
    try:
        return cs.parse(name)
    except cs.ColourSpaceError as e:
        raise ConfigError(f"inputs.sources: {e}") from None
