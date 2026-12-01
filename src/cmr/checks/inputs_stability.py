"""`inputs.matte_stability` (D43): does a job matte flicker over time? Numbers only (D34).

Analyses each matte of `inputs.mattes` ALONE (the final is not decoded), over the render's
program range, paired by `MatteInput.pair` (the matte's frame offset), never across a cut of
the job edit or a gap in the matte sequence. Every frame is compared with its neighbours (runs
of 1..3 frames against the frames before and after, warped with the matte's own optical flow);
a frame or area that jumps against BOTH neighbours in the same direction is flicker; a monotone
change (an element entering or leaving, a fade) is not. Kinds: `global` (whole-matte opacity
pulse), `local` (a tile-sized area dips or pops), `soft` (noisy semi-transparent pixels: hair,
motion blur, soft edges), `pumping` (periodic opacity oscillation); and `hold`, a timing defect:
1..`max_hold` frames repeating their predecessor while the matte moves before and after (the
render is read around such a run, `hold_render`: when the picture holds too, the matte follows
it and nothing is reported beyond the summary). Method, defaults and validation:
src/cmr/checks/comp/CLAUDE.md "inputs.matte_stability"; arrays: comp/flicker.py.

Severity per kind: `kind_severity` (default soft = INFO until real ML mattes are measured, the
other kinds the check's severity, WARN). Findings per matte: one per flicker track or hold
(frames = RENDER frames, so
the timecode is the render's; evidence[0].bbox/raster in the MATTE's native pixels, the
spatial-waiver contract), INFO when more tracks exceed the budget, and one summary line (PASS
when nothing was found) with the per-frame series (coverage, mean alpha, soft share, opacity
ratio to the previous frame, soft-area jitter) and the shot's median soft-area jitter (a matte
that is noisy everywhere shows there even below the finding threshold). Analysis tier: numpy, OpenCV, OpenImageIO; off in stock profiles.
"""
from __future__ import annotations

from ..analysis import AnalysisCheck
from ..engine import ConfigError, register
from ..log import get as get_log
from ..model import Candidate, Severity
from ..schemas import check_params

# quality: working width of the matte (box reduction at read; every frame is read in both
# modes because flicker is a frame-to-frame event: sampling frames would hide it)
DEFAULTS = {"width": {"high": 2048, "fast": 1024}, "budget": 10, "tile": 64, "max_run": 3,
            "max_period": 24, "use_cuts": True, "matte_out": None, "max_hold": 4,
            "hold_render": True}
# soft-area flicker is INFO until real ML mattes have been measured (user, 2026-12-01); a kind
# not listed takes the check's severity
KIND_SEVERITY = {"soft": "info"}
RENDER_WIDTH = 512           # hold: render frames read this wide (box) around a candidate run
RENDER_HOLD_RATIO = 0.5      # hold: the render holds too when its run change < this x neighbours
_NUM = {"type": "number", "minimum": 0}
_SEV = {"type": "string", "enum": ["info", "warn", "fail"]}
_KINDS = ("global", "local", "soft", "pumping", "hold")


