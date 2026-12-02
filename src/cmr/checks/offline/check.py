"""`offline.colour` (D36): does the colour relationship between the final and the editorial
offline stay the same from shot to shot? Analysis tier; needs the job input `offline`.

Not "does it match" (the offline has burn-ins, reframes, another resolution and an editorial
look) but "where does the relationship change": per shot a robust colour fit of the offline
against the final (aligned, overlays held out), shots that break from their neighbours along
the cut are reported, and a break that matches a known gamut confusion is named. Numbers only
(D34). Detail and measurements: offline/CLAUDE.md. Off in the stock profiles; enable per job
(set `severity: warn`: the engine default for a profile entry without severity is fail).
"""
from __future__ import annotations

from ...analysis import AnalysisCheck
from ...config import ConfigError
from ...engine import register
from ...model import Candidate, Severity
from ...schemas import check_params

_num = {"type": "number", "exclusiveMinimum": 0}
_int = {"type": "integer", "minimum": 1}
DEFAULT_FINAL = {"sequence": "acescg", "file": "rec709"}
FRAMES_PER_SHOT = {"high": 8, "fast": 3}


def final_space_name(ctx) -> tuple[str, str]:
    """(name, where from): check param `final_colour`, else spec `video.working_space`, else
    the default for the media kind (EXR sequence: acescg; movie: rec709)."""
    if ctx.params.get("final_colour"):
        return ctx.params["final_colour"], "param final_colour"
    ws = ((ctx.spec or {}).get("video") or {}).get("working_space")
    if ws:
        return ws, "spec video.working_space"
    return DEFAULT_FINAL[ctx.media.kind], f"default for a {ctx.media.kind}"


