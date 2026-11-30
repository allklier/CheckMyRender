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
            a, b = r.final if r.final else (0, 0)
            score = (r.align.get("neighbours") or {}).get("colour_de", 0.0)
            cands.append(Candidate(self.id, 0, a, max(a, b - 1), float(score), [ev]))
        return cands

    def evaluate(self, ctx, candidates):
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
            from .fit import plain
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
