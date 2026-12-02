"""Detection sweep for grade.flicker on the surrogate (array level). Prints per kind, amplitude
and run: found/total and false positives (regions on frames without a plant). Not a test.
Run: CMR_COMP_STOCK=DIR PYTHONPATH=src:tests/grade python tests/grade/validate.py"""
import itertools

import surrogate as S

AMPS = [0.01, 0.015, 0.02, 0.03, 0.05]
out = {}
for clip in ("walk", "cars", "city"):
    ref = S.clip_frames(clip, n=24)
    for kind, amp, run in itertools.chain(
            [("clean", 0, 0), ("light", 0, 0)],
            [(k, a, r) for k in ("blob", "key") for a in AMPS for r in (1, 2, 3)],
            [("global", a, 1) for a in AMPS],
            [("pump", a, 0) for a in (0.04, 0.08, 0.12)]):
        ren, r2, truth = S.make(ref, "clean" if kind == "light" else kind, amp=amp, run=run,
                                light_ref=kind == "light")
        regs, glob = S.detect(ren, r2)
        hits = [r.frame for r in regs] + [f for f, *_ in glob]
        if kind == "global":
            hits = [f for f, *_ in glob]
            fp = len(regs)
        else:
            fp = sum(1 for r in regs if r.frame not in truth) + len(glob)
        found = any(f in truth for f in hits) if truth else None
        out.setdefault((kind, amp, run), []).append((clip, found, fp))
        print(clip, kind, amp, run, "found" if found else ("-" if found is None else "MISS"),
              "fp", fp, flush=True)
print("\nsummary (kind, amp, run): found/total, fp")
for k, v in out.items():
    f = [x for _c, x, _fp in v if x is not None]
    print(k, f"{sum(f)}/{len(f)}" if f else "-", "fp", sum(fp for *_x, fp in v))
