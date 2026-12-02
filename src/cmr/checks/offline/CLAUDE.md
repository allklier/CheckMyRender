# src/cmr/checks/offline - checks against the editorial offline (D36)

`offline.colour` (analysis tier, D39; job input `offline`, D38). Files: `colourspace.py`
(vocabulary, primaries, transfer functions, tone map, CIELAB; numpy), `fit.py` (robust fit,
neighbour rule, description, confusion naming; numpy, no media), `pipeline.py` (media:
akcommon editorial steps, sampling, verdicts), `check.py` (plugin, params, findings). Importing
the package imports no numpy. Tests: `tests/unit/test_offline_colour.py` (smoke + synthetic),
`tests/test_offline_colour_media.py` (slow, ~11 s: 4 synthetic shots, EDL cut points, shot 3
S-Gamut3.Cine-as-ACEScg: flagged 16.7 DE vs <= 0.28 DE, named; bad colour name = ERROR),
surrogate builder
`tests/offline/make_surrogate.py` (stock clips by path, never in the repo).

## Contract
- Requirements: modules numpy, cv2, torch, akcommon (+ the frame source's); input `offline`.
  Missing = SKIPPED with the install/input hint (analysis.AnalysisCheck). Unknown colour space
  name (offline `colour`, spec `video.working_space`, param `final_colour`) = ERROR
  "configuration error: unknown colour space ..." (raised in `taps()`, before the pass).
- The final = the file checked (EXR sequence or movie), holding the shots in cut order
  (conform / stringout of comps; handles allowed). The offline = record side, the final =
  source side (akcommon conventions).
- Findings: per breaking shot one finding at the profile severity (template sets WARN; a
  profile entry without `severity` is FAIL by the engine default), frames = the final's frames
  of the mapped part of the shot (handles excluded), message = which limits broke + plain
  numbers + named confusion. Unmapped / unaligned shots: SKIPPED with frames and reason. One
  PASS summary per run (always, also next to WARNs) whose evidence holds every shot's numbers
  (`kind: summary`: transform, thresholds, floor, mapping, job, shots[]). Whole-job note
  (`kind: job`) at `job_severity` (INFO) only when named (scene-referred offline only).
- Evidence per shot (`kind: shot`): shot (1-based offline order), offline_frames [in, out),
  final_frames [in, out), samples, frames, reg_error_px, masked_share, residual_share,
  neighbours {colour_de, stops, per [(DE, stops)], shots, reference_shot}, breaks
  [colour|exposure|fit], explain {none, exposure_only, balance, balance_gains, ranked [(key, DE,
  label)], best}, named, match {deviation, balance, best, best_error}, describe, fit (3x4),
  fit_residual_de, floor_de, mapping_notes. Numbers only (D34).
- Params (all optional): final_colour, threshold_de 2.5, threshold_stops 0.3, spread_factor 3,
  floor_factor 1, residual_factor 3, neighbours 2, frames_per_shot (high 8 / fast 3),
  analysis_width 640, name_ratio 0.6, name_max_de 2.0, named_factor 0.5, job_severity info.
  Quality: fast = 3 frames per shot (the final is still scanned completely for the mapping).

## Colour vocabulary and transforms (decided by this agent; for root D36)
- Names: aliases `rec709` (bt1886/bt709, display; the offline default), `acescg`, `aces`/
  `aces2065-1`, `acescct`, `slog3_sgamut3cine`, `slog3_sgamut3`, `lin_sgamut3cine`,
  `lin_sgamut3`, `lin_rec709`, `lin_rec2020`, `lin_p3d65`, `lin_awg3`, `lin_awg4`,
  `log3g10_rwg`, `lin_rwg`; generic `TRANSFER.PRIMARIES` (transfers linear bt1886 slog3
  acescct log3g10; primaries bt709 bt2020 p3d65 ap0 ap1 sgamut3cine sgamut3 awg3 awg4 rwg).
  The job schema's `colour` pattern already allows `.`; no `{transfer, primaries}` mapping
  form (it would need a schema change for no gain).
- The final's space: check param `final_colour` > spec `video.working_space` (new optional
  spec key, a job fact per D3) > default by kind: EXR sequence `acescg`, movie `rec709`. The
  source is recorded in the summary (`transform.final_from`).