@register
class OfflineColour(AnalysisCheck):
    id = "offline.colour"
    concurrency_group = "offline"     # shares pipeline.prepare() (module cache)
    default_severity = "warn"                # D36: shots to check, never FAIL by default
    requires_modules = ("numpy", "cv2", "torch", "akcommon")
    requires_inputs = ("offline",)
    qualities = ("fast", "high")
    params_schema = check_params(
        final_colour={"type": "string"},
        threshold_de=_num, threshold_stops=_num, spread_factor=_num, floor_factor=_num,
        residual_factor=_num, neighbours=_int, frames_per_shot=_int,
        analysis_width={"type": "integer", "minimum": 160},
        name_ratio=_num, name_max_de=_num, named_factor=_num,
        job_severity={"type": "string", "pattern": "^(?i:pass|info|warn|fail)$"},
        offset_severity={"type": "string", "pattern": "^(?i:pass|info|warn|fail)$"})

    def _spaces(self, ctx):
        from . import colourspace as cs     # numpy: only once the tier is known to be there
        name, src = final_space_name(ctx)
        try:
            return cs.parse(name), cs.parse(ctx.inputs.offline.get("colour") or "rec709"), src
        except cs.ColourSpaceError as e:
            raise ConfigError(str(e)) from None

    def taps(self, ctx):
        out = super().taps(ctx)            # SKIPPED when a module or the offline is missing
        self._spaces(ctx)                  # unknown colour space name = configuration error
        return out

    def analyse(self, ctx, frames):
        from . import pipeline
        fin, off, src = self._spaces(ctx)
        p = ctx.params
        st = pipeline.Settings(
            final_space=fin, offline_space=off, final_space_source=src,
            frames_per_shot=p.get("frames_per_shot", FRAMES_PER_SHOT[ctx.quality]),
            **{k: p[k] for k in ("threshold_de", "threshold_stops", "spread_factor",
                                 "floor_factor", "residual_factor", "neighbours",
                                 "analysis_width", "name_ratio", "name_max_de", "named_factor")
               if k in p})
        res = pipeline.run(ctx, frames, st)
        if "job edit" in (res.get("offline_cuts_from"), res.get("final_cuts_from")):
            ctx.used_inputs.append("edit")
        res["display_offline"] = off.display
        self._last = res                   # evaluate() builds the summary from it
        cands = []
        for r in res["shots"]:
            ev = {"kind": "shot", "shot": r.index + 1, "offline_frames": list(r.offline),
                  "final_frames": list(r.final) if r.final else None, "samples": r.samples,
                  **{k: v for k, v in r.align.items()}}
            if r.fit is not None:
                ev["fit"] = [[round(float(v), 4) for v in row] for row in r.fit.M]
                ev["fit_residual_de"] = round(r.fit.residual_de, 3)
                if r.fit.floor:
                    ev["floor_de"] = round(r.fit.floor[0], 3)
            if r.skip:
                ev["skip"] = r.skip
            if r.align.get("vs_offline"):
                ev["vs_offline"] = r.align["vs_offline"]
            a, b = r.final if r.final else (0, 0)
            score = (r.align.get("neighbours") or {}).get("colour_de", 0.0)
            cands.append(Candidate(self.id, 0, a, max(a, b - 1), float(score), [ev]))
        return cands

    def evaluate(self, ctx, candidates):
        from .fit import plain
        res = getattr(self, "_last", {})
        thr = res.get("thresholds", {})
        out = []
        for c in candidates:
            ev = c.evidence[0]
            if ev.get("skip"):
                if ev["final_frames"]:
                    out.append(ctx.finding(f"shot {ev['shot']}: not judged: {ev['skip']}",
                                           Severity.SKIPPED, frame_start=c.frame_start,
                                           frame_end=c.frame_end, candidate=c, evidence=[ev]))
                continue
            why = ev.get("breaks") or []
            if not why:
                # D36 addendum: a display offline may carry a grade, so the per-shot relationship
                # is informational (a single-shot run never WARNs: no neighbours)
                if ev.get("vs_offline") and res.get("display_offline"):
                    out.append(ctx.finding(
                        f"shot {ev['shot']}: final vs offline as declared (informational: a "
                        f"display offline may carry a grade): {plain(ev['vs_offline'])}",
                        Severity.INFO, frame_start=c.frame_start, frame_end=c.frame_end,
                        candidate=c, evidence=[ev]))
                continue
            nb = ev["neighbours"]
            bits = []
            if "colour" in why:
                lim = f"limit {thr['colour_de']:.1f}"
                if nb["colour_de"] <= thr["colour_de"]:
                    lim += f"; {thr['named_colour_de']:.1f} for a recognised gamut confusion"
                bits.append(f"colour relationship differs from neighbour shots "
                            f"{', '.join(map(str, nb['shots']))} by {nb['colour_de']:.1f} DE "
                            f"({lim})")
            if "exposure" in why:
                bits.append(f"exposure differs by {nb['stops']:+.2f} stops "
                            f"(limit {thr['exposure_stops']:.2f})")
            if "fit" in why:
                bits.append(f"final and offline do not fit one colour transform here (residual "
                            f"{ev['fit_residual_de']:.1f} DE, limit {thr['fit_residual_de']:.1f}): "
                            f"a non-linear difference, e.g. a transfer-curve mix-up")
            msg = f"shot {ev['shot']}: " + "; ".join(bits) + f". Final vs neighbours: {plain(ev['describe'])}"
            if ev.get("named"):
                n = ev["named"]
                msg += f". Matches a gamut confusion: {n['label']}"
                if n.get("or_label"):
                    msg += f" (or: {n['or_label']})"
            out.append(ctx.finding(msg, frame_start=c.frame_start, frame_end=c.frame_end,
                                   candidate=c, evidence=[ev]))
        job = res.get("job")
        jsev = Severity.parse((ctx.params.get("job_severity") or "info"))
        if job and job.get("named"):
            n = job["named"]
            out.append(ctx.finding(
                f"whole job: the final-vs-offline relationship of all shots together resembles a "
                f"gamut confusion: {n['label']} (residual {n['error']:.1f} DE vs "
                f"{job['explain']['balance']:.1f} DE for exposure/white balance). Weak evidence: "
                f"the offline's own look is unknown; check against the plate",
                jsev, frame_start=0, frame_end=max(0, (ctx.timeline.file_frames or 1) - 1),
                evidence=[{"kind": "job", **job, "transform": res.get("transform")}]))
        out += self._offset(ctx, res.get("offset"))
        judged = [c.evidence[0] for c in candidates if not c.evidence[0].get("skip")]
        broke = sum(1 for e in judged if e.get("breaks"))
        if judged:      # always: the per-shot numbers of the run (PASS, also next to WARNs)
            out.append(ctx.finding(
                f"{len(judged)} shot(s) compared with the offline, {broke or 'none'} "
                f"break{'s' if broke == 1 else ''} from {'its' if broke == 1 else 'their'} "
                f"neighbours (limits {thr.get('colour_de', 0):.1f} DE, "
                f"{thr.get('exposure_stops', 0):.2f} stops)", Severity.PASS,
                evidence=[{"kind": "summary", "transform": res.get("transform"),
                           "thresholds": thr, "floor": res.get("floor"),
                           "mapping": res.get("mapping"), "job": job,
                           "offset": res.get("offset"), "offline_source": res.get("offline_source"),
                           "matte": res.get("matte"),
                           "shots": [{k: e.get(k) for k in ("shot", "offline_frames", "final_frames",
                                                            "samples", "neighbours", "fit_residual_de",
                                                            "floor_de", "reg_error_px", "breaks",
                                                            "named", "match", "skip")}
                                     for e in (c.evidence[0] for c in candidates)]}]))
        return out

    def _offset(self, ctx, v):
        """D38 addendum: the offline's frame offset as the shot mapping found it (render frame =
        offline frame + offset). Not configured: INFO with the measured value (one value only).
        Configured: `offset_severity` (WARN) naming the shots whose mapping disagrees."""
        if not v:
            return []
        sign = lambda x: f"{x:+d}"
        ev = [{"kind": "offset", **v}]
        if v["configured"] is None:
            if v["measured"] is None:
                return []           # several offsets (a stringout with handles): not one number
            return [ctx.finding(
                f"offline frame offset measured {sign(v['measured'])} (render frame = offline frame "
                f"{sign(v['measured'])}); set job inputs.offline.offset to state it", Severity.INFO,
                evidence=ev)]
        if not v.get("disagrees"):
            return []
        seen = sorted({x["offset"] for x in v["per_shot"] if x["shot"] in v["disagrees"]})
        return [ctx.finding(
            f"offline frame offset: configured {sign(v['configured'])} but the pictures show "
            f"{', '.join(map(sign, seen))} (shot(s) {', '.join(map(str, v['disagrees']))}); "
            f"pairing uses the measured mapping", Severity.parse(ctx.params.get("offset_severity") or "warn"),
            evidence=ev)]