@register
class MatteStability(AnalysisCheck):
    id = "inputs.matte_stability"
    requires_modules = ("numpy", "cv2")
    requires_inputs = ("mattes",)
    qualities = ("fast", "high")
    default_severity = "warn"
    params_schema = check_params(
        thresholds={"type": "object", "additionalProperties": False,
                    "properties": {k: _NUM for k in _KINDS}},
        kind_severity={"type": "object", "additionalProperties": False,
                       "properties": {k: _SEV for k in _KINDS}},
        max_hold={"type": "integer", "minimum": 1, "maximum": 12},
        hold_render={"type": "boolean"},
        budget={"type": "integer", "minimum": 1},
        width={"type": "integer", "minimum": 128},
        tile={"type": "integer", "minimum": 8},
        max_run={"type": "integer", "minimum": 1, "maximum": 6},
        max_period={"type": "integer", "minimum": 2, "maximum": 64},
        use_cuts={"type": "boolean"},
        matte_out={"type": "string", "minLength": 1})

    def settings(self, ctx) -> dict:
        from .comp.flicker import THRESHOLDS
        p = {k: v for k, v in DEFAULTS.items() if k != "width"}
        p["width"] = DEFAULTS["width"][ctx.quality]
        p.update({k: v for k, v in (ctx.params or {}).items() if v is not None})
        p["thresholds"] = {**THRESHOLDS, **(ctx.params or {}).get("thresholds", {})}
        p["kind_severity"] = {**KIND_SEVERITY, **(ctx.params or {}).get("kind_severity", {})}
        if p["matte_out"] is not None and not str(p["matte_out"]).strip():
            raise ConfigError("matte_out must be a folder path")
        return p

    def cuts(self, ctx, p):
        from .comp.base import CompCheck
        return CompCheck.cuts(self, ctx, p)       # same edit handling as comp.* (logged, never SKIP)

    def analyse(self, ctx, frames):
        import cv2
        import numpy as np
        from .comp import core, flicker
        if ctx.threads:
            cv2.setNumThreads(int(ctx.threads))
        log = get_log("check." + self.id)
        p = self.settings(ctx)
        cuts = set(self.cuts(ctx, p))
        tl = ctx.timeline
        start = tl.program_start or 0
        stop = tl.program_end if tl.program_end is not None else frames.count - 1
        out = []
        for idx, m in enumerate(ctx.inputs.mattes):
            mseq = m.sequence()
            msrc = m.frames()
            W, H = msrc.width, msrc.height
            ww = min(p["width"], W)
            cfg = flicker.FlickerCfg(max_run=p["max_run"], tile=p["tile"], scale=W / ww,
                                     max_period=p["max_period"], thresholds=p["thresholds"],
                                     max_hold=p["max_hold"],
                                     keep_pixels=bool(p["matte_out"]))
            # segments: consecutive render frames with a matte frame, no cut between
            segs, cur = [], []
            for i in range(start, stop + 1):
                k = m.pair(ctx.media, i, mseq)
                if k is None or (cur and i in cuts):
                    if cur:
                        segs.append(cur)
                    cur = [] if k is None else [(i, k)]
                    continue
                cur.append((i, k))
            if cur:
                segs.append(cur)
            kmap = {i: k for s in segs for i, k in s}

            def read(i, kmap=kmap, msrc=msrc, m=m, ww=ww):
                a = msrc.read(kmap[i], channels=(m.channel,), width=ww)[..., 0]
                return np.clip(np.nan_to_num(a), 0.0, 1.0).astype(np.float32)
            regions, series, pumping, holds = [], {}, [], []
            for s in segs:
                if len(s) < 3:
                    continue
                res = flicker.analyse_segment([i for i, _k in s], read, cfg)
                regions += res["regions"]
                series.update(res["series"])
                pumping += res["pumping"]
                holds += res["holds"]
            in_render = []
            for h in holds:
                h["render"] = self._render_holds(frames, h) if p["hold_render"] else "not read"
                if h["render"] == "holds":
                    in_render.append(h)
            holds = [h for h in holds if h["render"] != "holds"]
            holds.sort(key=lambda h: -h["expected_pct"])
            holds_over = holds[p["budget"]:]
            holds = holds[:p["budget"]]
            log.info("matte %d: %d segment(s), %d frames, %d raw region(s), %d pumping window(s), "
                     "%d hold(s) (+%d also in the render)", idx + 1, len(segs), len(series),
                     len(regions), len(pumping), len(holds) + len(holds_over), len(in_render))

            # pumping absorbs the global events inside its range (one finding, not one per peak)
            absorbed = 0
            for ev in pumping:
                keep = [r for r in regions if not (r.features["kind"] == "global"
                                                   and ev["first"] <= r.frame <= ev["last"])]
                ev["absorbed_global_frames"] = len(regions) - len(keep)
                absorbed += len(regions) - len(keep)
                regions = keep
            tracks, kept, over = [], [], []
            for kind in ("global", "local", "soft"):
                ts = core.link_tracks([r for r in regions if r.features["kind"] == kind], 1,
                                      sorted(cuts), pad=24)
                k_, o_ = core.select(ts, 0.0, p["budget"], sorted(cuts))
                tracks += ts
                kept += [(kind, t) for t in k_]
                over += o_
            first_num = ctx.media.sequence.first if ctx.media.kind == "sequence" else mseq.first
            off = m.offset or 0
            info = {"matte": idx, "pattern": m.pattern, "offset": m.offset, "raster": [W, H],
                    "width": ww, "quality": ctx.quality, "thresholds": p["thresholds"],
                    "budget": p["budget"], "cuts": len(cuts), "tracks_total": len(tracks),
                    "over_budget": len(over)}
            if p["matte_out"]:
                self._red_matte(p["matte_out"], idx, kept, series, read, cfg, W, H, first_num,
                                len(ctx.inputs.mattes))
            kept.sort(key=lambda kt: -kt[1].score / p["thresholds"][kt[0]])
            for rank, (kind, t) in enumerate(kept, 1):
                best = max(t.regions, key=lambda r: r.score)
                f = {k: v for k, v in best.features.items() if k != "kind"}
                ev = {"kind": f"flicker_{kind}", "bbox": t.bbox, "score": round(t.score, 2),
                      "rank": rank, "frames_hit": len(t.regions), "best_frame": best.frame,
                      "matte_frames": [first_num + t.first - off, first_num + t.last - off],
                      "features": f, **info}
                out.append(Candidate(self.id, 0, t.first, t.last, round(t.score, 2), [ev]))
            for ev in pumping:
                box = _union([flicker.support_box(read(i), cfg) for i in
                              _sample(ev["first"], ev["last"]) if i in kmap])
                if box is None:
                    continue
                e = {"kind": "flicker_pumping", "bbox": box, "score": ev["amplitude"],
                     "rank": 0, "frames_hit": ev["last"] - ev["first"] + 1,
                     "best_frame": ev["first"],
                     "matte_frames": [first_num + ev["first"] - off, first_num + ev["last"] - off],
                     "features": {"period_frames": ev["period"], "amplitude_pct": ev["amplitude"],
                                  "peak_share": ev["share"],
                                  "absorbed_global_frames": ev["absorbed_global_frames"]}, **info}
                out.append(Candidate(self.id, 0, ev["first"], ev["last"], ev["amplitude"], [e]))
            for rank, h in enumerate(holds, 1):
                mf = [first_num + h["first"] - off, first_num + h["last"] - off]
                e = {"kind": "hold", "bbox": h["bbox"], "score": h["expected_pct"], "rank": rank,
                     "frames_hit": h["run"], "best_frame": h["first"], "matte_frames": mf,
                     "features": {"run_frames": h["run"],
                                  "held_matte_frame": first_num + h["held"] - off,
                                  "expected_px": h["expected_px"], "after_px": h["after_px"],
                                  "direction_cos": h["direction_cos"],
                                  "change_ratio": h["change_ratio"], "render": h["render"]},
                     **info}
                out.append(Candidate(self.id, 0, h["first"], h["last"], h["expected_pct"], [e]))
            if over:
                out.append(Candidate(self.id, 0, min(t.first for t in over), max(t.last for t in over),
                                     0.0, [{"kind": "over_budget", "count": len(over),
                                            "what": "flicker track", **info}]))
            if holds_over:
                out.append(Candidate(self.id, 0, min(h["first"] for h in holds_over),
                                     max(h["last"] for h in holds_over), 0.0,
                                     [{"kind": "over_budget", "count": len(holds_over),
                                       "what": "hold", **info}]))
            fr = sorted(series)
            ser = {"frames": fr}
            for key in ("coverage", "mean", "soft", "ratio", "soft_jitter", "change"):
                ser[key] = [series[i].get(key) for i in fr]
            gs = [abs(series[i]["g"]) for i in fr if series[i].get("g") is not None]
            sj = [series[i]["soft_jitter"] for i in fr if series[i].get("soft_jitter") is not None]
            out.append(Candidate(self.id, 0, fr[0] if fr else start, fr[-1] if fr else start, 0.0, [{
                "kind": "summary", "frames_analysed": len(fr), "segments": len(segs),
                "findings": len(kept) + len(pumping) + len(holds) + len(holds_over),
                "absorbed_global_frames": absorbed,
                "holds_in_render": [[first_num + h["first"] - off, first_num + h["last"] - off]
                                    for h in in_render],
                "global_change_pct_median": round(100 * float(np.median(gs)), 3) if gs else None,
                "global_change_pct_max": round(100 * float(np.max(gs)), 3) if gs else None,
                "soft_jitter_pct_median": round(100 * float(np.median(sj)), 3) if sj else None,
                "series": ser, **info}]))
        return out

    @staticmethod
    def _render_holds(frames, h):
        """Does the RENDER repeat its frame over the matte's hold too (then the matte follows the
        picture, e.g. a plate that holds)? Frames before .. after read RENDER_WIDTH wide (box),
        luminance compressed; the same run test as on the matte with RENDER_HOLD_RATIO.
        -> "holds" | "moves" | "still" (no change at all) | "not read" (a frame missing)."""
        from .comp import flicker
        idx = list(range(h["before"], h["after"] + 1))
        try:
            lum = [flicker.picture_lum(frames.read(i, width=RENDER_WIDTH)[..., :3]) for i in idx]
        except Exception:                               # FrameMissing, decode error
            return "not read"
        return flicker.render_state(lum, h["run"], RENDER_HOLD_RATIO)

    @staticmethod
    def _red_matte(folder, idx, kept, series, read, cfg, W, H, first_num, n_mattes):
        """Red matte per matte (D34 style; never read by the assistant): local/soft pixels, the
        support of the matte on global-flicker frames. Pumping is not painted (range-wide)."""
        import numpy as np
        from .comp import core
        for _kind, t in kept:
            for r in t.regions:
                if r.ys is None:
                    a = read(r.frame)
                    big = np.zeros((H, W), bool)
                    ys, xs = np.nonzero(a > cfg.support)
                    s = cfg.scale
                    for dy in range(int(np.ceil(s))):
                        for dx in range(int(np.ceil(s))):
                            big[np.minimum((ys * s).astype(int) + dy, H - 1),
                                np.minimum((xs * s).astype(int) + dx, W - 1)] = True
                    r.ys, r.xs = (v.astype(np.int32) for v in np.nonzero(big))
        name = "inputs_matte_stability" + (f"_m{idx + 1}" if n_mattes > 1 else "")
        core.write_red_matte(folder, [t for _k, t in kept],
                             sorted({r.frame for _k, t in kept for r in t.regions}), W, H,
                             first_num, name=name)

    def evaluate(self, ctx, candidates):
        ksev = self.settings(ctx)["kind_severity"]
        out = []
        for c in candidates:
            e = c.evidence[0]
            who = f"matte {e['matte'] + 1} ({e['pattern']})"
            kw = dict(frame_start=c.frame_start, frame_end=c.frame_end, stream=0, candidate=c,
                      evidence=c.evidence)
            kind = e["kind"]
            k = kind[len("flicker_"):] if kind.startswith("flicker_") else kind
            sev = Severity.parse(ksev[k]) if k in ksev else None
            if kind == "summary":
                n = e["findings"]
                msg = (f"{who}: {e['frames_analysed']} frame(s) in {e['segments']} segment(s) "
                       f"analysed; largest frame-to-frame opacity flicker "
                       f"{e['global_change_pct_max']} %, median soft-area jitter "
                       f"{e['soft_jitter_pct_median']} %; " if e["frames_analysed"] else
                       f"{who}: no run of 3 frames with a matte to analyse; ")
                msg += "no flicker or hold found" if not n else f"{n} finding(s)"
                if e["holds_in_render"]:
                    msg += (f"; {len(e['holds_in_render'])} matte hold(s) the render also has "
                            f"(not reported)")
                out.append(ctx.finding(msg, Severity.PASS if not n else Severity.INFO, **kw))
            elif kind == "over_budget":
                out.append(ctx.finding(f"{who}: {e['count']} more {e['what']}(s) beyond the "
                                       f"budget (raise `budget` or `thresholds`)",
                                       Severity.INFO, **kw))
            else:
                x, y, w, h = e["bbox"]
                f = e["features"]
                m0, m1 = e["matte_frames"]
                where = f"matte frames {m0}-{m1}" if m1 != m0 else f"matte frame {m0}"
                if kind == "hold":
                    held = f["held_matte_frame"]
                    what = (f"matte hold: {f['run_frames']} frame(s) repeat matte frame {held} "
                            f"while the matte moves {f['expected_px']} px/frame before and "
                            f"{f['after_px']} px/frame after (render: {f['render']})")
                    out.append(ctx.finding(
                        f"{who}: check: {what} at x {x}, y {y} ({w}x{h} px), {where}, score "
                        f"{e['score']}", sev, **kw))
                    continue
                if kind == "flicker_pumping":
                    what = (f"opacity pumping, period {f['period_frames']} frames, amplitude "
                            f"{f['amplitude_pct']} %")
                elif kind == "flicker_global":
                    what = (f"whole-matte opacity {f['sign']} {abs(100 * f['opacity_change']):.1f} % "
                            f"({f['run_frames']}-frame run)")
                elif kind == "flicker_local":
                    what = f"local {f['sign']} of {e['score']} % alpha ({f['run_frames']}-frame run)"
                else:
                    what = f"semi-transparent flicker of {e['score']} % alpha"
                out.append(ctx.finding(
                    f"{who}: check: {what} at x {x}, y {y} ({w}x{h} px), {where}, score "
                    f"{e['score']} ({e['frames_hit']} frame(s))", sev, **kw))
        return out


def _sample(a, b, n=8):
    if b - a + 1 <= n:
        return list(range(a, b + 1))
    return sorted({a + round(k * (b - a) / (n - 1)) for k in range(n)})


def _union(boxes):
    boxes = [b for b in boxes if b]
    if not boxes:
        return None
    x0 = min(b[0] for b in boxes)
    y0 = min(b[1] for b in boxes)
    x1 = max(b[0] + b[2] for b in boxes)
    y1 = max(b[1] + b[3] for b in boxes)
    return [x0, y0, x1 - x0, y1 - y0]