- Comparison domain: linear light in the OFFLINE's primaries. Final: decode transfer (display
  finals: BT.1886 EOTF then inverse tone map), 3x3 to the offline's primaries (CAT02 between
  ACES white and D65). Offline: decode transfer; display offlines additionally through the
  inverse tone map (code > 0.97 or < 0.02 in any channel is not sampled). Distances: CIELAB
  DE76 of the TONE-MAPPED values (`Transform.view_lab`) for every offline kind, so numbers are
  comparable between display and log offlines.
- Tone map: Reinhard L/(1+L) per channel. Deliberately simple: only relative shot-to-shot
  changes are judged; it does not model the offline's real look (that is why the whole-job
  comparison is not used for display offlines, below).
- Sources, every constant (module docstring): ITU-R BT.709-6, BT.2020-2, BT.1886; SMPTE ST
  2065-1 (AP0); Academy S-2014-004 (ACEScg/AP1), S-2016-001 (ACEScct); Sony S-Gamut3.Cine/
  S-Log3 technical summary; ARRI LogC (AWG3) and LogC4 (AWG4) papers; RED REDWideGamutRGB/
  Log3G10 white paper (v3 curve, 0.01 offset); SMPTE EG 432-1 (P3); SMPTE RP 177 (NPM); CIE
  159:2004 (CAT02); CIE 15:2004 (CIELAB); Reinhard et al. 2002 (tone map).
- Verification of constants (2026-11-30): every primaries/white pair identical to
  colour-science 0.4.7 `RGB_COLOURSPACES` (an independent implementation citing the same
  documents; RecoverTheLUT's venv, not a cmr dependency); NPMs equal to 1e-10 (AWG3, RWG 4e-7:
  colour-science uses the published rounded matrices); `rgb_to_rgb` vs
  `matrix_RGB_to_RGB(..., "CAT02")` for all 100 pairs: max 1.3e-6; S-Log3, ACEScct, Log3G10
  encode/decode vs colour-science: identical (0.0); S-Log3(0.18) = 420/1023, ACEScct(0.18) =
  0.41359, Log3G10(0.18) = 0.33333. Unit tests pin two matrices from that run.

## Method (pipeline.py)
1. Offline cuts + overlay holdouts: akcommon `analyze_stringout` (StringoutParams(sha1=False),
   CPU). With `inputs.offline.edit`: shots from the edit (top track wins, edit frame 0 =
   offline frame 0; UNVERIFIED on real exports; a read error falls back to the picture cuts).
   Without an offline edit but WITH the job `edit` AND a configured offset (2026-12-02; without a
   configured offset the stringout stays, because it is what measures the offset): the offline's
   shots are the job edit's cuts shifted by the offset (`offline_shots_from_job_edit`: offline copy frame = render
   frame + final first number - offset - offline first number; the stringout's overlay ranges
   are kept); report `inputs.used` lists `edit`. Reason: on a real job the picture stringout
   found 28 shots where the edit has 20 (first cut 90 vs 77).
2. Final: every frame read once at 256 px wide, converted to offline code values: uint8 luma
   for the mapping and a lossless FFV1 copy (temp dir) for `analyze_stringout` (final cuts);
   with the job `edit`: `ctx.inputs.cuts()` instead.
3. `match.map_shots` (rank-equalised luma, colour-blind). Gap fill (`fill_gaps`): an offline
   shot left unmapped (a cut in the final not detected, e.g. a jump cut inside one take, as in
   the surrogate) is searched between its mapped neighbours with `match.fine_offset`
   (min_score 0.5); noted in `mapping_notes`.
4. Per mapped shot: `frames_per_shot` frames (usable frames, 2 frames from the ends, evenly
   spaced); offline at 640 px, final at the same pixel scale (<= 2 x 640); `align_frames`
   (final -> offline). Samples: inside the footprint, valid, not residual, not held out, box
   blur 5 px on both sides, local luma std <= 0.03 (TEXTURE_MAX: flat areas only; edges with
   sub-pixel misregistration gave 17 % of samples > 8 DE on a busy city shot before), offline
   not clipped, final > 0; up to 6000 per frame.
   Holdouts: text and burn-in always; `static_overlay` only while it covers <= 25 % of the
   frame (akcommon marked 65 % of a locked-off city shot as "static overlay").
