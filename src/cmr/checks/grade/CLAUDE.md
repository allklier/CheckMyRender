# grade.flicker (v2 prototype, 2026-12-02)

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
`match` 0.015, `max_motion` 0.03, `use_cuts` true. Not in any stock profile or template.
Cost: ~0.14 s per frame single-threaded at 640 px (6 flows + 6 batched fits per frame).

## Validation v2 (surrogate, array level, `tests/grade/validate.py`, 2026-12-02)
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
- Fast motion with motion blur still produces false flicker (real file). Candidates: skip tiles
  whose reference flow magnitude or temporal blur is high; require the flagged region to be
  stable in place over the run (a key flicker does not travel with a moving edge); per-frame
  noise floor from the residual distribution of the shot.
- Night/low-light material with point lights is noisy (surrogate night clip).
- 2-3-frame runs need about 5 % (anchors 2-3 frames away match fewer pixels).
- Global sensitivity dropped to 3 % with the dark floor.
- Movie renders only; display-referred both sides assumed. No pumping kind (>= 8 % p-p as events).
- Shot-to-shot colour consistency for shots from the same source clip (not built): the job
  edit via `JobInputs.read_edit()` gives `EditEvent.names` (akcommon editxml.py:60) and `src_in`/`src_out`; group events by source clip
  name, take per-shot render-vs-reference fits (offline/fit.py style) and compare the fits
  within a group.
