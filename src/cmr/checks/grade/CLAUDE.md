# grade.flicker (v3 prototype, 2026-12-02)

Localised grade flicker that the render has and the edit reference does not: a grading key or
window that jumps for 1..3 frames. Code: `core.py` (arrays, numpy + OpenCV), `check.py`
(plumbing). Tests: `tests/grade/` (smoke gates, one slow end-to-end; `surrogate.py` and the
sweep `validate.py` on cleared stock clips, `CMR_COMP_STOCK`).

## Inputs
- Render: a MOVIE (display-referred; `media_kinds = ("file",)`, EXR sequences not supported in v1).
- `inputs.offline` = the edit reference (REQUIRED, else SKIPPED): same timeline, frames 1:1 after
  its `offset` (render frame = offline frame + offset), display-referred, base grade only (no
  keys). Movie or image sequence (sequences via `offline.pipeline.offline_copy`).
- `inputs.edit` (optional, used when given): cuts; analysis never crosses a cut
  (`CompCheck.cuts`, the same logged handling as comp.*).

## Method (v2, 2026-12-02; v1 = tile-mean ratios, replaced: see "v1 history")
1. Both movies decoded in lockstep at `width` (high 640, fast 480); `tile` 32 / 24 working px.
   Rolling window of 2 x max_run + 1 frames per shot (never across a cut).
2. For every frame m and anchor a with |a - m| = 1..max_run: DIS flow (preset FAST, 8-bit luma)
   on the REFERENCE m -> a (the reference has no grade flicker, so the flow is not bent by the
   defect); anchor reference and render warped onto m (`comp.core.warp`). Pixels used: target
   inside the frame (`comp.flicker._inside`), flow <= `max_motion` 3 % of the width per frame of
   distance, warped reference = m's reference within `match` 0.015 per channel (occlusions, flow
   failures and changed content out), not clipped (0.97), reference luma >= 0.03.
3. Per tile a grade curve on the warped anchor pairs: render_c = f_c(1, R, G, B, R^2, G^2, B^2,
   x, y) (least squares, ridge 1e-3 x n; the position terms absorb a window edge inside the
   tile). Residual of m: ln((sum render + floor n) / (sum f(reference) + floor n)) over the same
   pixels, `floor` 0.02 (dark floor: deep shadows are not large ratios).
4. Run test: run n..n+k-1 is flicker when every run frame's residual against anchor n-1 AND
   against anchor n+k has the same sign and >= the threshold (excess = the smallest |.|). A
   frame next to a flicker frame is not flagged (its residual against the clean anchor is ~0).
5. Global: the same test on the per-(m, a) median over tiles (`thresholds.global` 0.015); when
   it fires, the local test runs on residual - median, else on the ABSOLUTE residual: a key over
   > 50 % of the frame no longer shifts the reference level of the other tiles (it then reads
   as `global`, which is the right report for most of the frame).
6. Tiles above `thresholds.local` 0.02 -> 8-connected components -> `comp.core.Region` ->
   `link_tracks` (step 1) -> `select` (`budget` per shot). Findings `flicker_local` /
   `flicker_global` (WARN), `over_budget` INFO, `summary` with the per-frame median residual
   against the previous frame (ln R, G, B). Evidence: bbox, raster [W, H], score (%), sign,
   run_frames, channel, tiles, gain_change_pct. `grade.*` = picture check for waivers.

Params: `thresholds {local 0.02, global 0.015}`, `budget` 10, `width`, `tile`, `max_run` 3,
`match` 0.015, `max_motion` 0.03, `use_cuts` true. Not in any stock profile or template. v3 knobs (`lo_render` 0.05,
`max_shear` 0.5, `shear_grow` 3, `noise_k` 6) are `GradeCfg` constants, not profile params.
Cost: ~0.14 s per frame single-threaded at 640 px (6 flows + 6 batched fits per frame).

## v3 guards (2026-12-02, on top of the v2 method)
Diagnosis on the real file first: the v2 top finding at frames 747-748 was NOT the hair: its tile
sat at the left frame edge in a flat area the render had CRUSHED to near black (reference 0.11,
render G 0.009 -> 0.021 -> 0.008 over ~5 frames, ratio x2.3, +0.012 code value): a soft key next
to fast motion spills into a crushed shadow, a huge ln ratio of an invisible change. The frames
are in sync (render vs reference p99 fit error 0.08 at offset 0 vs 0.22-0.35 at +-1).
1. `lo_render` 0.05: a pixel is judged only when the RENDER luma (display code) is >= 0.05 as
   well as the reference (`lo` 0.03). Removed the 734-754 findings on its own (11 -> 0 regions).