5. Fit: 3x4 affine o ~ M [f, 1], least squares on residuals relative to the sample's offline
   luminance, Tukey biweight IRLS (c 4.685 x MAD). Fit residual = median DE of the offline vs
   its own fit. Noise floor: akcommon `noise.shot_floor` (src = final in offline code values,
   cell 1/255; residual = CIELAB of offline minus own fit; Euclidean = DE76), job floor =
   `combine_floors`.
6. Neighbour rule (`fit.neighbour_scores`): for shot s and neighbour n (up to `neighbours` each
   side) on s's OWN samples: exposure = median log2 luminance ratio of the final seen through
   M_n vs the offline (M_s); colour = 90th percentile DE after removing that exposure (gamut
   errors hit saturated colours; a median sits on the near-neutral majority). Shot score =
   LOWER median over neighbours (2 neighbours: must differ from both; 4: from 3). Reference for
   describe/explain = the neighbour at that lower median (a consensus matrix was contaminated
   by bad neighbours and named a clean shot once).
7. Limits: colour = max(threshold_de, spread_factor x lower quartile of all shot scores,
   floor_factor x job floor); exposure = max(threshold_stops, spread_factor x lower quartile);
   fit residual = residual_factor x median residual (>= 3 shots). Lower quartile, not median:
   with 3 of 7 shots planted the median rose to 2.3 and hid a planted shot.
