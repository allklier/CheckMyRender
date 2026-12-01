# comp.* - comp edge defect detectors (D37)

Decisions: ../../../../CLAUDE.md (D3, D9 + refinement, D17 spatial waivers, D34, D35, D37-D39).
Check interface and analysis tier: ../../CLAUDE.md ("Check interface", "Analysis tier", "Job
`inputs:`", Waivers "Spatial waivers"). Surrogates and validation: ../../../../tests/comp/.

Package: `core.py` (numpy + OpenCV array code, no cmr imports: the validator runs the same
functions), `base.py` (`CompCheck`: params, transfer, optional mattes/cuts, frame loop, tracks,
budget, red matte, findings), one module per detector. numpy/OpenCV are imported only when a
check runs (system python without them: the checks register and are SKIPPED with the install
hint). Not in any stock profile: a job profile enables them (D3), e.g.

    extends: release
    checks:
      comp.dark_fringe: {}                       # WARN "check", threshold 25, budget 10
      comp.bright_fringe: {threshold: 30}
      comp.spill: {hues: [green], matte_out: /path/not/read/by/claude/redmatte}

## Common contract (every comp.* check)
- **Severity** `default_severity = "warn"` (new `Check` class attribute, engine uses it when the
  profile entry has no `severity`): hits are "check", never FAIL unless a profile says so.
- **Params** (`base.comp_params`, strict): `threshold` (score; default per check), `budget`
  (tracks per shot, default 10; shots from the job edit's cuts, else the file is one shot),
  `transfer` (`auto` | linear | bt1886 | srgb | slog3; auto = EXR linear, movie by the
  stream's transfer tag, untagged/bt709 = bt1886, i.e. 2.4 gamma), `use_mattes`, `use_cuts`
  (default true), `matte_out` (folder for the red matte; default none). Quality `fast` = every
  5th frame (analysis.FAST_FRAME_STEP), `high` = every frame.
- **Optional inputs**: mattes and edit are NOT `requires_inputs` (that would SKIP the check
  without them). `CompCheck.mattes()/cuts()` use them when given and record that in the new
  `CheckContext.used_inputs` list; the engine reports `requires_inputs + used_inputs` in
  report 1.6 `inputs.used`. Mattes given but OpenImageIO missing, or an edit whose rate
  differs (InputError): logged, run without (never SKIP/ERROR). A matte of another raster is
  resized (INTER_AREA) to the final. Several mattes: band distance = nearest band of any matte,
  model regions per matte.
- **Regions -> tracks -> findings**: per frame `frame_regions()` -> `core.Region` (bbox,
  pixels, raw score, features, factors, score = raw x product of factors). Components larger
  than 256 px are cut into 256 px tiles (`core.MAX_BOX`) so every box stays local. Tracks
  (`core.link_tracks`): a region joins the track whose last region (<= step frames earlier,
  same shot) has a box within `link_pad` 24 px; a track whose union box would exceed 3x its
  largest single box is closed (a defect moving far = several findings, spatial-waiver
  contract); never across a cut. Track score = median of its regions' scores. `core.select`:
  score >= threshold, best first, `budget` per shot; the rest = one INFO finding
  `over_budget` ("N more region(s) above the threshold beyond the budget").
- **Finding** (`base.evaluate`): message `check: possible <what> at x X, y Y (WxH px), score S
  (rank R, N frame(s))`; frame range = the track's first..last sampled frame; evidence[0] =
  `{kind, bbox [x,y,w,h] native px (union over the track), raster [W,H], score, rank,
  frames_hit, best_frame, source (picture | matte_model), features {raw measurements of the
  best region}, factors {every factor}, raw_score, transfer, mattes, cuts, threshold, budget,
  quality, tracks_total, over_budget}`. `kind` is the waiver locator (spill: `spill_<hue>`).
- **Red matte** (`matte_out`): `core.write_red_matte`: half-float RGBA EXR, R = A = 1 on the
  kept tracks' region pixels, 0 elsewhere (no picture content), one file per frame that has a
  flagged region, named `<check_id with _>.<render frame number>.exr` (EXR final: its own
  numbers; movie: file frame index). The assistant never reads it (D34).
- **Measuring domain**: linear light (EXR as stored; movies linearised by `transfer`), then
  log2 luminance (`core.stops`, floor 2^-9 linear). A dip/bump "below/above both sides" is
  invariant to any monotone transfer, so detection does not depend on the transfer; depths in
  stops and the premultiply depth limit assume linear light (a wrong `transfer` mis-scales
  them). Primaries are ignored (Rec.709 luma weights).

## comp.dark_fringe / comp.bright_fringe (`fringe.py`; built 2026-11-30)
Physics: a doubled premultiply gives C = a^2 F + (1 - a) B instead of a F + (1 - a) B, a
deficit a (1 - a) F. It dips BELOW BOTH SIDES only when the element is about as bright as the
background or brighter: the dip under the lower side is at most 1 / (4 q) relative for a side
ratio q >= 1 (`core.premult_depth_limit`; q = 1: 25 % = 0.415 stop; q = 4: 0.093 stop); an
element DARKER than the background gives no dip at all, only a darker, harder-looking
transition. A missing premultiply (straight colour comped as premultiplied) gives C = F + (1 -
a) B on the matte's support: a bump up to log2(1 + 1 / q) above the higher side (q = 1: 1 stop).
**Final-only method** (`core.fringe_regions`): black (dark) or white (bright) top-hat of log2
luminance, ellipse `kernel` 7 px (fringes narrower than 7 px); averaged by a Gaussian of
`line_sigma` 1.2 px (a line keeps its depth, grain averages out); z against the frame's own
distribution per luminance level (8 quantile bins, median and 1.4826 MAD: `core.null_z`; the
frame is the null, so grain and texture set the scale); hysteresis z >= 4 seeds, >= 2 joined
(grain otherwise splits a fringe into fragments), smoothed depth >= 0.04 stop; components
(8-connected after a 5 px closing), >= 40 px. Region raw score = median z (capped at 10) x
sqrt(px / 40). Factors: `clutter` (candidate density in a 31 px window over the region; an
isolated 3 px line ~0.12, texture higher: 1 / (1 + ((d - 0.12) / 0.12)^2)), `overshoot`
(median of the opposite top-hat within 2 px over the line core's depth: sharpening puts an
overshoot next to its undershoot; ratio <= 0.25 -> 1, >= 0.75 -> 0.05), `depth` (median
excess of the measured depth over the premultiply limit for the region's side ratio, + 0.06
stop slack: exp(-(excess / 0.1)^2); a natural deep line is not this defect).
**With a matte** (D9 refinement: context raises the score before the threshold):
`matte` factor on picture regions = x2 within 3 px of the partial-alpha band (0.02 < a <
0.98), falling linearly to x0.25 at >= 16 px (`core.matte_factor`); plus the premultiply
**model** (`core.premult_k`): F and B = the final's luminance just inside (a > 0.98) and just
outside (a < 0.02) by normalised Gaussian blur (sigma 4 px); on the band (0.1 < a < 0.9)
k = (C - a F - (1 - a) B) / (a (1 - a) F): correct over ~0, doubled premultiply -1, missing
premultiply 1 / a >= 1. 32 px blocks with median k <= -0.35 (dark) / >= +0.35 (bright) form
regions (`core.band_stat_regions`), raw = min(t, 10) x sqrt(px / 40) with t = |median k| over
its robust standard error (MAD, n_eff = px / 4), x2 matte gain; a model region absorbs picture
regions touching it (`core.merge_sources`, both scores kept). The model sees the defect
whatever the side ratio (also dark elements and elements darker than the background).
Defaults: threshold 25, budget 10 per shot.
**Validation** (2026-11-30, `tests/comp/validate.py --check comp.dark_fringe|comp.bright_fringe`,
8 surrogate shots x 6 frames at 1920x1080, cleared stock: farm (S-Log3 4K mov), city (BT.709
4K mov), woman (log 4K DNxHR, treated as S-Log3), plate_7 (EXR linear); 1920x1080 crops at
native resolution; element = a crop of another plate under a moving soft blob matte (soft
sigma 0.5-1.4 px, 2-6 px/frame, motion blur 5 sub-frames), element gains 0.25-2; variants
clean, sharpened clean (unsharp 0.8 / sigma 1 in a 2.4-gamma encoding) and planted; truth =
0.05 < a < 0.95 (dark) / 0.01 < a < 0.95 (bright), hit = >= 30 % of a track's pixels within 2
px of the truth). At threshold 25 / budget 10:

| | detection (shots) | precision | FP tracks / clean frame | margin best truth - best clean (8 shots) |
|---|---|---|---|---|
| dark, final only | 2/8 | 0.55 | 0.083 | -26 .. +28 (3 of 8 positive) |
| dark, with matte | 8/8 | 0.92 | 0.073 | +56 .. +110 |
| bright, final only | 6/8 | 0.90 | 0.073 | -29 .. +39 (6 of 8 positive) |
| bright, with matte | 8/8 | 0.92 | 0.0 | +78 .. +109 |

Pixel AUC of the final-only dip map vs the truth band: dark 0.44-0.88 (median 0.72), bright
0.56-1.0 (median 0.93). Sweep (dark final-only, threshold 10/20/30/40): detection 5/3/2/0 of
8, FP per clean frame 0.56/0.15/0.02/0. **Where it fails (final only)**: element darker than
the background (city/farm: no dip exists, physics; city/woman gain 0.25: dark element over a
busy bright city), busy plates whose natural thin dark lines (window frames, foliage gaps,
fences) are as deep as a fringe at q ~ 1 (they pass the depth limit) and outrank it; partial
fringes (the dip exists only where the side ratio allows, so a contour breaks into pieces).
Sharpened clean controls: no dark/bright hits at the default threshold except where natural
lines already were. The model also VETOES the x2 near-band boost of a picture region whose own band pixels read
clean (median sign x k < 0.175: factor 0.5, `core.MODEL_VETO`, feature `k_on_region`): a curved
high-contrast clean edge gives a small top-hat that the boost would otherwise lift over the
threshold (found on the synthetic gate; surrogate numbers unchanged by it). With a matte the
model removes all three failure classes; its residual
false positives come from a dark element (k divides by F) and busy backgrounds (F/B estimates).
Synthetic invariant gates (smoke): a clean premultiplied over gives no region >= 30 (with and
without matte, dark and bright), a doubled premultiply is found on the band with no region
off it, a missing premultiply is found as bright, a sharpened clean comp is not a dark fringe,
k medians clean ~0 / doubled ~-1 / missing >= 1.
**Runtime** (dev machine, 12 threads, cpu-mode fast): 1080p 0.16 s/frame final-only, 0.18 s
with matte; UHD 0.44 s final-only, 0.69 s with matte (2x2 tile of a 1080p comp); 4K ProRes 422
HQ decode to float RGB 0.07 s/frame (akcommon, CPU). No GPU needed.
**Known limits**: no motion cue (a fringe moves with the element, a natural line with the
plate): not built, tracked elements would defeat it anyway; dip depth assumes linear light;
one luminance channel (a premultiply error scales all channels alike); the bbox of a
whole-contour model region is the element's outline tile (<= 256 px); a 1 px fringe at a hard
(aliased) edge is narrower than the line averaging and loses depth.

## comp.spill (`spill.py`; built 2026-11-30)
Method (`core.spill_regions`): chroma excess maps in stops from linear RGB, green
`log2 G - (log2 R + log2 B) / 2` (+ green, - magenta) and blue `log2 B - (log2 R + log2 G) / 2`;
per hue a white (green, blue) or black (magenta) top-hat, ellipse 9 px, line-averaged
(Gaussian 1.2 px), z against the frame per luminance level, hysteresis 4 / 2, smoothed
excess >= 0.03 stop, regions >= 60 px. Raw = median z (cap 10) x sqrt(min(px, 2048) / 60).
Factors: `clutter` (ref 0.15), `edge` (share of the region within 3 px of a luminance edge
>= 0.08 stop/px; spill lives on edges: (share / 0.6)^2 capped 1), `pair` (complementary
ridge within 3 px over this one: chromatic aberration and sharpening of a coloured edge put
green/magenta or blue/yellow side by side; spill is one-sided; ratio <= 0.25 -> 1, >= 0.75 ->
0.05). With mattes: distance factor and the model (`core.spill_residual`: band chroma minus
the chroma of a F + (1 - a) B per channel; 32 px blocks with |median| >= 0.08 stop, per hue).
Params: `hues` (default green, blue, magenta), `z`. Default threshold 25. Evidence kind
`spill_<hue>` (waiver locator per hue).
Planted (surrogate): on the band 4 a (1 - a) blurred 1.5 px, x1.6 clipped: G x (1 + 0.3 w),
R and B x (1 - 0.1 w) (about 0.5 stop green excess at the peak); truth w > 0.15.
Validation at 25 / 10 (8 shots x 6 frames): final only 6/8 shots, precision 0.80, 0.125 false
tracks per clean frame, margins -11 .. +31 (5 of 8 positive), region pixel AUC 0.87-1.0; with
matte 8/8, precision 0.985, 0.01 false per clean frame, margins +60 .. +85. Fails (final only):
an element whose own interior is greener than the spill band (the band is then no ridge;
farm/woman), and a busy city plate whose window edges carry coloured ridges as strong as the
spill (city/farm, woman/city). Runtime 1080p 0.47 s/frame final only, 0.67 s with matte.

## comp.matte_chatter / comp.matte_holes (`temporal.py`; built 2026-11-30)
Common: each frame against its two neighbours, warped onto it with OpenCV DIS flow (preset
medium, on an 8-bit copy of log luminance box-reduced to 960 px wide, flow upsampled). The flow
is computed prev -> next and halved both ways (`core.mid_flows`): the frame under test is not
used, so its defect cannot bend the flow (computing flow from the middle frame let DIS
"explain" a hole away). **Novelty** = |L - nearer warped neighbour| (`core.novelty`): an
occlusion at a moving edge is seen in one neighbour, a transient in neither. `CompCheck.
run_frames` feeds triples of consecutive frames of one shot (never across a cut or a gap);
fast quality analyses every 5th middle frame but decodes all frames; first/last frame of a
shot have no verdict.
**Chatter** (`core.chatter_regions`): on edges (gradient >= 0.1 stop/px) z = novelty / grain
sigma (`noise_sigma`), averaged along the edge (Gaussian 2 px over edge pixels); hysteresis 5 /
2.5; regions >= 80 px; feature `disp_px` = novelty / gradient along the edge (edge
displacement). With mattes the model is the matte's own displacement on its band: alpha
novelty / alpha gradient with the MATTE's prev -> next flow (the final's flow mixes element and
background motion exactly on the edge measured), 32 px blocks with median >= 0.35 px. Default
threshold 25.
**Holes** (`core.holes_regions`): z = novelty (Gaussian 1.2 px) / grain sigma, hysteresis 5 /
2.5, regions >= 60 px; factors `edge` (edge share > 0.3 lowers, flow errors live on edges),
`compact` (fill of the box / 0.3), clutter in a 61 px window (ref 0.5: a hole is a filled
blob). With mattes: the matte dropping below BOTH warped neighbours by >= 0.15 where the
neighbours are > 0.9 (16 px blocks). Default threshold 32.
Planted: chatter = per-frame random low-order shape change (1.2 px) plus a whole-edge offset
(0.8 px) of the matte while the element's picture moves smoothly; holes = on 3 frames a soft
disc (12-30 px radius) of the matte reduced by 40-70 % inside the element.
Chatter validation at 25 / 10 (8 shots x 8 frames): final only 8/8 shots, precision 0.88, 0.031
false tracks per clean frame, margins +2 .. +29 (all positive), region pixel AUC 0.68-0.95; with
matte 8/8, precision 1.0, 0.016 false per clean frame, margins +38 .. +75 (with the final's
flow instead of the matte's own the matte model gave 0.3 false per clean frame). Weakest: the
dark element (margin +1.7). Not separable: a real fast non-rigid edge (cloth, hair) whose
motion is not linear over two frames reads as chatter. Runtime 1080p 0.13 s/frame, 0.18 with
matte.
Holes validation at 32 / 10 (8 shots x 8 frames): final only 4/8 shots, precision 0.89, 0.016
false tracks per clean frame; with matte 5/8, precision 0.86, 0.016. Misses: dark element
(gain 0.25) and the busy city plate (moving traffic and people are real transients: clean city
shots carry novelty regions at 30-33); margins final only -27 .. +51, with matte -40 .. +136.
Region pixel AUC 0.82-0.96. Runtime 1080p 0.17 s/frame, 0.19 with matte.

## comp.edge_sharpness (`surface.py`; built 2026-11-30; NEEDS MATTES)
Method (`core.sharpness_regions`): edge width sigma of an erf step = contrast (15 px window) /
(sqrt(2 pi) x peak slope), on unsmoothed central differences, at local slope maxima with slope
>= 0.12 stop/px and contrast >= 0.5 stop (`core.edge_width`); local reference = median of 64 px
block medians over 5 x 5 blocks, the matte band (<= 3 px) excluded (`core.width_reference`);
r = log2(width / reference), `hard` r <= -0.8 (seed -1.2), `soft` r >= +0.8. With mattes the
model: the matte's own edge width on 0.3 < a < 0.7 (1 / (sqrt(2 pi) x |grad a|)) vs the picture
reference, 32 px blocks with |median r| >= 0.8. Kinds `edge_hard` / `edge_soft`. Default
threshold 40. `requires_inputs = ("mattes",)`: SKIPPED without the job's mattes, because the
final-only measure found nothing: 0/16 planted shots at any threshold >= 15 (the planted
edges were measured, e.g. hard 0.7 px vs reference 2.0 px, soft 4.5-6 px vs 2 px, but per-pixel
widths are too noisy on grain and texture: region scores 8-12 vs plate-edge noise up to 17).
Validation with matte at 40 (8 shots x 8 frames; planted hard = soft sigma 0 and no motion
blur, soft = sigma 6 px): soft 5/8, precision 1.0, 0.016 false per clean frame; hard 0/8 (3/8
at threshold 30, with 0.055 false per clean frame). Why hard fails: the surrogate's CLEAN
mattes (sigma 0.5-1.4 px) are already harder than the 4K plates' edges seen at native
resolution (reference ~2 px), so hard vs clean differs by less than the measure's spread; the
clean comps themselves read as `edge_hard` up to 35. Misses (soft): shots with too few plate
edges for a reference (woman/plate7: no reference blocks), farm (soft foliage).

## comp.grain_mismatch (`surface.py`; built 2026-11-30)
Method (`core.grain_regions`): grain energy = log2 RMS of L - Gaussian(L, 1 px) over a 6 px
Gaussian window; expectation = the frame's median energy per luminance level (16 quantile bins
of the 6 px-smoothed level); r = energy - expectation; regions with r <= -0.8 (seed -1.2),
>= 1500 px, the top 0.25 stop of the frame's range (clipped) and the floor excluded. Raw =
median(|r| / 0.2, cap 10) x sqrt(min(px, 20000) / 1500), which SATURATES at 36.5 for any region
of >= 20000 px with |r| >= 2 stops (ranking among strong regions is then by tie). Only "less
grain than the plate" is detected (more grain = texture, not separable). With mattes: x2 for a
region inside an element (median band distance <= 40 px or median alpha > 0.5), x0.25
elsewhere; no inside/outside model (two plates' native grain differs legitimately: the model
gave 0.6 false regions per clean frame). Kind `grain_less`. Default threshold 34.
Planted: the element blurred (Gaussian 1.6 px: a grainless CG-like element); truth = a > 0.5.
Validation at 34 / 10 (8 shots x 8 frames): final only 7/8 shots, precision 0.87, 0.125 false
tracks per clean frame; with matte 8/8, precision 1.0, 0.156 false per clean frame (regions
inside CLEAN elements whose source plate has less grain than the background plate: a real
mismatch in the surrogate, not separable from the planted one). Final-only false positives:
large smooth low-noise areas of the BT.709 city plate (sky, facades: the delivery encode is
nearly grainless there). Region pixel AUC 0.57-0.96. Margins are 0 where both saturate.
Known limits: score saturation (raise `size_cap_px` / `z_cap` before tuning further); a
plate that is itself clean (denoised, CG) gives no expectation; defocus does not lower grain.

## Runtime (all detectors, dev machine, 12 threads, cpu-mode fast; UHD = 2 x 2 tile of a 1080p comp)
| check | UHD s/frame final only | with matte |
|---|---|---|
| dark/bright_fringe | 0.69 | 1.02 |
| spill (3 hues) | 4.8 | 4.1 |
| matte_chatter | 0.70 | 1.10 |
| matte_holes | 0.60 | 0.72 |
| edge_sharpness | (SKIPPED) | 0.67 |
| grain_mismatch | 0.32 | 0.33 |
Plus decode: 4K ProRes 422 HQ to float RGB 0.07 s/frame (CPU); temporal checks decode every
frame also in fast mode. Measured while another agent ran heavy jobs (numbers are upper-ish).
Spill is the slow one (three top-hats with a 9 px ellipse + many small components on busy
plates): use `hues: [green]` or quality fast. CPU only (OpenCV); GPU not needed so far.

## Root decisions proposed (for ../../../../CLAUDE.md, main thread)
- D37 as built: seven checks, analysis tier, WARN by default (`Check.default_severity`),
  optional mattes/edit (`CheckContext.used_inputs`), thresholds dark/bright/spill/chatter 25,
  holes 32, grain 34, sharpness 40 (sharpness requires mattes); budget 10 per shot.
- Mattes are what make the detectors reliable: with mattes every detector except hard edges
  reaches >= 5/8 detection at precision >= 0.86; from the final alone the dark fringe is weak
  (2/8: physics, no dip when the element is darker than the background).

## Program range and matte offsets (D38 addendum, 2026-11-30)
- Every comp.* check analyses only the PROGRAM range (`program_start`..`program_end`, D7): a
  slate frame read as a dozen soft "edges" in the template e2e test.
- Mattes pair through `MatteInput.pair` with the matte's `offset` (render = matte + offset).
- `inputs.matte_offset` (checks/inputs_offset.py; analysis tier, numpy + OpenImageIO; input
  mattes; off in stock profiles; default severity WARN): per matte, on `frames` program frames
  (6 high, 3 fast, evenly spaced), edge maps at `width` 512: render = gradient magnitude of
  log2 luminance, matte = gradient magnitude of the clipped alpha; score = cosine similarity;
  candidates configured (or 0) +- `search` (3); a sample counts only when every candidate has
  its matte frame; mean per candidate; measured = best when (best - second) / best >=
  `min_margin` (0.05) and best is not on the edge of the range. Findings: PASS confirmed,
  `mismatch_severity` (WARN) when configured differs, INFO measured (not configured), INFO
  not measurable (static matte, range edge, no usable frame or another matte raster).
  Evidence `kind: matte_offset` {centre, search, frames (render numbers), scores, best,
  runner_up, margin, measured, reason, configured, pattern, matte}.
- Measured: synthetic moving disc (synth.comp): planted offsets 1, 0, -2 (configured 1 / None
  / 0) all found, margins 0.30-0.43; a static matte = not measurable. Cost at 4096x2304
  (EXR, dev machine): 2.3 s with 3 samples, 3.3 s with 6. Real mattes: UNVERIFIED.
- Tests: tests/comp/test_matte_offset.py (smoke: `measure` on in-memory frames; slow: e2e with
  a 1-frame slate and a matte numbered one earlier: configured 1 PASS, none INFO +1, 0 WARN).
- `inputs.coverage` (checks/inputs_coverage.py, core check, no tier; user decision
  2026-11-30): one INFO finding per input (each matte, the offline) and run, frames = the
  program range, evidence `kind: coverage` {input, pattern, offset, picture, paired}: "N of M
  picture frames (offset +k)" or "frames A-B of C-D (offset +k)" when the paired frames are
  one run, then the unpaired frames as compact ranges ("... without a matte frame" / "... not
  in the offline"). Chosen as ONE dedicated check (not per comp check, not a run notice: run
  notices are for the input pick and raise the exit code; a finding at INFO does not). Mattes
  pair by `MatteInput.pair`, the offline by number - offset (a movie offline: file frames
  0..N-1 from cmr's probe + timeline). Never WARN/FAIL. Test: tests/test_inputs_coverage_media.py
  (matte shorter than the render, matte with a gap, full matte, gap without offset, JPEG
  offline with offset +2).

## inputs.matte_stability (D43; built 2026-12-01) - checks/inputs_stability.py + comp/flicker.py
Does a job matte flicker over time? Analyses each `inputs.mattes` entry ALONE (the render is
not decoded; analysis tier: numpy, OpenCV, OpenImageIO; `requires_inputs = ("mattes",)`, so
SKIPPED without mattes), over the render's PROGRAM range, frames paired by `MatteInput.pair`
(offset). Id in the `inputs.*` family (it judges an input, like `inputs.matte_offset` /
`inputs.coverage`; comp.* judge the final). Default severity WARN; off in stock profiles, on in
`templates/comp_job/profile_comp_qc.yaml`.
- **Segments**: consecutive render frames with a matte frame, split at the job edit's cuts
  (`CompCheck.cuts`, called unbound: same logging, never SKIP) and at matte gaps; a segment
  needs 3 frames; its first and last frame get no verdict.
- **Run test** (`flicker.analyse_run`): for every frame t and run length w = 1..`max_run` (3),
  the run t..t+w-1 is compared with its anchors p = t-1 and n = t+w, warped onto each run frame
  with the matte's own DIS flow p -> n (preset medium, on an 8-bit copy scaled to the matte's
  99th-percentile level so a fade keeps brightness constancy, box-reduced to 960 px), placed at
  the run frame's fraction tau. References = warped p, warped n AND unmoved p, n (a held frame
  of a stuttering plate equals an unmoved anchor: the stock city clip holds every 5 frames and
  read as 80 local flickers without this). Signed deviation = distance beyond ALL references
  (below all = dip, above all = pop, else 0: monotone changes are never flicker), reduced by the
  uncertainty = `consistency` (1.0) x (|warped p - k x warped n| + the flow's round-trip error
  |p - k x warp(n, F)| moved to the frame), k = the anchors' median opacity ratio (a fade is not
  uncertain); pixels whose flow source lies outside the frame or within half a tile of the edge
  are not judged (content entering across the frame edge). A run counts where every run frame
  deviates the same way (smallest magnitude). Per frame the best run length wins per pixel.
  Frames are compared on a 1 px Gaussian pre-blurred copy (bilinear warps of sub-pixel shifts
  blur fine hair texture; on the 384 px smoke matte that alone gave 5-6 % soft hits).