SHOT_TYPES = ("plain", "split_screen", "comp")
MIN_EDGE_MATCH = {"plain": 0.85, "split_screen": 0.25, "comp": 0.25}   # calibration: offline/CLAUDE.md
MIN_ANY_MATCH = 0.15       # below: "essentially no matching edges", flagged for every shot type


def shot_type(ctx) -> tuple[str, str]:
    """(type, how): job `job.shot_type` (set), else inferred from the job's source plates (two
    or more = split_screen, else plain)."""
    t = ((ctx.spec or {}).get("job") or {}).get("shot_type")
    if t:
        return t, "set in the job"
    n = len(ctx.inputs.sources) if ctx.inputs is not None else 0
    if n >= 2:
        return "split_screen", f"inferred: {n} source plates"
    return "plain", f"inferred: {n} source plate{'s' if n != 1 else ''}"


@register
class OfflineContent(AnalysisCheck):
    """`offline.content` (D42): after the shot mapping and alignment of offline.colour, the share
    of the offline's structure (edges, outside the matte, burn-ins and ignore regions) the
    render reproduces, per shot. WARN below `min_edge_match[shot type]`; below `min_any_match`
    for every type. A separate check (not a part of offline.colour): its verdict is a WARN by
    design while the per-shot colour against a display offline is informational, and it is
    enabled per job on its own; both share one pipeline run (pipeline.prepare is cached)."""
    id = "offline.content"
    concurrency_group = "offline"     # shares pipeline.prepare() (module cache)
    default_severity = "warn"
    requires_modules = ("numpy", "cv2", "torch", "akcommon")
    requires_inputs = ("offline",)
    qualities = ("fast", "high")
    params_schema = check_params(
        final_colour={"type": "string"}, frames_per_shot=_int,
        analysis_width={"type": "integer", "minimum": 160},
        min_edge_match={"type": "object", "additionalProperties": False,
                        "properties": {t: {"type": "number", "minimum": 0, "maximum": 1}
                                       for t in SHOT_TYPES}},
        min_any_match={"type": "number", "minimum": 0, "maximum": 1},
        ncc_min={"type": "number", "minimum": -1, "maximum": 1},
        edge_top={"type": "number", "exclusiveMinimum": 0, "maximum": 1})

    _spaces = OfflineColour._spaces

    def taps(self, ctx):
        out = super().taps(ctx)
        self._spaces(ctx)
        return out

    def analyse(self, ctx, frames):
        from . import pipeline
        fin, off, src = self._spaces(ctx)
        p = ctx.params
        st = pipeline.Settings(final_space=fin, offline_space=off, final_space_source=src,
                               frames_per_shot=p.get("frames_per_shot", FRAMES_PER_SHOT[ctx.quality]),
                               analysis_width=p.get("analysis_width", 640))
        kw = {k: p[k] for k in ("ncc_min", "edge_top") if k in p}
        res = pipeline.run_content(ctx, frames, st, **kw)
        if "job edit" in (res.get("offline_cuts_from"), res.get("final_cuts_from")):
            ctx.used_inputs.append("edit")
        self._last = res
        out = []
        for r in res["shots"]:
            a, b = r["final_frames"] or (0, 1)
            out.append(Candidate(self.id, 0, a, max(a, b - 1), float(r.get("share") or 0.0),
                                 [{"kind": "content", **r}]))
        return out

    def evaluate(self, ctx, candidates):
        p = ctx.params
        typ, how = shot_type(ctx)
        lim = {**MIN_EDGE_MATCH, **(p.get("min_edge_match") or {})}[typ]
        floor = p.get("min_any_match", MIN_ANY_MATCH)
        res = getattr(self, "_last", {})
        out = []
        for c in candidates:
            e = c.evidence[0]
            e.update(shot_type=typ, shot_type_from=how, limit=lim, min_any_match=floor)
            kw = dict(frame_start=c.frame_start, frame_end=c.frame_end, candidate=c, evidence=[e])
            tag = f"{typ.replace('_', ' ')} shot, {how}"
            if e.get("skip") == "not found in the final":
                out.append(ctx.finding(f"shot {e['shot']}: the offline shot was not found in the "
                                       f"render ({tag})", **kw))
                continue
            if e.get("skip"):
                out.append(ctx.finding(f"shot {e['shot']}: not judged: {e['skip']}",
                                       Severity.SKIPPED, **kw))
                continue
            share = e.get("share")
            if share is None:
                out.append(ctx.finding(f"shot {e['shot']}: the offline shows no structure to "
                                       f"compare (flat or fully excluded)", Severity.SKIPPED, **kw))
                continue
            pct = f"{share * 100:.0f} %"
            if not e.get("aligned", True):
                out.append(ctx.finding(f"shot {e['shot']}: the render could not be aligned to the "
                                       f"offline: nothing of the offline's structure found ({tag})",
                                       **kw))
            elif share < floor:
                out.append(ctx.finding(
                    f"shot {e['shot']}: the render reproduces only {pct} of the offline's "
                    f"structure: essentially no matching edges (limit {floor * 100:.0f} % for "
                    f"every shot type; {tag})", **kw))
            elif share < lim:
                out.append(ctx.finding(
                    f"shot {e['shot']}: the render reproduces {pct} of the offline's structure "
                    f"(limit {lim * 100:.0f} % for a {tag}): an element missing, replaced or "
                    f"another take?", **kw))
            else:
                out.append(ctx.finding(
                    f"shot {e['shot']}: the render reproduces {pct} of the offline's structure "
                    f"(limit {lim * 100:.0f} % for a {tag})", Severity.PASS, **kw))
        if candidates:
            out.append(ctx.finding(
                f"{len(candidates)} offline shot(s) compared for content ({typ}, {how})",
                Severity.PASS, evidence=[{"kind": "summary", "shot_type": typ,
                                          "shot_type_from": how, "matte": res.get("matte"),
                                          "mapping": res.get("mapping"), "offset": res.get("offset")}]))
        return out


