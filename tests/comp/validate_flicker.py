"""Validation of inputs.matte_stability (D43) on surrogate mattes (numbers only; not a test).

Clean mattes: synthetic scenes (tests/comp/matte_synth.py at 1920x1080: moving soft element with
motion blur and a hair-like fringe, entering, fade, fast accelerating move, cut, non-rigid sway,
static) and luminance keys of the cleared stock plates (tests/comp/surrogate.PLATES; real motion,
large soft areas). Planted flicker on copies (global dip/spike, local 1-3 frame dips, soft noise,
pumping) and planted holds (1-3 repeated frames, exact or near). Reports per kind: detection,
false tracks per clean frame (each control), margins and the smallest amounts found (sweep).
Holds are reported before and after the render test; the "render" of a control is a proxy kept
next to its matte (synthetic: the clean matte itself; keys: the plate's RGB mean, both box-reduced
to the check's RENDER_WIDTH and compressed with flicker.picture_lum), so a hold that is in the
plate (the city clip repeats every 5th frame) is told apart as in the check.

    PYTHONNOUSERSITE=1 PYTHONPATH=src heavy <tier env>/bin/python tests/comp/validate_flicker.py \
        CACHE [--width 1024] [--frames 48] [--json OUT] [--sweep] [--runtime-4k]

CACHE (outside the repo) keeps the clean mattes as float16 .npy. Stock locations from
CMR_COMP_STOCK / CMR_COMP_PLATE7 (tests/CLAUDE.md)."""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
import matte_synth as ms  # noqa: E402

from cmr.analysis import _shrink  # noqa: E402
from cmr.checks.comp import core, flicker  # noqa: E402

W, H = 1920, 1080
COLLECT = {"global": 0.5, "local": 2.0, "soft": 1.5, "pumping": 0.5}   # collection floor


def keyed_matte(name, n):
    """Luminance key of a cleared plate crop: log2 luminance blurred 2 px (grain removed), soft
    ramp between the 55th and 75th percentile of the first frame."""
    import cv2
    import surrogate as sg
    src, transfer, first, cx, cy = sg.PLATES[name]
    y0, x0 = cy - H // 2, cx - W // 2
    frames = []
    if transfer == "linear":
        from cmr.analysis import read_exr
        it = (read_exr(str(src) % (first + i), ("R", "G", "B")) for i in range(n))
    else:
        from akcommon.editorial import decode
        info = decode.probe(src)
        rd = decode.FrameReader(info, width=None, hwaccel="none", start=first, count=n)
        it = (fr for b in rd.batches(4) for fr in b)
    lo = hi = None
    render = []
    for fr in it:
        fr = np.asarray(fr[y0:y0 + H, x0:x0 + W, :3], np.float32)
        if transfer == "slog3":
            fr = sg.slog3_to_linear(fr)
        elif transfer == "bt1886":
            fr = sg.bt1886_to_linear(fr)
        render.append(_render_proxy(fr))
        L = np.log2(np.maximum(fr @ np.array([0.2126, 0.7152, 0.0722], np.float32), 2 ** -9))
        L = cv2.GaussianBlur(L, (0, 0), 2.0)
        if lo is None:
            lo, hi = np.percentile(L, [55, 75])
        t = np.clip((L - lo) / (hi - lo), 0, 1)
        frames.append((t * t * (3 - 2 * t)).astype(np.float32))
    return frames, render


def _render_proxy(rgb):
    from cmr.checks.inputs_stability import RENDER_WIDTH
    if rgb.ndim == 2:
        rgb = rgb[..., None]
    return flicker.picture_lum(_shrink(np.ascontiguousarray(rgb, np.float32), RENDER_WIDTH))


def clean_set(cache, n, plates=True):
    cache = Path(cache)
    cache.mkdir(parents=True, exist_ok=True)
    out = {}
    names = [(f"syn_{k}_{s}", ("syn", k, s)) for k in ms.SCENES for s in (1, 2)
             if not (k == "static" and s == 2)]
    if plates:
        names += [(f"key_{p}", ("key", p, 0)) for p in ("farm", "city", "woman", "plate7")]
    for name, (src, k, s) in names:
        f = cache / f"{name}_{n}.npy"
        meta_f = cache / f"{name}_{n}.json"
        rf = cache / f"{name}_{n}_render.npy"
        if not f.exists() or not rf.exists():
            if src == "syn":
                al, meta = ms.scene(k, n=n, size=(W, H), seed=s)
                rend = [_render_proxy(a) for a in al]
            else:
                (al, rend), meta = keyed_matte(k, n), {"cuts": [], "kind": "key_" + k}
            np.save(f, np.stack(al).astype(np.float16))
            np.save(rf, np.stack(rend).astype(np.float32))
            meta_f.write_text(json.dumps({"cuts": meta["cuts"], "kind": meta["kind"]}))
        meta = json.loads(meta_f.read_text())
        meta["render"] = np.load(rf)
        out[name] = (np.load(f).astype(np.float32), meta)
    return out


