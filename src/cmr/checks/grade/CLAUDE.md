# grade.flicker (v1 prototype, 2026-12-02)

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

## Method
1. Both movies decoded in lockstep at `width` (high 960, fast 480; box via akcommon decode).
2. Per tile (`tile` high 32, fast 16 working px) and channel: g = ln(mean render / mean
   reference) over usable pixels (reference luma >= 0.03, no channel >= 0.97 in either picture;
   tile needs >= 50 % usable). Also per tile: usable share, ln reference luma mean / std /
   log-mean, ln per-channel reference means.
3. Global grade G[frame] = median of g over tiles; local residual r = g - G (a grade animation,
   dissolve or whole-frame jump is not local flicker).
4. Per start frame and run k = 1..`max_run`: the run's residual must lie beyond BOTH anchors
   (frames before and after) for every frame of the run (signed excess; best k kept per tile).
   Not judged: tiles whose reference jumps beyond its own anchors by > `ref_guard` (0.03 ln: a
   light, a flash: source content), whose usable share jumps by > 0.05, and the limit rises with
   the reference's content change: |excess| >= local threshold + 0.2 x max(ln-luma, per-channel
   ln-mean change between run and anchors) (under a nonlinear grade a tile's ratio moves with
   its content).
5. Tiles above the threshold -> 8-connected components -> `comp.core.Region` (bbox in render
   native px) -> `comp.core.link_tracks` (step 1, never across a cut) -> `comp.core.select`
   (`budget` per shot). Global: the same test on G (`thresholds.global`), reference median
   ln-luma must not jump (> ref_guard).
6. Findings: `flicker_local` / `flicker_global` (WARN default), `over_budget` INFO, `summary`
   (PASS when nothing found) with the per-frame global grade series (ln R, G, B).
   evidence[0]: bbox, raster [W, H], score (excess in %), features {sign, run_frames, channel,
   tiles, gain_change_pct}. `grade.*` counts as a picture check for waivers (spatial waivers).

Params: `thresholds {local 0.02, global 0.015}` (ln), `budget` 10, `width`, `tile`,
`max_run` 3, `ref_guard` 0.03, `use_cuts` true. Not in any stock profile or template.

## Validation (surrogate, array level, no encode)
Reference = 18-24 frames of three cleared Artlist clips at 960 px (a walking woman, a night
street with car lights, a city street; LOG clips given a simple display contrast); render =
reference through a nonlinear grade (power 0.9, warm balance) with a slow +8 % gain animation,
plus a planted soft blob (r 7 % of width), a luma key (qualifier 0.35-0.55 inside a soft
window), a 1-frame whole-frame gain jump, or sinusoidal pumping (period 6) of the blob.
Numbers from `tests/grade/validate.py` (2026-12-02, final code; 3 clips per cell):
- local blob: 3/3 clips found at >= 3 % gain for runs of 1, 2 and 3 frames; 0/3 at <= 2 %.
- luma key: 1/3 at 3 % (runs 1-2; 0/3 for a 3-frame run), 2/3 at 5 % (missed on the night
  clip: few pixels inside the qualifier); 1 false-positive region in 45 key runs.
- global jump: 3/3 at >= 2 %, 0/3 at <= 1.5 %.
- pumping (as local events): 0/3 at 4 % peak-to-peak, 3/3 at 8 %.
- controls: clean graded render and a light flickering in BOTH: 0 findings on all 3 clips
  (the night clip gave single-tile false positives from moving headlights until the colour/
  luma content-change term was added). Cut: covered by the smoke gate (segments split).
Smallest detected magnitude: about 3 % local, 2 % global.

## Real-file sanity run (not NDA; ProRes LT 1080p 23.976, 1466 frames, 20 shots)
65 s wall incl. the ffmpeg pass (fast cpu mode, 12 threads, high quality = 960 px, every frame). 693 tracks, 133
reported (budget 10 per shot), 5 global; scores 1.5-146 % (median 9 %); B channel most often.
Spot check of the top finding (frames 663-664): fast-moving dark hair over a strongly
re-coloured background, no visible key flicker: a MOTION + NONLINEAR GRADE false positive.
**Verdict: v1 is not usable on real graded material yet** (it is a prototype; the surrogate's
grade is far milder than a real one).

## Known limits / next steps
- Tile-mean ratios move with content under a nonlinear grade (contrast, saturation, hue
  keys): fast motion produces false flicker. Next: compare against flow-warped anchors (as
  inputs.matte_stability does), or fit a per-tile/per-shot grade curve (render = f(reference))
  on the anchors and test the run's residual against it, instead of mean ratios.
- A key covering more than half the tiles moves the median (global) and shows the rest as
  opposite local flicker.
- No pumping kind (periodic flicker shows as repeated local events, amplitude >= ~8 % p-p).
- Movie renders only; display-referred both sides assumed.
- Shot-to-shot colour consistency for shots from the same source clip (not built): the job
  edit via `JobInputs.read_edit()` gives `EditEvent.names` (akcommon editxml.py:60) and `src_in`/`src_out`; group events by source clip
  name, take per-shot render-vs-reference fits (offline/fit.py style) and compare the fits
  within a group.
