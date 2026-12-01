"""`source.colour` (D41): was each source plate brought into the render in the right colour space?

Per sampled render frame every source plate (job `inputs.sources`, paired by frame number minus
its offset) is converted from its declared colour space to linear light in the render's working
primaries; per tile the source that explains the render's structure owns the tile (split screens:
each plate owns its part; comp elements and CG no plate explains are owned by nobody and left
out); on each plate's part ONE global colour relationship is fitted over all sampled frames
(robust 3x4). Same pipeline = near identity. Reported per source: exposure, balance, a 3x3
deviation, the colour change beyond exposure, the share of the frame it explains. A relationship
that matches a known gamut confusion (the source read as another space, used without
conversion, converted twice) or a transfer mix-up (log as linear) is named and WARNs; a large
unnamed shift WARNs; a moderate one is INFO (a comp may grade a plate). Numbers only (D34).
Analysis tier (numpy, OpenCV; torch + akcommon only when a plate needs aligning); off in the
stock profiles. Detail: source/CLAUDE.md.
"""
from __future__ import annotations

from ...analysis import AnalysisCheck, FrameMissing
from ...config import ConfigError
from ...engine import register
from ...model import Candidate, Severity
from ...schemas import check_params
from ... import log

LOG = log.get("check.source.colour")
_num = {"type": "number", "exclusiveMinimum": 0}
_sev = {"type": "string", "pattern": "^(?i:pass|info|warn|fail)$"}
FRAMES = {"high": 8, "fast": 3}
DEFAULTS = {"analysis_width": 640, "min_share": 0.005, "name_ratio": 0.6, "name_max_de": 2.0,
            # limits calibrated on the surrogate (source/CLAUDE.md "Validation")
            "warn_stops": 1.0, "warn_balance_pct": 15.0, "warn_de": 8.0,
            "info_stops": 0.1, "info_balance_pct": 2.0, "info_de": 1.0,
            "min_base_share": 0.40}
MAX_ALIGN_SCALE = 0.1      # a plate may be scaled by at most +-10 % ...
MAX_ALIGN_SHIFT = 0.1      # ... and moved by at most 10 % of the width ("small transforms")


def spaces(ctx):
    """(work Space, work source, [Space per source]); ConfigError for an unknown name."""
    from ..offline import colourspace as cs
    from ..offline.check import final_space_name
    name, src = final_space_name(ctx)
    try:
        work = cs.parse(name)
        out = [cs.parse(s.colour) if s.colour else work for s in ctx.inputs.sources]
    except cs.ColourSpaceError as e:
        raise ConfigError(f"source.colour: {e}") from None
    return work, src, out


def sample_indices(ctx, frames, n) -> list[int]:
    """n render file indices evenly over the program range (slate etc. left out)."""
    tl = ctx.timeline
    a = tl.program_start if tl.program_start is not None else 0
    b = tl.program_end if tl.program_end is not None else frames.count - 1
    avail = [i for i in frames.available if a <= i <= b] or list(frames.available)
    if not avail:
        return []
    return sorted({avail[round(k * (len(avail) - 1) / max(1, n - 1))] for k in range(min(n, len(avail)))})


def _resize(arr, shape):
    import cv2
    h, w = shape
    if arr.shape[:2] == (h, w):
        return arr
    return cv2.resize(arr, (w, h), interpolation=cv2.INTER_AREA)


def _plausible(A, w) -> bool:
    import numpy as np
    if A is None or not np.isfinite(A).all():
        return False
    sv = np.linalg.svd(A[:, :2], compute_uv=False)
    return bool(abs(sv[0] - 1) <= MAX_ALIGN_SCALE and abs(sv[1] - 1) <= MAX_ALIGN_SCALE
                and np.abs(A[:, 2]).max() <= MAX_ALIGN_SHIFT * w)


