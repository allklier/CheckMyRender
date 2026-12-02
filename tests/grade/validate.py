"""Detection sweep for grade.flicker on the surrogate (array level). Prints per kind, amplitude
and run: found/total over the clips and false positives (regions on frames without a plant).
Strong grade (surrogate.grade strong=True) unless noted. Not a test.
Run: CMR_COMP_STOCK=DIR PYTHONPATH=src:tests/grade python tests/grade/validate.py"""
import itertools
import time

import surrogate as S

AMPS = [0.02, 0.03, 0.05]
CLIPS = [("walk", 0), ("cars", 0), ("city", 0), ("city", 16)]     # (clip, pan px/frame)
out = {}
t0 = time.time()
for clip, pan in CLIPS:
    name = clip + (f"_pan{pan}" if pan else "")
    ref = S.clip_frames(clip, n=20, pan=pan)
    for kind, amp, run in itertools.chain(
            [("clean", 0, 0), ("clean_mild", 0, 0), ("light", 0, 0)],
            [(k, a, r) for k in ("blob", "key") for a in AMPS for r in (1, 2, 3)],
            [("global", a, 1) for a in (0.015, 0.02, 0.03)],
            [("pump", a, 0) for a in (0.04, 0.08)]):
        base = "clean" if kind in ("light", "clean_mild") else kind
        ren, r2, truth = S.make(ref, base, amp=amp, run=run, at=8, light_ref=kind == "light",
                                strong=kind != "clean_mild")
        regs, glob = S.detect(ren, r2)
        if kind == "global":
            hits = [f for f, *_ in glob]
            fp = len(regs)
        else:
            hits = [r.frame for r in regs] + [f for f, *_ in glob]
            fp = sum(1 for r in regs if r.frame not in truth) + \
                sum(1 for f, *_ in glob if f not in truth)
        found = any(f in truth for f in hits) if truth else None
        out.setdefault((kind, amp, run), []).append((name, found, fp))
        print(name, kind, amp, run, "found" if found else ("-" if found is None else "MISS"),
              "fp", fp, round(time.time() - t0), "s", flush=True)
print("\nsummary (kind, amp, run): found/total, fp")
for k, v in out.items():
    f = [x for _c, x, _fp in v if x is not None]
    print(k, f"{sum(f)}/{len(f)}" if f else "-", "fp", sum(fp for *_x, fp in v),
          "missed on", [c for c, x, _ in v if x is False])
