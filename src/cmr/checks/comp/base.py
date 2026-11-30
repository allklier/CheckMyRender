"""Shared plumbing of the `comp.*` checks (D37): params, transfer, optional job inputs (mattes,
edit cuts), frame loop, tracks, budget, red matte output, findings with bbox + raster.

A comp check subclasses CompCheck and implements `frame_regions(i, rgb_linear, alphas, state)`
-> [core.Region] (and `prepare`/`message` when it needs to). Everything else is here."""
from __future__ import annotations

from ...analysis import AnalysisCheck, missing_modules
from ...engine import ConfigError
from ...log import get as get_log
from ...model import Candidate
from ...schemas import check_params

TRANSFERS = ("auto", "linear", "bt1886", "srgb", "slog3")


def comp_params(**extra) -> dict:
    """Profile params common to every comp check (+ the check's own)."""
    return check_params(
        threshold={"type": "number", "minimum": 0},
        budget={"type": "integer", "minimum": 1},
        transfer={"enum": list(TRANSFERS)},
        use_mattes={"type": "boolean"},
        use_cuts={"type": "boolean"},
        matte_out={"type": "string", "minLength": 1},
        **extra)


class CompCheck(AnalysisCheck):
    media_kinds = ("file", "sequence")
    requires_modules = ("numpy", "cv2")
    qualities = ("fast", "high")
    default_severity = "warn"          # D37: "check", never FAIL unless a profile says so
    kind = ""                          # evidence kind
    defaults: dict = {}                # threshold, budget, check-specific params
    link_pad = 24                      # px: region boxes this close in adjacent frames = one track
    what = ""                          # message noun, e.g. "dark fringe"
    temporal = False                   # needs the previous and next frame (run_frames)

    # --- parameters / context ------------------------------------------------------------
    def settings(self, ctx) -> dict:
        p = {"threshold": 30.0, "budget": 10, "transfer": "auto", "use_mattes": True,
             "use_cuts": True, "matte_out": None}
        p.update(self.defaults)
        p.update({k: v for k, v in (ctx.params or {}).items() if v is not None})
        return p

    @staticmethod
    def transfer(ctx, frames, p) -> str:
        t = p["transfer"]
        if t != "auto":
            return t
        if frames.encoding == "exr_float":
            return "linear"
        tag = (getattr(getattr(frames, "info", None), "color_transfer", None) or "").lower()
        return {"arib-std-b67": "bt1886", "iec61966-2-1": "srgb", "linear": "linear"}.get(tag, "bt1886")

    def mattes(self, ctx, p):
        """[(MatteInput, matte sequence, ExrFrames)] of the job's mattes, or [] (not given,
        switched off, or OpenImageIO missing: logged, never a SKIP)."""
        log = get_log("check." + self.id)
        inputs = ctx.inputs
        if not p["use_mattes"] or inputs is None or not inputs.has("mattes"):
            return []
        miss = missing_modules(("OpenImageIO",))
        if miss:
            log.warning("mattes given but OpenImageIO is not installed: running without them")
            return []
        out = []
        for m in inputs.mattes:
            seq = m.sequence()
            out.append((m, seq, m.frames()))
        ctx.used_inputs.append("mattes")
        return out

    def cuts(self, ctx, p) -> list[int]:
        log = get_log("check." + self.id)
        inputs = ctx.inputs
        if not p["use_cuts"] or inputs is None or not inputs.has("edit"):
            return []
        if missing_modules(("akcommon",)):
            log.warning("edit given but akcommon is not installed: running without cuts")
            return []
        from ...inputs import InputError
        try:
            cuts = inputs.cuts(ctx.timeline)
        except InputError as e:
            log.warning("edit not used: %s", e)
            return []
        ctx.used_inputs.append("edit")
        return cuts

    @staticmethod
    def read_alphas(ctx, mattes, i, shape):
        import cv2
        import numpy as np
        out = []
        for m, seq, src in mattes:
            k = m.pair(ctx.media, i, seq)
            if k is None:
                continue
            a = src.read(k, channels=(m.channel,))[..., 0]
            if a.shape != shape:
                a = cv2.resize(a, (shape[1], shape[0]), interpolation=cv2.INTER_AREA)
            out.append(np.nan_to_num(a).astype(np.float32))
        return out

    # --- the loop --------------------------------------------------------------------------
    def prepare(self, ctx, frames, p) -> dict:
        """Per-run state for frame_regions (temporal checks keep the previous frame here)."""
        return {}

    def frame_regions(self, i, rgb_linear, alphas, state, p) -> list:
        raise NotImplementedError

    def run_frames(self, items, state, p) -> list:
        """Regions of all frames. items = (file frame index, linear RGB, [alpha]) in order.
        Spatial checks: every item. Temporal checks (`temporal = True`): items must be every
        frame; the middle of each run of three consecutive frames of one shot is analysed when
        its index is a multiple of the step (state["prev"] / state["next"] = the neighbours'
        items); the first and last frame of a shot have no verdict."""
        import bisect
        out = []
        if not self.temporal:
            for i, lin, alphas in items:
                out += self.frame_regions(i, lin, alphas, state, p)
            return out
        cuts, step, buf = sorted(state.get("cuts") or ()), state.get("step") or 1, []
        for it in items:
            buf = (buf + [it])[-3:]
            if len(buf) < 3:
                continue
            (a, *_), (m, *_), (b, *_) = buf
            if b - a != 2 or bisect.bisect_right(cuts, a) != bisect.bisect_right(cuts, b) or m % step:
                continue
            state["prev"], state["next"] = buf[0], buf[2]
            out += self.frame_regions(m, buf[1][1], buf[1][2], state, p)
        return out

    def group(self, region):
        """Regions of different groups (e.g. spill hues) are never linked into one track."""
        return None

    def kind_of(self, region) -> str:
        """evidence[0].kind (part of a waiver's location)."""
        return self.kind

    def label(self, ev) -> str:
        return self.what

    def analyse(self, ctx, frames):
        import cv2
        from . import core
        if ctx.threads:
            cv2.setNumThreads(int(ctx.threads))
        p = self.settings(ctx)
        if p["matte_out"] is not None and not str(p["matte_out"]).strip():
            raise ConfigError("matte_out must be a folder path")
        transfer = self.transfer(ctx, frames, p)
        mattes = self.mattes(ctx, p)
        cuts = self.cuts(ctx, p)
        step = frames.step(ctx)
        state = self.prepare(ctx, frames, p)
        state.update(cuts=cuts, step=step)

        # program range only (D7): a slate or other head/tail segment is not a comp (on a
        # slated EXR render the slate's text and graphics read as soft/hard edges)
        tl = ctx.timeline
        start = tl.program_start or 0
        stop = tl.program_end + 1 if tl.program_end is not None else None

        def gen():
            for i, rgb in frames.iter(start=start, stop=stop, step=1 if self.temporal else step):
                lin = core.to_linear(rgb, transfer)
                yield i, lin, (self.read_alphas(ctx, mattes, i, lin.shape[:2]) if mattes else [])
        regions = self.run_frames(gen(), state, p)
        groups = {}
        for r in regions:
            groups.setdefault(self.group(r), []).append(r)
        tracks = [t for g in groups.values()
                  for t in core.link_tracks(g, step, cuts, pad=self.link_pad)]
        kept, over_tracks = core.select(tracks, p["threshold"], p["budget"], cuts)
        over = len(over_tracks)
        if p["matte_out"]:
            first = ctx.media.sequence.first if ctx.media.kind == "sequence" else 0
            core.write_red_matte(p["matte_out"], kept, sorted({r.frame for t in kept for r in t.regions}),
                                 frames.width, frames.height, first, name=self.id.replace(".", "_"))
        ctx_info = {"transfer": transfer, "mattes": len(mattes), "cuts": len(cuts),
                    "threshold": p["threshold"], "budget": p["budget"], "quality": ctx.quality,
                    "tracks_total": len(tracks), "over_budget": over}
        out = []
        for rank, t in enumerate(kept, 1):
            best = max(t.regions, key=lambda r: r.score)
            ev = {"kind": self.kind_of(best), "bbox": t.bbox, "raster": [frames.width, frames.height],
                  "score": round(t.score, 2), "rank": rank, "frames_hit": len(t.regions),
                  "best_frame": best.frame, "source": best.features.get("source", "picture"),
                  "features": {k: v for k, v in best.features.items() if k != "source"},
                  "factors": best.factors, "raw_score": best.raw, **ctx_info}
            out.append(Candidate(self.id, 0, t.first, t.last, round(t.score, 2), [ev]))
        if over_tracks:
            out.append(Candidate(self.id, 0, min(t.first for t in over_tracks),
                                 max(t.last for t in over_tracks), 0.0,
                                 [{"kind": "over_budget", "count": over,
                                   "best_score": round(max(t.score for t in over_tracks), 2)}]))
        return out

    def evaluate(self, ctx, candidates):
        from ...model import Severity
        out = []
        for c in candidates:
            e = c.evidence[0]
            if e["kind"] == "over_budget":
                out.append(ctx.finding(
                    f"{e['count']} more region(s) above the threshold beyond the budget (best "
                    f"score {e['best_score']}; raise `budget` or `threshold`)",
                    severity=Severity.INFO, frame_start=c.frame_start, frame_end=c.frame_end,
                    stream=0, candidate=c, evidence=c.evidence))
                continue
            x, y, w, h = e["bbox"]
            out.append(ctx.finding(
                f"check: possible {self.label(e)} at x {x}, y {y} ({w}x{h} px), score "
                f"{e['score']} (rank {e['rank']}, {e['frames_hit']} frame(s))",
                frame_start=c.frame_start, frame_end=c.frame_end, stream=0, candidate=c,
                evidence=c.evidence))
        return out
