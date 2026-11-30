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
lines already were. With a matte the model removes all three failure classes; its residual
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