8. Naming (`fit.explain`, `fit.name_confusion`): models applied in the FINAL's working space
   relative to the reference, each with a free exposure gain: exposure only, balance (per
   channel gains), and 2 x 9 gamut confusions (other primaries -> working: "footage used as
   working without conversion", D = M other->work; and working -> other: "converted as if it
   were other"). Named when best confusion error <= 0.6 x balance error, <= 0.35 x the
   deviation itself (EXPLAINS: small deviations are matched by something by chance) and <= 2.0
   DE; a runner-up within 25 % is listed ("or: ..."; S-Gamut3.Cine and AWG3 are close). D9
   refinement: a named shot is reported from `named_factor` (0.5) x the colour limit.
9. Whole job: consensus (element-wise median) of all fits vs the identity relationship, same
   explain; named only for a SCENE-REFERRED offline (display: the look dominates, see limits).
- torch runs single-threaded (torch 2.8 conda CPU build hit an INTERNAL ASSERT in boolean
  indexing inside akcommon's residual masks on 2 of 8 runs with more threads); a failing shot
  is SKIPPED ("analysis failed ... details in the log"), never the whole check.
- Needs akcommon >= 0.1.2 (installer pin): v0.1.1 alignment called the OpenCV-5-only
  `cv2.findTransformECCWithMask` and failed on cmr's OpenCV 4.12; cmr carried a stand-in
  (`ecc_compat`) until 0.1.2 fixed it upstream (removed 2026-11-30).

## Validation on the surrogate (2026-11-30)
Builder `tests/offline/make_surrogate.py`: 7 shots from three cleared stock clips (S-Log3/
S-Gamut3.Cine 4K ProRes x4, display Rec.709 4K x2, RED Log3G10/RWG x1), 50-frame cut ranges,
final = ACEScg EXR half/ZIP 1920x1080 with 6-frame handles (434 frames), offline = 960x540
H.264 crf 20 with a timecode burn-in, a "TEMP" text on 3 shots, 85 % reframes on 2 shots,
per-shot editorial balance (sigma 0.08 stop, 2 %), plus a look (+15 % saturation, x1.2) for the
display offline; the log offline (`slog3_sgamut3cine`) has no look. Planted (variant
`planted`): shot 2 S-Gamut3.Cine values used as ACEScg, shot 4 ACES2065-1 values used as
ACEScg, shot 6 +0.5 stop with R +8 % / B -6 %; `transfer`: shot 4 S-Log3 CODE values used as
linear ACEScg; `wholejob`: every shot S-Gamut3.Cine-as-ACEScg. Final cut between shots 6 and 7
(same take) is not detected by the stringout (d 1.55 vs 0.3 background): gap fill maps it.

Results, quality high (fast in brackets where it differs):

| variant | offline | flagged | false pos. | numbers (colour DE / stops; limit) | named |
|---|---|---|---|---|---|
| clean | rec709 | 0/7 | 0 | max 1.72 (fast 1.73) / 0.08; limit 2.5 | - |
| clean | slog3 | 0/7 | 0 | max 1.53 (fast 2.04) / 0.01; limit 2.5 | - |
| planted | rec709 | 3/3 | 0 | 15.4, 7.1, 6.0 + 0.61 stops; clean shots 1.5-2.3; limit 5.8 | SG3C (fast: AWG3, or SG3C), AP0; exposure shot not named |
| planted | slog3 | 3/3 | 0 | 7.95, 2.96 (via named limit 1.61; plain limit 3.22), 3.83 + 0.51 stops; clean max 1.53 | SG3C, AP0 |
| transfer | rec709 | 1/1 | 0 | 40.4 + 0.79 stops, fit residual 6.0 (limit 1.84) | none |
| transfer | slog3 | 1/1 | 0 | 30.0 + 0.77 stops, fit residual 4.9 (limit 3.18) | none |
| wholejob | rec709 | 0/7 | - | per shot identical to clean (+-0.05 DE) | job: not named |
| wholejob | slog3 | 0/7 | - | per shot identical to clean | job INFO: SG3C (0.82 vs balance 5.2) |

Re-run with akcommon 0.1.2 (native OpenCV 4 alignment instead of cmr's stand-in; high; clean
and planted, both offlines): same flags, names and zero false positives. Numbers moved by at
most 0.09 DE: planted rec709 15.36 / 7.02 / 6.00 + 0.61 stops (limit 5.71, was 5.85); planted
slog3 7.95 / 2.955 / 3.88 + 0.51; worst clean shot 1.71 (rec709, was 1.72) and 1.61 (slog3,
the reframed RED shot, was 1.53), so the weakest margin (ACES2065-1 on the log offline) is
1.8x (was 1.9x). Every judged shot still hits the 6000-samples-per-frame cap (48000 per shot).
Margins (planted / worst clean in the same run): SG3C 6.7x (rec709), 5.2x (slog3); AP0 3.1x
(rec709), 1.9x (slog3, the weakest: farm content is mostly low-saturation greens); exposure
0.51-0.61 vs <= 0.11 stops; transfer >= 17x.
Whole-job limit (D36 known limit), measured: the neighbour rule is blind to it by design. Job
vs declared spaces: display offline: 25.6 DE from identity vs 17.0 DE for the CLEAN job (look +
stand-in tone map alone), the true confusion ranks 4th of 18: not detectable, so not reported.
Scene-referred offline: 8.4 DE vs 1.06 (clean) / 1.59 (transfer variant), best = the true
confusion at 0.82 DE: reported as INFO.
Runtime (dev machine, `heavy` fast mode, other agents' jobs running; final 434 x 1080p EXR,
7 shots): high ~50 s = final scan 12 s (26-28 ms/frame read + convert), offline stringout 1-2 s,
per shot 4.4-5.3 s (8 frames: decode, align, sample, fit); fast ~31 s (3 frames, per shot
2.0-2.5 s). With torch multi-threaded (before the assert fix): 2.8 s / 1.2 s per shot.
Fast mode on all 8 variants: same flags, same false positives (none), same names except the
display-offline SG3C shot, named "ARRI Wide Gamut 3 ... (or: S-Gamut3.Cine ...)"; worst clean
shot 1.73 (rec709) / 2.04 (slog3) DE against the 2.5 limit (the tightest margin measured).
A UHD EXR frame reads in ~0.2 s (7.5x HD), so a UHD final scans at ~5 frames/s: about 90 s
per 434 frames.

## Image-sequence offlines and the frame offset (D38 addendum, 2026-11-30)
- `pipeline.offline_copy`: akcommon's decoder opens ONE path with `-i` (no image2 options:
  framerate, start_number), so an offline image sequence becomes a lossless FFV1 copy in a
  temp dir for the whole run: numbered symlinks 0..N-1 (a gap holds the previous frame, so
  copy frame k = number first + k), `ffmpeg -framerate FPS(final) -start_number 0 -i
  f%08d.ext -vf scale=W:H:flags=area,format=gbrp|gbrp16le -c:v ffv1`; width capped at
  max(2 x analysis_width, 256) = 1280 by default. JPEG: swscale's default BT.601 full-range
  matrix = JFIF (verified exact: a cv2 JPEG of RGB 180/200/40 decodes to 180/200/40 on 6.1.1
  and 7.1.1). 8-bit sources gbrp, others (16-bit PNG/TIFF, EXR) gbrp16le; EXR values clip to
  0..1. Code values are kept: `colour:` declares them (`lin_sgamut3cine` on an 8-bit JPEG =
  linear code values in 1/255 steps: coarse shadows; UNVERIFIED on a real job). Summary
  evidence `offline_source` {kind, pattern, first, last, missing, size, copy_size, pix_fmt}.
- Offset: per mapped shot, measured number offset = map index offset - offline first + final
  first (`measured_offsets`); `offset_verdict` uses CONFIDENT maps only (an unconfident map on
  flat content gave a bogus WARN in the template e2e test); one value only when all agree.
  Findings `kind: offset`: not configured -> INFO "measured +N"; configured and a confident
  shot differs -> `offset_severity` (WARN) naming shots and values; agreement -> nothing
  (numbers in the summary's `offset`). Prior: shots the pictures did not place get the
  configured offset (`place_by_offset`, noted on the map, `mapping.placed_by_offset`).
  Meaningful for an offline in sync with the render (one shot, or no extra handles); a
  stringout with per-shot handles has one offset per shot (test: +3, +9, +15, +21).
- Tests (`tests/test_offline_colour_media.py`, slow): JPEG sequence offline (`sh_ref1001.jpg`,
  no separator) with the edit: the confused shot still flagged and named, offset WARN for
  shots 2-4; a synced offline (every final frame, numbered 2001..): INFO -1000 when not
  configured, nothing when -1000, WARN when -999. Pass on ffmpeg 6.1.1 and 7.1.1.
- Real-case note: a single-shot comp has no neighbours, so offline.colour reports only the
  offset and (scene-referred offline, e.g. `lin_sgamut3cine`) the whole-job note.

## Shared pipeline, matte, content, per-shot INFO (D36 addendum, D42; built 2026-12-01)
Files added: `matte.py` (offline bars: detection, comparison, exclusion mask; numpy/OpenCV),
`content.py` (edge-match core; numpy/OpenCV). Checks in `check.py`: `offline.matte`,
`offline.content` (besides `offline.colour`).
- **Shared, cached pipeline** (`pipeline.prepare`): offline copy (temp dir kept for the run),
  matte detection, offline stringout + cuts, final scan, shot mapping, offset verdict; key =
  (render path, offline file/offset/edit, job edit, both colour spaces, analysis width, matte
  declaration, ignore regions); one entry (a new key cleans the old temp dir). Aligned frame
  pairs per shot are cached on it too (`shot_pairs`, key (shot, record frames, width)), so
  offline.colour and offline.content decode and align each shot once. Settings that change
  `frames_per_shot` between the two checks compute their own pairs.
- **Exclusions** for every offline comparison (alignment holdout, colour samples, content):
  akcommon text/burn-in holdouts (as before) OR detected bars OR declared bars (centred, from the
  declared aspect) OR `ignore_regions`; bars grown by 1 % of the height (the bar edge is a strong
  edge the render does not have). The union is used whatever offline.matte reports.
- **offline.matte** (`matte.detect`): 16 offline frames over the whole offline (image sequences
  read directly with OpenCV, EXR via OpenImageIO clipped 0..1; movies via akcommon decode) at
  640 px; a pixel is always-dark when luma < 0.06 in every sampled frame; a bar row/column has
  >= 60 % always-dark pixels (a burn-in in the bar covers less of the row: akcommon
  `detect_letterbox` uses the row MAX and stops at the burn-in, so it is not used: akcommon
  candidate); bars = runs from the frame edge, >= 1 % of the frame; picture aspect = picture
  width / height (square pixels). Dark everywhere = "not measurable" (INFO). Compare
  (`aspect_tolerance` 0.02 relative): declared {aspect} and detected within tolerance = PASS;
  declared `none` + bars, declared aspect + no bars, other aspect = WARN (profile severity);
  not declared = INFO naming what to add (the aspect snapped to a common value within 1 %:
  1.33 1.37 1.5 1.66 1.78 1.85 1.9 2.0 2.2 2.35 2.39). Cached per (offline file + mtime, width).
  Params: `analysis_width`, `aspect_tolerance`, `black`, `min_dark_share`.
- **offline.content** (`content.edge_match` per aligned pair, `pipeline.shot_content`): the
  render warped onto the offline raster in the offline's code values; usable = inside the
  render's footprint, akcommon `valid`, not excluded. Offline edges = strongest 20 % of the usable
  pixels' gradient magnitude (Sobel / 8 on luma blurred sigma 1), at least 0.01 code/px. Per
  16 px tile ZNCC of the high-pass luma (minus its Gaussian blur, sigma 3 px: a blurred-away
  element keeps its low frequencies, which matched at 91 % on an 18 % element before the
  high-pass); share = offline edge energy in tiles with ZNCC >= 0.5 / edge energy of the judged
  tiles (>= half usable), weighted over the shot's frames. Not aligned = share 0 ("could not be
  aligned: nothing of the offline found", WARN); offline shot not found in the render = WARN;
  no offline structure = SKIPPED. Verdict per shot: < `min_any_match` (0.15) WARN for every
  type; < `min_edge_match[type]` WARN; else PASS with the share. Shot type: job `job.shot_type`
  (set) else inferred (>= 2 `inputs.sources` = split_screen, else plain); message and evidence
  say which. Defaults `min_edge_match` {plain 0.85, split_screen 0.25, comp 0.25} (split/comp: generic,
  see "Generic split screens" below); plain
  calibrated below. Params: `final_colour`, `frames_per_shot`, `analysis_width`,
  `min_edge_match`, `min_any_match`, `ncc_min`, `edge_top`. Why a separate check and not a part
  of offline.colour: its verdict is a WARN by design while the colour against a display offline
  is informational, it is enabled per job on its own, and with the cached pipeline the cost of
  the split is nil.
- **offline.colour per shot** (D36 addendum): for a DISPLAY offline every judged shot without a
  break gets an INFO "final vs offline as declared (informational: a display offline may carry
  a grade)" with exposure, balance and saturated-colour change (`fit.describe` against the
  identity relationship; evidence `vs_offline`). A single-shot run never WARNs (no neighbours);
  multi-shot jobs keep the neighbour rule as built. Summary evidence gains `matte`.