2. Shear guard (`shear()`): pixels where the reference flow's spatial gradient (sum of the four
   |d flow/dx|, |d flow/dy|, per frame of distance) > `max_shear` 0.5, grown by `shear_grow` 3 px,
   are not used: motion boundaries and non-rigid motion (hair, a fast hand) where motion blur
   mixes colours and spatially softened keys see a different neighbourhood. A uniform pan has no
   gradient. 0.25 / 6 px cost detection (city blob 5 % 2-frame missed): 0.5 / 3 px keeps it.
   On frames 170-196: v2 19 regions (top 10.5 at 184) -> 8 with the dark gate -> 2 (max 2.84).
3. Per-shot noise floor (`local_threshold`): local threshold = max(`thresholds.local`, `noise_k`
   6 x 1.4826 x MAD) of the residuals against the previous frame (per-frame median removed) over
   the segment. Clean surrogate segments stay at 0.02; real shots 0.022-0.025. `analyse_segment`
   returns it as `threshold`.
Tried and dropped: a neighbourhood match test (mean |warp error| over 9-17 px below 0.005-0.008)
did not remove the real false positives.
Surrogate additions: `surrogate.add_mover` (textured disc crossing at 6..40..6 px/frame, 8-sample
motion blur) and `grade(..., soft=True)` (luma and hue keys softened by a 4 px Gaussian), sweep
kinds `blur` and `blur_soft`. NOTE: v2 already gives 0 FP on them: they do not reproduce the
real-file mechanism (the real one needed the crushed shadow); kept as regression controls.

## Validation v3 (same sweep, 4 clips, 2026-12-02)
Detection unchanged from v2: blob 3 % 1-frame 4/4, 2-3-frame 0/4; 5 % 4/4 every run; key 3 %
3/4, 2/4, 1/4 (1/2/3 frames), 5 % 3/4 (night clip missed), global 2 % 2/4 (v2 1/4), 3 % 4/4,
pump 8 % 4/4, 4 % 0/4. FP: clean 0, blur 0, blur_soft 0 on all clips; light-in-both 28 -> 0 on
the night clip, 3 on the fast pan (v2 3), i.e. 31 -> 3 total; mild grade on the night clip
13 -> 10; 1 FP region per 5 % key run on the fast pan (as v2); global plants leave 3-6 local FP
regions (v2 2-9).

## Real file v3 (v07 and its re-grade v07b, same edit reference; 1466 frames, 20 shots)
Tracks 114 (v2) -> 46 on both v07 and v07b; 39 findings each (`--max-findings 0`; budget 10
per shot, 7 over budget), all local, scores 2.0-4.7 % (median 2.55), shots 2 (10), 3 (5), 5 (10),
6 (2), 8 (7), 10, 15, 17, 18, 20 (1 each). Top: 1288-1290 dip R 4.7 % [768, 0, 576, 192];
561-562 up B 4.46 %; 531-532 up B 3.99 %; 96 and 94 up B 3.8 %; 545-547 dip B 3.56 %. The
fast-motion tops of v2 (184 hand, 747-748) are gone. v07 and v07b give the SAME findings with
the same scores (to 0.05 %), incl. shot 15 (1146-1147, 3.26 %, next to but not on the halo):
grade.flicker does not separate the halo version. Runtime 279-325 s wall per `cmr check`
(two runs at once plus other load; v2 alone 235 s). Not yet eye-checked by the user.

## Halo ground truth (v07 vs v07b, 2026-12-02)
The colourist found a key that left halos in v07 and replaced it in v07b. Numerically (960 px,
`v07 - v07b`): 9 of 20 shots changed at all (exactly 0 elsewhere): small grade tweaks of
0.004-0.007 mean |d| in 8 shots and the halo shot 15 (frames 1107-1154): mean |d| 0.013, peak
0.127, 44 % of tiles > 0.01; v07 BRIGHTER: by distance from strong reference edges (95th pct
Sobel) signed +0.033 at the edge, +0.021 at 2-8 px, +0.016 at 16 px, +0.008 at 32 px, ~0 at 64 px
(960-px units: a broad glow ~60-120 native px, not a thin line); in time the hottest tiles ramp in
over 1111-1119 to +0.11, hold, dip for 2 frames (1141-1142: +0.07, +0.03) and end by 1150 (it
follows the subject: tiles move).
- grade.flicker does NOT see it: excess in the changed area <= 0.013 (v07) vs <= 0.015 (v07b),
  no finding in shot 15 on either version (the halo is steady and travels with the subject).
