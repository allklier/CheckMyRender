"""`grade.flicker`: localised grade flicker that the render has and the edit reference does not
(a grading key/window jumping for 1..3 frames). Analysis tier; needs the job input `offline`
(the edit reference: same timeline 1:1 after its `offset`, display-referred, base grade only);
the job `edit` (cuts) is used when given. Movie renders only. Numbers only (D34).

Findings: one per flicker track (render frames, evidence[0].bbox/raster in the render's native
pixels: spatial-waiver contract), kinds `local` and `global` (whole-frame grade jump), INFO when
tracks exceed the budget, one summary line with the per-frame global grade series. Method,
defaults and validation: CLAUDE.md in this folder; arrays: core.py.
"""
from __future__ import annotations

import tempfile
from pathlib import Path

from ...analysis import AnalysisCheck, MovieFrames
from ...engine import register
from ...log import get as get_log
from ...model import Candidate, Severity
from ...schemas import check_params

DEFAULTS = {"width": {"high": 640, "fast": 480}, "tile": {"high": 32, "fast": 24},
            "budget": 10, "max_run": 3, "use_cuts": True, "min_confidence": 0.0}
THRESHOLDS = {"local": 0.02, "global": 0.015}       # ln units (~ % gain / 100)
_NUM = {"type": "number", "exclusiveMinimum": 0}