- **global**: median of a / warped anchor over pixels inside both anchors (> 0.1) with
  uncertainty < 0.05, against each anchor; same sign on both sides (and every run frame) =
  global change g (fraction), score = 100 |g| (percent opacity). Needs >= `global_min_tiles` (4)
  tiles of such pixels (a small element entering read as 2-5 % otherwise; a small element's
  pulse is `local`). The global part is divided out of the frame before the local test.
- **local**: signed deviation averaged at tile scale (Gaussian sigma = tile / 3.5; tile 64
  native px), hysteresis thr / thr/2 per sign, regions >= 0.25 tile; score = 100 x peak (percent
  alpha). Evidence `run_frames` = the run length that won (1-3), `sign` dip | pop.
- **soft**: w = 1 only, pixels whose anchors are both semi-transparent (0.05..0.95): distance
  to the NEAREST of the four references, each scaled to this frame's opacity level (anchor ratios
  rp, rn from the global step; for faint mattes from pixels > 0.02), so a fade, the frame's own
  global change and a flickering neighbour do not count; mean over the soft pixels near each
  point (share >= 0.15) at tile scale, NOT reduced by the flow uncertainty (`soft_unc` false: the
  uncertainty contains the anchors' own noise and hid planted noise completely); areas with a
  local finding are excluded. score = 100 x peak.
- **motion gate** (local and soft maps, per pixel before thresholding): x 1 / (1 + (m / m0)^4),
  m = largest 64 px block mean of the motion (|anchor flow t-1 -> t+1| / 2: the frame under test
  is NOT used; flows through it were bent by the flicker itself: a planted dip read as 108 px of
  motion) within `motion_reach` 8 % of the width, m0 = `motion_frac` 2 % of the width per frame;
  times a frame factor 1 / (1 + (p95 frame motion / 4 % width)^4) for frames in turmoil (DIS
  fails on a fast pan or a large element rushing through and reports SMALL flow there).
- **pumping**: opacity LEVEL series = cumulative log2 of the per-frame ratio to the warped
  previous anchor (motion-compensated, median); windows of 64 frames (hop 32), linear detrend,
  periodogram peak at periods 2..`max_period` (24) with >= 3 cycles; amplitude (percent,
  2^amp - 1) >= threshold and the peak (+- 1 bin) holds >= 40 % of the residual power; windows
  with the same period (+-25 %) merge. Global findings inside a pumping range are absorbed into
  it (`absorbed_global_frames`). Not painted in the red matte.
- **hold** (built 2026-12-01; user: a timing defect, its own kind, WARN unless it gives many
  false positives): per consecutive pair the SHAPE change `pair_change` = mean |a_t - k a_t-1|
  over pixels where either is > 0.05 (k = `level_ratio`: an opacity change or fade is divided
  out), on the pre-blurred working copies (series key `change`). `hold_candidates`: a run of
  pairs s..s+k-1 (k <= `max_hold` 4) whose change is < `hold_ratio` (0.2) x the reference =
  the smaller change of the pairs just before and after it (both >= `hold_min_change` 0.002
  alpha), capped by the 75th percentile of the pairs within `hold_window` (8) on either side
  (a 3-frame local dip next to normal motion inflated both neighbours and read as a 2-frame hold
  without the cap: 2 false holds in 20 local plants, 0 with it); maximal by construction
  (inside a longer run a neighbour pair is small); needs frame s-2 and s+k in the segment. Then `hold_motion` re-reads the 4 frames s-2, s-1 (held), s+k-1, s+k: DIS flow of the
  held frame back to s-2 (velocity before) and of the last repeat to s+k (velocity after), on
  the held frame's soft/edge pixels (0.05..0.95, else its support): 90th percentile of the
  speed before AND after >= threshold `hold` (0.1 % of the matte width per frame; 1.9 px at
  1920, 4.1 px at 4096; the median missed a moving element among mostly still key edges) and
  median cosine over the pixels moving >= that both times >= `hold_min_cos` 0.5 (a reversal
  has a still pair at its turning point). Score = expected motion in percent of the width. A still matte or still element is
  never a hold (no motion before/after). **Render test** (`hold_render`, default true): the
  render frames s-2..s+k are read 512 px wide (box) and compressed v / (1 + |v|) of the RGB
  mean (`picture_lum`); the same run test on the render's own changes with ratio 0.5
  (`render_state`): `holds` = the picture repeats too (a plate that holds frames): the matte
  follows it, no finding, listed in the summary (`holds_in_render`, matte frame ranges);
  `moves` / `still` (no render change at all) / `not read` (missing frame, or
  `hold_render: false`) are reported in the finding's `features.render`. Holds are ranked by
  score and capped at `budget` per matte (INFO over_budget, `what: hold`). Not painted in the
  red matte. A hold also leaves its mark on the flicker kinds: the catch-up frame after the run
  typically shows `soft` (synthetic plants) because the anchors then differ by two steps.
- **Hold validation** (2026-12-01, `validate_flicker.py CACHE --width 1024`, same 17 clean
  controls and 10 bases as above, 48 frames; planted `hold` = 1-3 exact repeats and `near_hold`
  = the same with 0.5 % alpha noise and a 1 % opacity change, 2 seeds each; "render" proxy:
  synthetic = the clean matte, keys = the unaltered plate):

  | set | holds (matte alone) | reported after the render test |
  |---|---|---|
  | 13 synthetic clean | 0 | 0 |
  | key farm / woman / plate7 clean | 0 | 0 |
  | key city clean | 2 (frames 38-41, 43-46; the clip is speed-ramped: 4 near-identical frames then a jump, the plate itself) | 0 (both "holds" in the render) |
  | 100 flicker plants (global/spike/local/soft/pumping) | 0 | 0 |
  | planted holds, synthetic move/fast/sway (24) | 24 | 24 (expected motion 3-70 px) |
  | planted holds, keys (16) | candidate on all 8 exact plants (checked) | 3 (city 1 exact; plate7 1 exact + 1 near) |

  Key misses are the direction gate, by design: on the farm and woman keys the moving key edges
  have no coherent motion (flowers, foliage, small walker; mean edge flow 0.1-0.2 px, the
  pixels above threshold point randomly: median cosine -0.8..-0.96 also between CLEAN
  consecutive frames), the city misses sit in the plate's own still stretch (no motion before
  the run), plate7 [15,16] cosine -0.27. So: a hold is found where the matte moves coherently
  (an element, a pan); a matte of jittering texture is not judged. Every planted hold also gives
  a `soft` region at the catch-up frame. Without the render test the city clip would give 2
  WARN holds (real in the plate). Default WARN kept (0 false holds on every clean control and
  flicker plant). Runtime: + ~6 ms/frame at width 1024 (pair change; clean set 0.165 -> 0.172
  s/frame) + per candidate 4 matte re-reads and 2 DIS flows (~0.6 s at 4K fast) + run + 3 render
  frames read 512 px wide (~0.38 s each for a 4096x2304 RGB half EXR: ~1.5 s for a 1-frame
  hold); candidates are rare (0-2 per 48 frames here).