def analyse(alphas, cuts, width, cfg_extra=None):
    """-> (regions, pumping, seconds) with the collection floor as thresholds."""
    cfg = flicker.FlickerCfg(scale=W / min(width, W), thresholds=dict(COLLECT), **(cfg_extra or {}))
    small = [np.clip(_shrink(a[..., None], width)[..., 0], 0, 1) for a in alphas]
    segs, cur = [], []
    for i in range(len(alphas)):
        if i in cuts and cur:
            segs.append(cur)
            cur = []
        cur.append(i)
    segs.append(cur)
    regs, pump, holds = [], [], []
    t0 = time.time()
    for s in segs:
        r = flicker.analyse_segment(s, lambda f: small[f], cfg)
        regs += r["regions"]
        pump += r["pumping"]
        holds += r["holds"]
    return regs, pump, holds, time.time() - t0


def render_split(holds, render):
    """(holds the render does not have, holds it has too), as the check's render test."""
    from cmr.checks.inputs_stability import RENDER_HOLD_RATIO
    keep, inr = [], []
    for h in holds:
        lums = [render[i] for i in range(h["before"], h["after"] + 1)]
        (inr if flicker.render_state(lums, h["run"], RENDER_HOLD_RATIO) == "holds" else keep).append(h)
    return keep, inr


def tracks(regs, kind, thr, cuts):
    rs = [r for r in regs if r.features["kind"] == kind and r.score >= thr]
    return core.link_tracks(rs, 1, sorted(cuts), pad=24)


def boxes_meet(b, mask):
    ys, xs = np.nonzero(mask)
    if not len(ys):
        return False
    x0, y0, x1, y1 = xs.min(), ys.min(), xs.max() + 1, ys.max() + 1
    return not (b[0] > x1 or b[0] + b[2] < x0 or b[1] > y1 or b[1] + b[3] < y0)


