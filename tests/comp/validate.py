"""Validate a comp.* detector on surrogates (numbers only; nothing is written but JSON).

    PYTHONPATH=src python tests/comp/validate.py CACHE_DIR --check comp.dark_fringe
        [--frames N] [--shots N] [--json OUT] [--threshold T] [--budget N] [--strength S]

Runs the check's own `frame_regions` (the code `cmr check` runs) on every surrogate shot
(bg plate, fg plate, seed, element gain) in three variants: clean, sharpened clean and the
check's planted defect, without and with the matte. Prints per-variant lines and a summary:
detection rate (planted shots with >= 1 selected track on the truth), precision (selected
tracks on the truth / selected tracks, planted shots), false positives per clean frame
(selected tracks on clean + sharpened shots / frames), score margin (best truth track minus
best clean/sharpened track of the same shot) and, final-only, the region pixel AUC (pixels of
regions scored by their region score, 0 elsewhere, vs the truth mask).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
import surrogate as S                                        # noqa: E402
from cmr import engine                                       # noqa: E402
from cmr.checks.comp import core                             # noqa: E402

SHOTS = [("city", "farm", 1, 1.0), ("farm", "woman", 2, 1.5), ("woman", "plate7", 3, 1.0),
         ("plate7", "city", 4, 1.0), ("city", "woman", 5, 0.25), ("farm", "plate7", 6, 1.0),
         ("plate7", "woman", 7, 2.0), ("woman", "city", 8, 0.6)]
PLANTED = {"comp.dark_fringe": "double_premult", "comp.bright_fringe": "missing_premult",
           "comp.spill": "spill", "comp.matte_chatter": "chatter", "comp.matte_holes": "holes",
           "comp.edge_sharpness": ("hard_edge", "soft_edge"), "comp.grain_mismatch": "grain"}


def auc(pos, neg):
    """Mann-Whitney AUC (ties averaged)."""
    pos, neg = np.asarray(pos, np.float64), np.asarray(neg, np.float64)
    allv = np.concatenate([pos, neg])
    _, inv, cnt = np.unique(allv, return_inverse=True, return_counts=True)
    order = allv.argsort(kind="mergesort")
    ranks = np.empty(allv.size)
    ranks[order] = np.arange(1, allv.size + 1)
    ranks = (np.bincount(inv, ranks) / cnt)[inv]
    return float((ranks[:pos.size].sum() - pos.size * (pos.size + 1) / 2) / (pos.size * neg.size))


def params(check, extra=None):
    p = {"threshold": 30.0, "budget": 10, "transfer": "linear", "use_mattes": True,
         "use_cuts": True, "matte_out": None}
    p.update(check.defaults)
    p.update(extra or {})
    return p


def run_variant(check, comp, use_matte, p):
    import cv2
    state = check.prepare(None, None, p)
    state.update(cuts=[], step=1)
    items = ((i, fr, [comp.alpha[i]] if use_matte else []) for i, fr in enumerate(comp.frames))
    allr = check.run_frames(items, state, p)
    regs, pos, neg = [], [], []
    for i in sorted({q.frame for q in allr} | (set(range(1, len(comp.frames) - 1)) if check.temporal
                                                else set(range(len(comp.frames))))):
        r = [q for q in allr if q.frame == i]
        t = comp.truth[i]
        td = cv2.dilate(t.astype(np.uint8), np.ones((5, 5), np.uint8)) > 0
        for q in r:
            q.features["hit"] = float(td[q.ys, q.xs].mean()) if t.any() else 0.0
        regs += r
        if t.any() and not use_matte:
            sm = np.zeros(t.shape, np.float32)
            for q in r:
                sm[q.ys, q.xs] = np.maximum(sm[q.ys, q.xs], q.score)
            rng = np.random.default_rng(i)
            pos.append(sm[t])
            negv = sm[~td]
            neg.append(rng.choice(negv, min(50000, negv.size), replace=False))
    groups = {}
    for r in regs:
        groups.setdefault(check.group(r), []).append(r)
    tracks = [t for g in groups.values() for t in core.link_tracks(g, 1, pad=check.link_pad)]
    a = auc(np.concatenate(pos), np.concatenate(neg)) if pos else None
    return tracks, a


def summary(rows, thr, budget):
    out = {}
    for matte in (False, True):
        det = n_pl = tp = sel = fp_clean = fr_clean = 0
        margins = []
        for r in (x for x in rows if x["matte"] == matte):
            tr = sorted((t for t in r["tracks"] if t["score"] >= thr), key=lambda t: -t["score"])[:budget]
            if r["variant"] in ("clean", "sharpened"):
                fp_clean += len(tr)
                fr_clean += r["frames"]
            else:
                n_pl += 1
                hits = [t for t in tr if t["hit"] >= 0.3]
                det += bool(hits)
                tp += len(hits)
                sel += len(tr)
                best_truth = max([t["score"] for t in r["tracks"] if t["hit"] >= 0.3], default=0)
                best_clean = max([t["score"] for x in rows if x["matte"] == matte and
                                  x["shot"] == r["shot"] and x["variant"] in ("clean", "sharpened")
                                  for t in x["tracks"]], default=0)
                margins.append(round(best_truth - best_clean, 1))
        out["matte" if matte else "final_only"] = {
            "detection_rate": f"{det}/{n_pl}", "precision": round(tp / sel, 3) if sel else None,
            "fp_per_clean_frame": round(fp_clean / max(fr_clean, 1), 3),
            "margin_best_truth_minus_best_clean": margins}
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cache")
    ap.add_argument("--check", required=True)
    ap.add_argument("--frames", type=int, default=6)
    ap.add_argument("--json")
    ap.add_argument("--threshold", type=float, default=None)
    ap.add_argument("--budget", type=int, default=10)
    ap.add_argument("--shots", type=int, default=len(SHOTS))
    ap.add_argument("--strength", type=float, default=1.0)
    ap.add_argument("--no-matte", action="store_true")
    args = ap.parse_args()
    import cv2
    cv2.setNumThreads(int(os.environ.get("OMP_NUM_THREADS", "4")))
    engine.load_checks()
    check = engine.REGISTRY[args.check]
    p = params(check)
    thr = p["threshold"] if args.threshold is None else args.threshold
    plates = S.load_plates(args.cache)
    planted = PLANTED[args.check]
    planted = planted if isinstance(planted, tuple) else (planted,)
    rows = []
    for bg, fg, seed, gain in SHOTS[:args.shots]:
        for variant in ("clean", "sharpened") + planted:
            comp = S.make_comp(plates[bg], plates[fg], variant, seed=seed, n=args.frames,
                               fg_gain=gain, strength=args.strength)
            for use_matte in (False,) if args.no_matte else (False, True):
                t0 = time.time()
                tracks, a = run_variant(check, comp, use_matte, p)
                dt = (time.time() - t0) / args.frames
                tl = [{"score": round(t.score, 2), "frames": len(t.regions), "bbox": t.bbox,
                       "hit": round(float(np.mean([q.features["hit"] for q in t.regions])), 3),
                       "feat": {k: v for k, v in max(t.regions, key=lambda q: q.score).features.items()
                                if k != "hit"},
                       "fac": max(t.regions, key=lambda q: q.score).factors} for t in tracks]
                rows.append({"shot": f"{bg}/{fg}/{seed}", "gain": gain, "variant": variant,
                             "matte": use_matte, "auc": a, "frames": args.frames,
                             "s_per_frame": round(dt, 3), "tracks": tl})
                top = sorted(tl, key=lambda t: -t["score"])[:4]
                print(f"{bg:6s}/{fg:6s} g{gain:<4} {variant:15s} matte={int(use_matte)} "
                      f"auc={a if a is None else round(a, 3)} tracks={len(tl)} top="
                      f"{[(t['score'], t['hit']) for t in top]} {dt:.2f}s/f", flush=True)
    s = summary(rows, thr, args.budget)
    print(json.dumps({"threshold": thr, "budget": args.budget, **s}, indent=1))
    if args.json:
        Path(args.json).write_text(json.dumps({"rows": rows, "summary": s, "threshold": thr}))


if __name__ == "__main__":
    main()