- **Severity per kind** (user 2026-12-01): `kind_severity` {global, local, soft, pumping, hold}
  -> info | warn | fail (strict schema); default `{soft: info}` (soft is INFO until real ML
  mattes are measured); a kind not listed takes the check's severity (WARN). Summary and
  over_budget stay PASS/INFO.
- **Findings** (per matte): regions -> `core.link_tracks` per kind (step 1, cuts) -> `core.select`
  per kind and shot (`budget` 10); one WARN per track: message names the kind, size, matte frame
  numbers; frames = RENDER file frames (timecode = the render's); evidence[0] `{kind:
  flicker_global|flicker_local|flicker_soft|flicker_pumping, bbox (MATTE native px), raster
  (matte [W, H]), score, rank (by score / threshold), frames_hit, best_frame, matte_frames [first,
  last], features {sign, run_frames, peak_alpha, area_tiles, motion_px | opacity_change |
  period_frames, amplitude_pct, peak_share}, matte, pattern, offset, width, quality, thresholds,
  budget, cuts, tracks_total, over_budget}`; INFO `over_budget`; one summary per matte (PASS when
  nothing found, else INFO) with frames analysed, segments, largest global change, median
  soft-area jitter and the per-frame `series {frames, coverage (a > 0.5 share), mean, soft (0.05 <
  a < 0.95 share), ratio (to the previous frame), soft_jitter}`. Waivers: category waivers with
  a region (`waivers.media_kind` treats the check as a picture check; per-finding fingerprints
  would be of the render, and sequences cannot be fingerprinted yet).
- **Params**: `thresholds {global 2.0, local 6.0, soft 5.0, pumping 1.5, hold 0.1}` (percent;
  partial dicts merge), `kind_severity` ({soft: info}), `budget` 10, `width` (2048 high / 1024
  fast), `tile` 64, `max_run` 3, `max_period` 24, `max_hold` 4, `hold_render` (true),
  `use_cuts`, `matte_out`. Hold evidence: `{kind: hold, bbox (held frame's support), score,
  matte_frames, features {run_frames, held_matte_frame, expected_px, after_px, direction_cos,
  change_ratio, render}}`. Quality: flicker is a frame-to-frame event, so BOTH modes read every
  frame (sampling frames would turn a 1-frame dip into an unseen one); fast halves the working
  width.
- **Validation** (2026-12-01, `tests/comp/validate_flicker.py CACHE --width 1024 --sweep`;
  1920x1080 mattes, 48 frames each, cleared material only, numbers only). Clean controls:
  13 synthetic shots (`tests/comp/matte_synth.py`: static; soft disc + hair-like textured fringe
  moving 2-6 px/frame with 5-sample motion blur; entering across the frame edge at 12 px/frame;
  16-frame fade in and out; fast accelerating 25-40 px/frame; a cut; non-rigid breathing
  fringe) and luminance keys of the 4 cleared plates (farm, city, woman, plate7: 2 px blur,
  smoothstep between the first frame's 55th and 75th luminance percentile; real motion, large
  soft areas, real keyer jitter). Width 1024 (= fast; high-width spot checks below):

  | control | global tracks | local tracks | soft tracks | pumping |
  |---|---|---|---|---|
  | 13 synthetic (624 frames) | 0 | 0 (best 5.4, fast move) | 0 (best 4.8, fast move) | 0 |
  | key farm (flowers in wind) | 0 | 1 (9.3) | 20 (best 8.9) | 0 |
  | key city (stock clip holds every 5th frame + traffic) | 0 | 0 | 9 (10.9) | 0 |
  | key woman (fast pass-through, mean frame change 12x) | 1 (15.1) | 3 (42.5) | 1 (5.8) | 0 |
  | key plate7 | 0 | 0 | 11 (10.5) | 0 |

  Planted (2 seeds x 8 bases: move, sway, fast, 4 keys): global dips/spikes 5-20 % found 28/32
  (the 4 misses: the fast element had left the frame on the planted frame); local 1-3 frame dips
  (depth 0.3-0.6, radius 4-8 % of the width) 14/16 (misses: on the fast 25-40 px/frame element,
  motion gate), margins over the best clean local of the same base +3.9 .. +55 (lowest: key
  woman +3.9 / +9.8 against its own pass-through hits, key city +8.4); global margins >= +8.9
  except key woman (-3.5 / +3.5 against its 15.1 pass-through track); pumping (P 2-6, 8-14 % peak to peak) 16/16, amplitude = half the
  peak to peak; soft noise (sigma 0.05-0.2, 1.5 px correlated) on synthetic bases found at
  sigma >= ~0.15 (score 5.9-6.6), not at 0.1 (3.3-4.6); on keys not separable (their own jitter
  is 9-11). Sweep (smallest found, 4 bases incl. 2 keys, identical on all): global 2 % (score =
  depth; 1 % not), local 10 % alpha at tile scale for 1- and 3-frame runs (5 % not), pumping 3 %
  peak to peak at periods 3, 4, 12 and 5 % at 2, 6, 8 (amplitude threshold 1.5 = 3 % p-p),
  soft: synthetic sigma 0.08 not found (3.3).
  Native width (1920, like high on 1080p): global/local identical; soft more sensitive (sigma
  0.1: 4.8, 0.2: 8.2 vs 3.7 / 6.5) but key soft jitter as well (10-14).
  Thresholds set from this: global 2 (clean max 0 except the pass-through), local 6 (synthetic
  clean max 5.4), pumping 1.5 (clean max < 1), soft 5 (synthetic clean max 4.8 at 1024, 5.2 at
  1920: soft is the weakest kind; real keys exceed it with their natural jitter).
- **Runtime** (dev machine, 12 threads, cpu-mode fast; 4096x2304 half-float single-channel EXR,
  one moving element): fast (width 1024) 0.13 s read + 0.14 s analysis = 0.26 s/frame; high
  (2048) 0.16 + 0.62 = 0.78 s/frame. 1080p at 1024: 0.16 s/frame. CPU only.
- **Known limits**: flicker on an element moving faster than ~2 % of the width per frame, or in
  a frame in turmoil, is not judged (motion gate); a local dip within the motion distance of the
  element's own edge can be explained by an unmoved anchor; content within half a tile of the
  frame edge is not judged; soft-area flicker below ~15 % noise is not found, and real keys of
  grainy or fluttering material show soft findings (genuine jitter, not separable from flicker:
  read the summary's median soft jitter, raise `thresholds.soft` per job); a small element
  (< 4 tiles) has no global verdict (its pulse reads as local); pumping on part of the matte only
  is seen as repeated local runs (periods 2-6), not as pumping; pumping is not painted in the
  red matte. Real ML mattes: UNVERIFIED (thresholds need a real job).
- Tests: tests/comp/test_matte_stability.py (smoke: clean static/move/enter/fade/cut/sway give
  nothing; a 1-frame 10 % global dip found on its frame; a 2-frame local dip found as one run with
  the right box; soft noise and pumping found; nothing across a cut; no hold on clean static /
  move / enter / fade / fast / sway; exact 1- and 3-frame and near (noise 0.005) 2-frame holds
  found with run, held frame and motion; a still matte and a motion reversal are not holds; the
  render-state test; strict `kind_severity` schema; slow: `cmr check` end to end with offset,
  matte gap, red matte, report fields; category region waiver; two mattes: hold WARN with
  `render: moves`, soft INFO by default and WARN with `kind_severity: {soft: warn}`).