- Halo measure, tried: residual of the render against ONE per-frame quadratic RGB grade fit of
  the reference (no position terms), smoothed (Gaussian 5 px at 960), 99.5th percentile within
  2-32 px of strong reference edges, max over 4 frames per shot ("band"): v07 shot 15 = 0.09,
  v07b shot 15 = 0.04, every other shot of both versions 0.02-0.06. Ranks #1 of 40 shot-versions,
  1.5x above the next. With per-96-px-tile fits the halo is absorbed (band ratio 7.4 vs 5.6, rank
  ~9 of 40): the fit must be global per frame or per shot. Not built (one example, 1.5x margin).
, array level, `tests/grade/validate.py`, 2026-12-02)
Reference = 20 frames at 640 px of three cleared Artlist clips (walk, night cars, city) plus the
city clip with a synthetic 16 px/frame pan (2.5 % of the width per frame). Render = STRONG grade
(`surrogate.grade`): saturation +80 %, chroma rotated 20 deg, S-curve contrast, a constant soft
window (+15 % warm) and a constant luma-key secondary (cooler highlights, lifted shadows), slow
+8 % gain animation; plants as in v1 (soft blob, luma key, 1-frame global, pumping period 6).
Found/total over 4 clips; FP = regions on frames without a plant:
- clean strong grade: 0 FP on all 4 clips (the target).
- local blob: 3 %: 4/4 for 1-frame runs, 0/4 for 2-3-frame runs; 5 %: 4/4 for every run length.
- luma key: 3 %: 3/4 (1 frame), 2/4 (2), 1/4 (3); 5 %: 3/4 every run (always missed on the
  night clip); 1 FP region per 5 % key run on the fast pan.
- global 1-frame jump: 1.5 %: 0/4; 2 %: 1/4; 3 %: 4/4; global plants also leave 2-9 local FP
  regions (the floor weakens the global median, so the local test is not de-globalised).
- pumping: 4 % p-p 0/4, 8 % 4/4, 0 FP.
- MILD grade (v1's) on the night clip: 13 FP; light flickering in both: 28 FP on the night clip,
  3 on the fast pan, 0 on walk/city. Night street lights + noise are the weak spot.
Target "3 % local / 2 % global, 0 FP on clean strong-grade controls" is met only for 1-frame
local runs and the clean controls; 2-3-frame runs need 5 %, global needs 3 %.

## Real-file sanity run v2 (same file as v1)
3 min 55 s wall for the whole `cmr check` (1446 frames judged, 20 segments from the XML; cpu-mode
fast, 12 threads available, the check itself is single-threaded). 114 tracks (v1: 693), 67
reported (budget 10 per shot); all local, scores 2.0-11.8 % (median 3.0 %; v1 up to 146 %).
Spot check of the top 2 (crops of render and reference): frames 746-749 (bottom left, hair flip)
and 184-188 (bottom centre, a hand moving fast): fast motion with motion blur, the crop-level
ratio changes smoothly, no visible flicker: FALSE POSITIVES. Motion-blurred areas pass the
match test (blur is smooth) but the blur mixes colours non-locally. Verdict: much quieter than v1
but still not trustworthy on real fast motion; the user's eye check is the reference.

## v1 history
v1 used per-tile ln(mean render / mean reference) with reference-change guards; on the strong
real grade it gave 693 tracks with scores up to 146 % (motion + nonlinear grade).

## Known limits / next steps
- v3 removes the two known real false-positive mechanisms (crushed shadow, fast motion); the
  remaining real findings still need the user's eye check. A key flicker inside a crushed
  shadow (render luma < 0.05) or on a motion boundary is not judged.
- Mild grade on the night clip still 10 FP regions.
- 2-3-frame runs need about 5 % (anchors 2-3 frames away match fewer pixels).
- Global sensitivity dropped to 3 % with the dark floor.
- Movie renders only; display-referred both sides assumed. No pumping kind (>= 8 % p-p as events).
- Shot-to-shot colour consistency for shots from the same source clip (not built): the job
  edit via `JobInputs.read_edit()` gives `EditEvent.names` (akcommon editxml.py:60) and `src_in`/`src_out`; group events by source clip
  name, take per-shot render-vs-reference fits (offline/fit.py style) and compare the fits
  within a group.