### Validation (2026-12-01; tests/offline/make_source_surrogate.py, validate_source.py)
Offlines: 1280x720 JPEG q90, display BT.1886 with a look (+15 % saturation, x1.2, R +3 % /
B -3 %), numbered 1001.. = render 1009.. (offset +8), 2.39 letterbox (92 rows) with a frame
number + timecode burn-in in the bottom bar; variants 1.85 bars, no bars, and an offline made
from plate A alone (the editor's temp without the split). Renders as in source/CLAUDE.md.

| case | type (how) | content share | verdict |
|---|---|---|---|
| split clean | split_screen (inferred) | 0.997 | PASS |
| split, B colour confusions / grades / regrain | split_screen | 0.995-1.000 | PASS (colour is not content) |
| split, B repositioned x1.05 +40/+24 px | split_screen | 0.894 | PASS |
| split, B = same clip 60 frames later | split_screen | 0.937 | PASS (not detectable) |
| split, element blurred away on B (10 % of frame) | split_screen / comp (set) | 0.645 | PASS (> 0.5) |
| split, B = another clip | split_screen | 0.159 | WARN |
| split render vs offline of take A only | split_screen | 0.455 | WARN (< 0.5) |
| plain clean | plain (inferred) | 0.994 | PASS |
| plain, post blurred away (8 % of frame) | plain | 0.770 | WARN |
| plain, element blurred away (17 %) | plain (inferred / set) | 0.571 | WARN |
| plain, element blurred away (35 %) | plain | 0.384 | WARN |
| plain, same clip 130 frames later | plain | 0.942 | PASS (not detectable) |
| plain, another clip | plain | 0.0 (not aligned) | WARN |

Plain limit 0.85: clean 0.99, the smallest planted element 0.77 (margin 0.08 below, 0.14 above
clean); a same-setup other take (0.94) is not separable. (The split rows above were measured
at the first limit 0.5; superseded by the generic 0.25, next section.) Before the high-pass the same
plain variants measured 0.97 / 0.96 / 0.91 (a blurred element keeps its low frequencies).
offline.matte: 2.39 as declared PASS (detected 2.388), 1.85 as declared PASS (1.85), 1.85 vs
declared 2.39 WARN, no bars vs declared 2.39 WARN, 2.39 vs declared none WARN, undeclared INFO
"add inputs.offline.matte: {aspect: 2.39}"; the burn-in in the bottom bar never broke the
detection. offline.colour per shot (display offline, single shot): INFO only in every case
(exposure -0.07..+0.08 to -0.22 stops vs the offline's look), never WARN.

### Generic split screens (user decision 2026-12-01; tests/offline/make_element_surrogate.py)
Split screens vary (an actor replaced from another take; a region from another take refocused
and regraded to match; regions from small to most of the frame; more than two plates). Judging
the merge is the artist's and reviewer's job: for `split_screen` and `comp` offline.content only
has to stay QUIET on legitimate splits and catch GROSS problems (wrong shot, completely wrong
plate, no match). One generic limit for both types, 0.25, plus the floor 0.15; the per-type
distinction stays because plain shots need 0.85. No local (per-element) measure: a missing small
element is deliberately not caught. Surrogate: plate A farm (S-Log3), plate B a detailed foreground
clip, plate C city; 1920x1080, 40 frames; regions are irregular soft-edged moving blobs; offlines
are slap comps (hard seam, element 2/1 px off, no refocus/regrade), display look, 2.39 bars,
burn-in, +8, or plate A alone (an offline without the split).

| render (offline) | share | at 0.25 |
|---|---|---|
| actor element 5 / 12 / 25 / 50 / 70 % (slap) | 0.977 / 0.912 / 1.000 / 1.000 / 1.000 | PASS |
| actor 25 %, refined seam (slap) | 0.996 | PASS |
| refocused + regraded region 30 / 60 % (slap without refocus) | 0.977 / 0.983 | PASS |
| three plates, 2 x 12 % elements (slap) | 0.989 | PASS |
| half split (slap) / B graded / B read as ACEScg | 0.964 | PASS |
| actor 5 / 25 / 70 % vs plate-A-only offline | 0.924 / 0.610 / 0.347 | PASS |
| refocus 60 % vs plate-A-only offline | 0.498 | PASS |
| three plates vs plate-A-only / half split vs take-A offline | 0.560 / 0.460 | PASS |
| GROSS: whole render another shot (2-plate offline) | 0.0 (not aligned) | WARN |
| GROSS: half split, plate B replaced by another clip | 0.159 | WARN |
| GROSS: whole render = plate C (3-plate offline) | 0.586 | PASS (caught by source.colour's base rule) |

Clean false positives at 0.25: 0 of 16 variants (lowest legitimate share 0.347: the 70 % region
against an offline without the split, margin 0.10). Gross faults: 2 of 3 by content (margins
0.25 and 0.09 below the limit); the third (render = the plate of a small element) is structure
the slap offline partly contains and is caught by the base-plate rule (source.colour, base share
0.0). The old 0.5 would have WARNed 4 legitimate variants (0.35-0.46).

## Known limits / open
- Partial-frame confusion (one comp element in the wrong space) is outvoted by the robust
  whole-frame fit: not detected. Tile-wise fits are the next step if needed.
- Single-shot finals: no neighbours; the per-shot INFO (display offline) and the whole-job note
  (scene-referred offline). Colour errors of a single shot are source.colour's job (D41, needs
  the plates).
- Real offlines' per-shot grading spread is unknown: the surrogate uses 0.08 stop / 2 %; the
  quartile-based limits adapt, but calibrate on a real job before trusting the defaults.
- "linear S-Log3/SGamut3.Cine" offline of the original job was read as an S-Log3-ENCODED
  offline (`slog3_sgamut3cine`); a truly linear-light 8-bit offline (`lin_sgamut3cine`)
  is supported by name but not validated (8-bit linear quantisation).
- Mapping uses whole-frame descriptors; 85 % reframes mapped fine; stronger crops UNVERIFIED.
- Fast mode still scans every final frame (mapping); UHD finals cost ~0.2 s per frame.
- Offline edit placement (edit frame 0 = offline frame 0) and the job `edit` path: UNVERIFIED
  on real exports.