def align_source(render_lin, source_lin) -> tuple[list | None, dict]:
    """akcommon align_frames (source -> render) on tone-mapped views; (affines [K] 2x3 or None,
    info). Used only when a plate explains (almost) nothing at identity framing."""
    import numpy as np
    from ..offline import colourspace as cs
    from akcommon.editorial.align.shot import align_frames
    try:
        import torch
        torch.set_num_threads(1)          # see offline/pipeline.py: torch 2.8 assert with threads
    except ImportError:
        return None, {"aligned": False, "reason": "torch not installed"}
    src = np.stack([np.clip(cs.tone(s), 0, 1).astype(np.float32) for s in source_lin])
    rec = np.stack([np.clip(cs.tone(r), 0, 1).astype(np.float32) for r in render_lin])
    al = align_frames(src, rec, device="cpu")
    if al.failed:
        return None, {"aligned": False, "reason": "not aligned"}
    A = [al.affine_px[k] for k in range(len(src))]
    w = rec.shape[2]
    if not all(_plausible(a, w) for a in A):
        return None, {"aligned": False, "reason": "alignment is not a small transform"}
    med = np.median(np.stack(A), axis=0)
    return A, {"aligned": True, "affine_px": np.round(med, 4).tolist(),
               "scale": round(float(np.sqrt(abs(np.linalg.det(med[:, :2])))), 4),
               "shift_px": [round(float(med[0, 2]), 2), round(float(med[1, 2]), 2)]}


def run(ctx, frames, p) -> dict:
    import cv2
    import numpy as np
    from . import colour as C
    work, work_from, decl = spaces(ctx)
    srcs = ctx.inputs.sources
    width = p.get("analysis_width", DEFAULTS["analysis_width"])
    idx = sample_indices(ctx, frames, p.get("frames", FRAMES[ctx.quality]))
    seqs = [s.sequence() for s in srcs]
    readers = [s.frames() for s in srcs]
    R, S, used = [], [[] for _ in srcs], []
    for i in idx:
        try:
            r = C.render_to_work(frames.read(i, width=width)[..., :3], work)
        except FrameMissing:
            continue
        row = []
        for k, (s, sq, rd) in enumerate(zip(srcs, seqs, readers)):
            j = s.pair(ctx.media, i, sq)
            if j is None:
                row.append(None)
                continue
            try:
                arr = rd.read(j, width=width)[..., :3]
            except FrameMissing:
                row.append(None)
                continue
            row.append(_resize(C.source_to_work(arr, decl[k], work), r.shape[:2]))
        R.append(r)
        for k in range(len(srcs)):
            S[k].append(row[k])
        used.append(i)
    out = {"work": work.name, "work_from": work_from, "frames": used,
           "first": ctx.media.sequence.first if ctx.media.kind == "sequence" else 0,
           "sources": [{"file": s.name, "colour": decl[k].name, "declared": bool(s.colour),
                        "offset": s.offset, "alignment": {"aligned": False, "identity": True}}
                       for k, s in enumerate(srcs)]}
    if not used:
        out["reason"] = "no render frame could be read"
        return out
    tile = C.TILE
    kw = dict(max_unexplained=p.get("own_max_unexplained", C.OWN_MAX_UNEXPLAINED),
              ratio=p.get("own_ratio", C.OWN_RATIO))

    def own_all():
        maps = []
        for f, r in enumerate(R):
            rl = C.log_luma(r)
            sl = [None if S[k][f] is None else C.log_luma(S[k][f]) for k in range(len(srcs))]
            maps.append(C.ownership(rl, sl, tile, **kw))
        return maps
    maps = own_all()
    shares = lambda maps: [float(np.mean([np.mean(m["owner"] == k) for m in maps])) for k in range(len(srcs))]
    sh = shares(maps)
    min_share = p.get("min_share", DEFAULTS["min_share"])
    realigned = False
    for k in range(len(srcs)):
        if sh[k] >= min_share:
            continue
        have = [f for f in range(len(R)) if S[k][f] is not None]
        if len(have) < 1:
            continue
        try:
            A, info = align_source([R[f] for f in have], [S[k][f] for f in have])
        except Exception as e:          # alignment is a fallback: never take the check down
            LOG.warning("source %d: alignment failed: %s", k + 1, e)
            A, info = None, {"aligned": False, "reason": f"alignment failed: {type(e).__name__}"}
        out["sources"][k]["alignment"] = {**info, "identity": False}
        if A:
            h, w = R[0].shape[:2]
            for a, f in zip(A, have):
                S[k][f] = cv2.warpAffine(S[k][f], np.asarray(a, np.float32), (w, h),
                                         flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT,
                                         borderValue=(-1.0, -1.0, -1.0))
            realigned = True
    if realigned:
        maps = own_all()
        sh = shares(maps)
    unexplained = float(np.mean([np.mean(m["owner"] < 0) for m in maps]))
    out["unexplained_share"] = round(unexplained, 4)
    rng = np.random.default_rng(0)
    limits = {k: p.get(k, DEFAULTS[k]) for k in ("warn_stops", "warn_balance_pct", "warn_de",
                                                 "info_stops", "info_balance_pct", "info_de")}
    out["limits"] = limits
    for k in range(len(srcs)):
        ev = out["sources"][k]
        ev["share"] = round(sh[k], 4)
        ev["frames_paired"] = sum(1 for x in S[k] if x is not None)
        if ev["frames_paired"] == 0:
            ev["skip"] = "no source frame pairs with the sampled render frames (offset, frame range?)"
            continue
        fs, os_ = [], []
        for f, m in enumerate(maps):
            if S[k][f] is None:
                continue
            px = C.owner_pixels(m["owner"], R[f].shape[:2], tile) == k
            a, b = C.samples(R[f], S[k][f], px, rng)
            fs.append(a)
            os_.append(b)
        n = sum(len(x) for x in fs)
        ev["samples"] = n
        if sh[k] < min_share or n < 500:
            ev["not_found"] = True
            continue
        rel = C.relationship(work, decl[k], np.concatenate(fs), np.concatenate(os_),
                             p.get("name_ratio", DEFAULTS["name_ratio"]),
                             p.get("name_max_de", DEFAULTS["name_max_de"]))
        ev["relationship"] = rel
        ev["verdict"], ev["why"] = C.verdict(rel, limits)
    return out