@register
class GradeFlicker(AnalysisCheck):
    id = "grade.flicker"
    media_kinds = ("file",)
    requires_modules = ("numpy", "cv2", "akcommon")
    requires_inputs = ("offline",)
    qualities = ("fast", "high")
    default_severity = "warn"
    params_schema = check_params(
        thresholds={"type": "object", "additionalProperties": False,
                    "properties": {"local": _NUM, "global": _NUM}},
        budget={"type": "integer", "minimum": 1},
        width={"type": "integer", "minimum": 128},
        tile={"type": "integer", "minimum": 8},
        max_run={"type": "integer", "minimum": 1, "maximum": 6},
        match=_NUM, max_motion=_NUM,
        use_cuts={"type": "boolean"},
        noise_k={"type": "number", "minimum": 0}, lo_render={"type": "number", "minimum": 0},
        max_shear=_NUM,
        min_confidence={"type": "number", "minimum": 0, "maximum": 1},
        rank={"type": "object", "additionalProperties": False, "properties": {
            "weights": {"type": "object", "additionalProperties": False, "properties": {
                k: {"type": "number", "minimum": 0}
                for k in ("visibility", "isolation", "texture")}},
            "activity_scale": _NUM, "motion_scale": _NUM, "texture_scale": _NUM,
            "crowd": _NUM, "margin_scale": _NUM, "ring": {"type": "integer", "minimum": 0}}})

    def settings(self, ctx) -> dict:
        p = {k: (v[ctx.quality] if isinstance(v, dict) else v) for k, v in DEFAULTS.items()}
        p.update({k: v for k, v in (ctx.params or {}).items() if v is not None})
        p["thresholds"] = {**THRESHOLDS, **(ctx.params or {}).get("thresholds", {})}
        from .core import RANK
        r = (ctx.params or {}).get("rank") or {}
        p["rank"] = {**RANK, **r, "weights": {**RANK["weights"], **r.get("weights", {})}}
        return p

    def cuts(self, ctx, p):
        from ..comp.base import CompCheck
        return CompCheck.cuts(self, ctx, p)       # same edit handling as comp.* (logged, never SKIP)

    def analyse(self, ctx, frames):
        import numpy as np
        from ..comp import core as ccore
        from ..offline import pipeline
        from . import core
        log = get_log("check." + self.id)
        p = self.settings(ctx)
        cfg = core.GradeCfg(tile=p["tile"], max_run=p["max_run"], thresholds=p["thresholds"],
                            **{k: p[k] for k in ("match", "max_motion", "noise_k", "lo_render",
                                                 "max_shear") if k in p})
        cuts = sorted(set(self.cuts(ctx, p)))
        tl = ctx.timeline
        start = tl.program_start or 0
        stop = tl.program_end if tl.program_end is not None else frames.count - 1
        off = ctx.inputs.offline
        offset = off.get("offset") or 0
        W, H = frames.width, frames.height
        ww = min(p["width"], W)
        sx = W / ww
        sy = H / (round(H * ww / W / 2) * 2) if ww < W else 1.0
        regs, glob, series, segs, n_frames = [], [], {}, [], 0
        stats, seg_thr = {}, {}         # ranking: reference features per frame, shot noise floor
        with tempfile.TemporaryDirectory(prefix="cmr_grade_") as td:
            path, first, _info = pipeline.offline_copy(off, Path(td), tl.fps, ctx.ffmpeg_bin,
                                                       ctx.ffprobe_bin, max_width=max(ww, 1280))
            ref = MovieFrames(path, ctx.ffmpeg_bin, ctx.ffprobe_bin)
            # render index i <-> offline number i - offset (movie numbers = indices) -> copy index
            r0 = max(start, offset + first)
            r1 = min(stop, ref.count - 1 + offset + first)
            if r1 >= r0:
                it = zip(frames.iter(r0, r1 + 1, width=ww),
                         ref.iter(r0 - offset - first, r1 + 1 - offset - first, width=ww))
                idx = list(range(r0, r1 + 1))
                cur = []                    # segments: consecutive frames, never across a cut
                for i in idx:
                    if cur and i in cuts:
                        segs.append(cur)
                        cur = []
                    cur.append(i)
                if cur:
                    segs.append(cur)

                def read(i):
                    (j, R), (_k, E) = next(it)
                    if j != i:
                        raise RuntimeError(f"render frame {j} decoded where {i} was expected")
                    if E.shape != R.shape:
                        import cv2
                        E = cv2.resize(E, (R.shape[1], R.shape[0]), interpolation=cv2.INTER_AREA)
                    return R, E
                for s in segs:
                    if len(s) < 3:
                        for i in s:
                            read(i)
                        continue
                    res = core.segment_residuals(s, read, cfg, stats)
                    out_s = core.analyse_segment(s, res, cfg)
                    seg_thr[s[0]] = out_s["threshold"]
                    n_frames += len(s)
                    series.update(out_s["series"])
                    for f, k, e, ch in out_s["local"]:
                        regs += core.regions(f, k, e, ch, cfg, sx, sy)
                    glob += out_s["global"]
            ref.close()
        log.info("%d frame(s) in %d segment(s), %d local region(s), %d global event(s)",
                 n_frames, len(segs), len(regs), len(glob))
        ctx.used_inputs.append("offline")
        tracks = ccore.link_tracks(regs, 1, cuts, pad=int(cfg.tile * sx))
        # confidence ranking (visibility, isolation, texture; core.confidence), then budget
        seg_of = {f: s for s in segs for f in s}
        per_shot = {}
        for t in tracks:
            per_shot[seg_of[t.first][0]] = per_shot.get(seg_of[t.first][0], 0) + 1
        ranked = []
        for t in tracks:
            b = max(t.regions, key=lambda r: r.score)
            x, y, w, h = t.bbox
            tp_x, tp_y = cfg.tile * sx, cfg.tile * sy
            box = (int(y // tp_y), int(np.ceil((y + h) / tp_y)),
                   int(x // tp_x), int(np.ceil((x + w) / tp_x)))
            shot = seg_of[t.first]
            feat = core.track_features([r.frame for r in t.regions], t.regions[-1].features[
                "run_frames"], box, stats, shot, p["rank"])
            if feat is None:
                conf, comp = 1.0, {}
            else:
                conf, comp = core.confidence(feat, t.score, seg_thr[shot[0]],
                                             per_shot[shot[0]], p["rank"])
                comp.update({(k + "_raw" if k == "texture" else k): round(v, 5)
                             for k, v in feat.items()})
            ranked.append((conf, t, b, comp))
        ranked.sort(key=lambda x: (-x[0], -x[1].score))
        low = [x for x in ranked if x[0] < p["min_confidence"]]
        import bisect
        kept, over, used = [], [], {}
        for x in ranked:
            if x[0] < p["min_confidence"]:
                continue
            sh = bisect.bisect_right(cuts, x[1].first)
            if used.get(sh, 0) < p["budget"]:
                used[sh] = used.get(sh, 0) + 1
                kept.append(x)
            else:
                over.append(x)
        info = {"raster": [W, H], "width": ww, "tile": cfg.tile, "quality": ctx.quality,
                "thresholds": p["thresholds"], "offset": offset, "cuts": len(cuts),
                "tracks_total": len(tracks), "over_budget": len(over),
                "below_confidence": len(low), "min_confidence": p["min_confidence"]}
        out = []
        for rank, (conf, t, b, comp) in enumerate(kept, 1):
            out.append(Candidate(self.id, 0, t.first, t.last + b.features["run_frames"] - 1,
                                 round(t.score, 2), [{
                                     "kind": "flicker_local", "bbox": t.bbox,
                                     "score": round(t.score, 2), "rank": rank,
                                     "confidence": round(conf, 4), "ranking": comp,
                                     "shot_threshold": round(seg_thr[seg_of[t.first][0]], 5),
                                     "frames_hit": len(t.regions), "best_frame": b.frame,
                                     "features": {k: v for k, v in b.features.items()
                                                  if k != "kind"}, **info}]))
        glob.sort(key=lambda g: -abs(g[2]))
        for f, k, v, c in glob[:p["budget"]]:
            out.append(Candidate(self.id, 0, f, f + k - 1, round(100 * abs(v), 2), [{
                "kind": "flicker_global", "bbox": [0, 0, W, H], "score": round(100 * abs(v), 2),
                "rank": 0, "frames_hit": k, "best_frame": f,
                "features": {"sign": "up" if v > 0 else "dip", "run_frames": k,
                             "channel": "RGB"[c],
                             "gain_change_pct": round(100 * float(np.expm1(v)), 2)}, **info}]))
        n_over = len(over) + max(0, len(glob) - p["budget"])
        if low:
            out.append(Candidate(self.id, 0, start, stop, 0.0,
                                 [{"kind": "below_confidence", "count": len(low), **info}]))
        if n_over:
            out.append(Candidate(self.id, 0, start, stop, 0.0,
                                 [{"kind": "over_budget", "count": n_over, **info}]))
        fr = sorted(series)
        out.append(Candidate(self.id, 0, fr[0] if fr else start, fr[-1] if fr else start, 0.0, [{
            "kind": "summary", "frames_analysed": len(fr), "segments": len(segs),
            "findings": len(kept) + min(len(glob), p["budget"]),
            "series": {"frames": fr, "global_ln_rgb": [series[i] for i in fr]}, **info}]))
        return out

    def evaluate(self, ctx, candidates):
        out = []
        for c in candidates:
            e = c.evidence[0]
            kw = dict(frame_start=c.frame_start, frame_end=c.frame_end, stream=0, candidate=c,
                      evidence=c.evidence)
            kind = e["kind"]
            if kind == "summary":
                n = e["findings"]
                msg = (f"grade vs edit reference: {e['frames_analysed']} frame(s) in "
                       f"{e['segments']} segment(s) analysed; ")
                msg += "no grade flicker found" if not n else f"{n} finding(s)"
                out.append(ctx.finding(msg, Severity.PASS if not n else Severity.INFO, **kw))
            elif kind == "below_confidence":
                out.append(ctx.finding(f"{e['count']} grade flicker event(s) below min_confidence "
                                       f"{e['min_confidence']} not listed", Severity.INFO, **kw))
            elif kind == "over_budget":
                out.append(ctx.finding(f"{e['count']} more grade flicker event(s) beyond the "
                                       f"budget (raise `budget` or `thresholds`)",
                                       Severity.INFO, **kw))
            else:
                x, y, w, h = e["bbox"]
                f = e["features"]
                where = "whole frame" if kind == "flicker_global" else \
                    f"at x {x}, y {y} ({w}x{h} px)"
                what = "whole-frame grade" if kind == "flicker_global" else "local grade"
                out.append(ctx.finding(
                    f"check: {what} {f['sign']} of {abs(f['gain_change_pct'])} % "
                    f"({f['channel']}, {f['run_frames']}-frame run) not in the edit reference, "
                    f"{where}, score {e['score']}"
                    + (f", confidence {e['confidence']:.2f}" if "confidence" in e else "")
                    + f" ({e['frames_hit']} frame(s))", **kw))
        return out