def judge(defect, regs, pump, truth, info, thr):
    """(found, best score of the planted kind on the truth)."""
    if defect in ("global", "spike"):
        sc = [r.score for r in regs if r.features["kind"] == "global" and r.frame in truth]
        best = max(sc, default=0.0)
        return best >= thr["global"], best
    if defect == "local":
        sc = [r.score for r in regs if r.features["kind"] == "local" and r.frame in truth
              and boxes_meet(r.bbox, truth[r.frame])]
        best = max(sc, default=0.0)
        return best >= thr["local"], best
    if defect == "soft":
        sc = [r.score for r in regs if r.features["kind"] == "soft" and r.frame in truth
              and boxes_meet(r.bbox, truth[r.frame])]
        best = float(np.median(sc)) if sc else 0.0
        hit = [r.frame for r in regs if r.features["kind"] == "soft" and r.score >= thr["soft"]]
        return len(set(hit)) >= 0.25 * len(truth), best
    if defect == "pumping":
        best = max((p["amplitude"] for p in pump), default=0.0)
        return best >= thr["pumping"], best
    raise ValueError(defect)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cache")
    ap.add_argument("--width", type=int, default=1024)
    ap.add_argument("--frames", type=int, default=48)
    ap.add_argument("--json")
    ap.add_argument("--sweep", action="store_true")
    ap.add_argument("--no-plates", action="store_true")
    ap.add_argument("--only", help="comma list of clean names")
    args = ap.parse_args()
    thr = dict(flicker.THRESHOLDS)
    clean = clean_set(args.cache, args.frames, plates=not args.no_plates)
    if args.only:
        clean = {k: v for k, v in clean.items() if k in args.only.split(",")}
    out = {"width": args.width, "frames": args.frames, "thresholds": thr, "clean": {}, "planted": [],
           "sweep": []}
    best_clean = {}
    secs, nfr = 0.0, 0
    for name, (al, meta) in clean.items():
        regs, pump, holds, t = analyse(al, meta["cuts"], args.width)
        keep, inr = render_split(holds, meta["render"])
        secs, nfr = secs + t, nfr + len(al)
        row = {"frames": len(al)}
        for kind in ("global", "local", "soft"):
            ts = tracks(regs, kind, thr[kind], meta["cuts"])
            row[kind] = {"tracks": len(ts), "per_frame": round(len(ts) / len(al), 4),
                         "best": round(max((r.score for r in regs if r.features["kind"] == kind),
                                           default=0.0), 2)}
            best_clean[(name, kind)] = row[kind]["best"]
        row["pumping"] = {"events": sum(p["amplitude"] >= thr["pumping"] for p in pump),
                          "best": round(max((p["amplitude"] for p in pump), default=0.0), 2)}
        best_clean[(name, "pumping")] = row["pumping"]["best"]
        row["hold"] = {"matte_only": len(holds), "reported": len(keep), "in_render": len(inr),
                       "best_px": round(max((h["expected_px"] for h in keep), default=0.0), 2),
                       "runs": [[h["first"], h["last"], h["expected_px"], h["change_ratio"]]
                                for h in holds]}
        out["clean"][name] = row
        print("CLEAN", name, json.dumps(row), f"{t / len(al):.3f} s/frame", flush=True)
    bases = [k for k in clean if k.startswith(("syn_move", "syn_sway", "syn_fast", "key_"))]
    kmap = {"global": "global", "spike": "global", "local": "local", "soft": "soft", "pumping": "pumping"}
    for name in bases:
        al, meta = clean[name]
        for defect in ("global", "spike", "local", "soft", "pumping", "hold", "near_hold"):
            for seed in (1, 2):
                try:
                    pa, truth, info = ms.plant(list(al), defect, seed=seed * 7 + len(name))
                except ValueError as e:
                    print("SKIP", name, defect, e)
                    continue
                regs, pump, holds, _t = analyse(pa, meta["cuts"], args.width)
                if defect in ("hold", "near_hold"):
                    keep, _inr = render_split(holds, meta["render"])
                    hit = [h for h in keep if set(range(h["first"], h["last"] + 1)) & set(truth)]
                    found, best = bool(hit), max((h["expected_px"] for h in hit), default=0.0)
                    margin = None
                else:
                    found, best = judge(defect, regs, pump, truth, info, thr)
                    margin = round(best - best_clean[(name, kmap[defect])], 2)
                row = {"base": name, "defect": defect, "seed": seed, "info": info, "found": bool(found),
                       "score": round(best, 2), "margin_vs_clean": margin,
                       "holds_reported": len(render_split(holds, meta["render"])[0]),
                       "other_kinds": sorted({r.features["kind"] for r in regs
                                              if r.score >= thr[r.features["kind"]]})}
                out["planted"].append(row)
                print("PLANT", json.dumps(row), flush=True)
    if args.sweep:
        amounts = {"global": [0.01, 0.02, 0.03, 0.05], "local": [0.05, 0.1, 0.2, 0.3],
                   "soft": [0.02, 0.03, 0.05, 0.08], "pumping": [0.02, 0.03, 0.05, 0.08]}
        for name in [b for b in ("syn_move_1", "syn_sway_1", "key_farm", "key_plate7") if b in clean]:
            al, meta = clean[name]
            for defect, amts in amounts.items():
                for amt in amts:
                    for extra in ([{}] if defect != "pumping" else
                                  [{"period": p} for p in (2, 3, 4, 6, 8, 12)]):
                        for run in ([None] if defect != "local" else [1, 3]):
                            try:
                                pa, truth, info = ms.plant(list(al), defect, seed=3, amount=amt,
                                                           run=run, **extra)
                            except ValueError:
                                continue
                            regs, pump, _h, _t = analyse(pa, meta["cuts"], args.width)
                            found, best = judge(defect, regs, pump, truth, info, thr)
                            row = {"base": name, "defect": defect, "amount": amt, **extra,
                                   "run": run, "found": bool(found), "score": round(best, 2)}
                            out["sweep"].append(row)
                            print("SWEEP", json.dumps(row), flush=True)
    out["seconds_per_frame"] = round(secs / max(nfr, 1), 4)
    print("s/frame (clean set)", out["seconds_per_frame"])
    if args.json:
        Path(args.json).write_text(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