@register
class SourceColour(AnalysisCheck):
    id = "source.colour"
    default_severity = "warn"                # D41: plates to check, never FAIL by default
    requires_modules = ("numpy", "cv2")
    requires_inputs = ("sources",)
    qualities = ("fast", "high")
    params_schema = check_params(
        final_colour={"type": "string"}, frames={"type": "integer", "minimum": 1},
        analysis_width={"type": "integer", "minimum": 160},
        own_max_unexplained={"type": "number", "exclusiveMinimum": 0, "maximum": 1},
        own_ratio={"type": "number", "exclusiveMinimum": 0, "maximum": 1},
        min_share={"type": "number", "minimum": 0, "maximum": 1},
        name_ratio=_num, name_max_de=_num, warn_stops=_num, warn_balance_pct=_num, warn_de=_num,
        info_stops=_num, info_balance_pct=_num, info_de=_num,
        min_base_share={"type": "number", "minimum": 0, "maximum": 1},
        moderate_severity=_sev, not_found_severity=_sev, split_not_found_severity=_sev)

    def taps(self, ctx):
        out = super().taps(ctx)               # SKIPPED without sources / modules
        spaces(ctx)                           # unknown colour space name = configuration error
        return out

    def analyse(self, ctx, frames):
        res = run(ctx, frames, ctx.params)
        self._last = res
        fr = res.get("frames") or [0]
        a, b = min(fr), max(fr)
        return [Candidate(self.id, 0, a, b, float(((e.get("relationship") or {}).get("colour_de")) or 0.0),
                          [{"kind": "source", "source": k + 1, **e}])
                for k, e in enumerate(res.get("sources", []))]

    def evaluate(self, ctx, candidates):
        from .colour import plain
        from ..offline.check import shot_type
        res = getattr(self, "_last", {})
        out = []
        p = ctx.params
        typ, how = shot_type(ctx)
        for c in candidates:
            e = c.evidence[0]
            who = f"source {e['source']} ({e['file']}, {e['colour']})"
            kw = dict(frame_start=c.frame_start, frame_end=c.frame_end, candidate=c,
                      evidence=c.evidence)
            if e.get("skip"):
                out.append(ctx.finding(f"{who}: not judged: {e['skip']}", Severity.SKIPPED, **kw))
                continue
            if e.get("not_found"):
                if typ == "plain":
                    sev = p.get("not_found_severity", "warn")
                    why = "not the plate in this render, a wrong frame offset or a strong reposition?"
                else:   # split screens / comps legitimately refocus, regrade or move a region
                    sev = p.get("split_not_found_severity", "info")
                    why = (f"expected in a {typ.replace('_', ' ')} when the plate's region was "
                           f"refocused, regraded or transformed in the comp ({how}); its colour "
                           f"is not judged")
                out.append(ctx.finding(
                    f"{who}: explains only {e['share'] * 100:.1f} % of the render ({e['samples']} "
                    f"samples): {why}", Severity.parse(sev), **kw))
                continue
            rel = e["relationship"]
            share = f"explains {e['share'] * 100:.0f} % of the frame"
            nums = plain(rel)
            v = e["verdict"]
            if v == "named":
                n = rel["named"] or rel["transfer"]["named"]
                alt = f" (or: {rel['named']['or_label']})" if rel["named"] and rel["named"].get("or_label") else ""
                out.append(ctx.finding(
                    f"{who}: render vs source matches a colour-space confusion: {n['label']}{alt}"
                    f" (residual {n['error']:.1f} DE); {nums}; {share}", **kw))
            elif v == "large":
                out.append(ctx.finding(
                    f"{who}: large global colour change render vs source: {'; '.join(e['why'])} "
                    f"(no known confusion matches); {nums}; {share}", **kw))
            elif v == "moderate":
                out.append(ctx.finding(
                    f"{who}: moderate global colour change render vs source (a grade?): "
                    f"{'; '.join(e['why'])}; {nums}; {share}",
                    Severity.parse(p.get("moderate_severity", "info")), **kw))
            else:
                out.append(ctx.finding(f"{who}: render matches the source ({nums}); {share}",
                                       Severity.PASS, **kw))
        base = self._base(ctx, candidates, p)
        if base:
            out.append(base)
        if candidates and "unexplained_share" in res:
            out.append(ctx.finding(
                f"{len(candidates)} source plate(s) on {len(res['frames'])} frame(s); "
                f"{res['unexplained_share'] * 100:.0f} % of the frame explained by no plate (comp "
                f"elements, CG, seams: left out)", Severity.PASS,
                evidence=[{"kind": "summary", **{k: v for k, v in res.items() if k != "sources"}}]))
        return out

    def _base(self, ctx, candidates, p):
        """D41 addendum (user rule): on a shot with two or more plates the background (base)
        plate (`role: base`, else the first entry) must explain at least `min_base_share` of
        the frame (owned tiles over the whole picture of the sampled frames, slate excluded);
        less suggests the render does not match its plates."""
        if len(candidates) < 2:
            return None
        k = ctx.inputs.base_index()
        e = candidates[k].evidence[0]
        if e.get("skip"):
            return None
        lim = p.get("min_base_share", DEFAULTS["min_base_share"])
        share = e.get("share") or 0.0
        ev = [{"kind": "base", "source": k + 1, "file": e["file"], "share": share,
               "min_base_share": lim,
               "role": "set" if ctx.inputs.sources[k].role == "base" else "first entry"}]
        kw = dict(frame_start=candidates[k].frame_start, frame_end=candidates[k].frame_end,
                  evidence=ev)
        if share < lim:
            return ctx.finding(
                f"background plate (source {k + 1}, {e['file']}) explains only {share * 100:.0f} % "
                f"of the frame (expected >= {lim * 100:.0f} %): the render may not match its "
                f"plates", **kw)
        return ctx.finding(f"background plate (source {k + 1}, {e['file']}) explains "
                           f"{share * 100:.0f} % of the frame (>= {lim * 100:.0f} %)",
                           Severity.PASS, **kw)