@register
class OfflineMatte(AnalysisCheck):
    """`offline.matte` (D36 addendum): the offline's letterbox/pillarbox bars against the job's
    declaration `inputs.offline.matte` (`none` or {aspect}). Detected bars, declared bars and
    `inputs.offline.ignore_regions` are left out of every offline comparison (offline.colour,
    offline.content) whatever this check says; this check makes sure the matte is not accepted
    silently: as declared = PASS, not declared = INFO naming what was found, different = WARN."""
    id = "offline.matte"
    concurrency_group = "offline"     # shares pipeline.prepare() (module cache)
    default_severity = "warn"
    requires_modules = ("numpy", "cv2", "akcommon")
    requires_inputs = ("offline",)
    qualities = ("fast", "high")
    params_schema = check_params(
        analysis_width={"type": "integer", "minimum": 160},
        aspect_tolerance={"type": "number", "exclusiveMinimum": 0, "maximum": 0.5},
        black={"type": "number", "exclusiveMinimum": 0, "maximum": 0.5},
        min_dark_share={"type": "number", "exclusiveMinimum": 0, "maximum": 1})

    def analyse(self, ctx, frames):
        from . import matte as Mt
        p = ctx.params
        kw = {k: p[k] for k in ("black", "min_dark_share") if k in p}
        det = Mt.detect_offline(ctx.inputs.offline, p.get("analysis_width", 640), ctx.ffmpeg_bin,
                                ctx.ffprobe_bin, **kw)
        declared = ctx.inputs.offline.get("matte")
        state, msg = Mt.compare(det, declared, p.get("aspect_tolerance", Mt.ASPECT_TOLERANCE))
        ev = {"kind": "offline_matte", "state": state, "declared": declared, "detected": det,
              "ignore_regions": ctx.inputs.offline.get("ignore_regions") or [], "message": msg}
        return [Candidate(self.id, 0, 0, 0, 0.0, [ev])]

    def evaluate(self, ctx, candidates):
        out = []
        for c in candidates:
            ev = c.evidence[0]
            msg = ev["message"]
            sev = {"ok": Severity.PASS, "undeclared": Severity.INFO, "unknown": Severity.INFO,
                   "mismatch": None}[ev["state"]]
            out.append(ctx.finding(msg, sev, evidence=[ev]))
        return out
