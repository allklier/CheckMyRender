# src/cmr/checks/source - checks against the source plates (D41)

`source.colour` (analysis tier: numpy, OpenCV; torch + akcommon only when a plate has to be
aligned; job input `sources`, D38/D41). Files: `colour.py` (numeric core: conversions,
ownership, global fit, confusion candidates, verdict; no media), `check.py` (sampling, the
alignment fallback, plugin, findings). The plate frame offset is measured by
`inputs.source_offset` (../inputs_offset.py, `measure_plate`). Coverage per plate:
`inputs.coverage`. Tests: `tests/unit/test_source_colour.py`, `tests/test_source_offline_media.py`;
surrogate: `tests/offline/make_source_surrogate.py` + `validate_source.py`.

## Job syntax
    job:
      shot_type: split_screen          # optional (offline.content, D42); else inferred
    inputs:
      sources:                         # EXR sequences: name.####.exr, name.%04d.exr, a frame, a folder
        - {file: plates/SHOT_E01_v000.####.exr, colour: lin_sgamut3cine, offset: 0}
        - {file: plates/SHOT_E02_v000.####.exr}      # colour: the render's working space
`colour`: the offline.colour vocabulary (offline/CLAUDE.md; unknown name = ERROR "configuration
error" before the pass). The render's space: check param `final_colour` > spec
`video.working_space` > default by kind (EXR `acescg`), as offline.colour. `offset`: render frame
= plate frame + offset (None = 0 for pairing; `inputs.source_offset` reports the measured value).

## Method
1. Samples: `frames` render frames (high 8, fast 3) evenly over the program range (slate etc.
   left out), read at `analysis_width` (640, box reduction). Each plate frame paired by number -
   offset, converted to linear light in the render's working primaries (transfer decoded,
   primaries converted with offline/colourspace.py; display spaces through BT.1886 + the
   inverse tone map as offline.colour does); the render decoded from its working transfer.
2. Ownership per 16 px tile (colour-blind): per plate, a per-tile fit of the render's log2
   luminance on the plate's, `misfit` = 1 - R^2. Owner = lowest misfit when <= 0.2
   (`own_max_unexplained`) and <= 0.5 x the runner-up's (`own_ratio`: two plates that both fit,
   e.g. a shared static background, are not decided); tiles without structure (render log-luma
   std < 0.05 stops) take the owner of the owned tiles around them (5 x 5 tiles, >= 80 % agree).
   Nobody owns comp elements, CG, seams: they are left out (`unexplained_share` in the summary).
   Log luminance per tile makes the decision exposure- and contrast-invariant, and gamut or
   transfer confusions keep the structure, so ownership does not depend on the error measured.
3. Alignment fallback: a plate owning < `min_share` (0.5 %) at identity framing is aligned with
   akcommon `align_frames` (plate -> render, tone-mapped views, torch single-threaded) and kept
   only when the transform is small (scale within +-10 %, shift <= 10 % of the width); then
   ownership is redone. Evidence `alignment` {aligned, affine_px (median), scale, shift_px} or the
   reason it was not used. A plate still below `min_share` (or < 500 samples) = "explains only
   X %": on a PLAIN shot at `not_found_severity` (WARN: not the plate in this render, a wrong
   offset, a strong reposition?); on a split_screen/comp shot (offline.check.shot_type: set or
   inferred from >= 2 plates) at `split_not_found_severity` (INFO: a refocused, regraded or
   transformed region is expected; its colour is not judged).
4. Samples per plate: up to 6000 random owned pixels per frame, both sides 3 x 3 box-blurred,
   every channel inside [1e-3, 64] (noise floor, clipped highlights, NaN/inf out).
5. ONE global fit per plate over all frames: offline fit.fit_affine (3x4, relative residuals,
   Tukey IRLS). Reported: `exposure_stops` (median log2 luminance ratio fit vs plate, luminance
   row of the working NPM), `balance_pct` (per-channel median gain on near-neutral samples,
   exposure removed), `matrix_deviation` (Frobenius norm of the 3x3 part / exposure gain - I),
   `colour_de` (90th-percentile DE76, tone-mapped CIELAB in the working primaries, of the fit vs
   the plate scaled by the exposure gain: what changes beyond exposure), `fit_residual_de`
   (median DE render vs fit), `affine_de` (90th percentile), `inlier_share`.
6. Naming: offline fit.explain with SOURCE candidates (render = D . correct plate, linear
   working primaries): `<decl>_read_as_<X>` (D = M(X->work) . M(work->decl): the plate read as
   X and converted from X; with decl = work this is the job's original failure: S-Gamut3.Cine
   read as ACEScg), `<decl>_unconverted` (X = work: declared values used as working values),
   `<decl>_converted_twice` (decl != work). Named per offline fit.name_confusion (<= 0.6 x the
   balance model's error, <= 0.35 x the deviation, <= 2.0 DE). Transfer mix-ups (non-linear,
   evaluated on the actual samples with a free gain): `<t>_code_as_linear` (encoded values used
   as linear: log as linear) and `linear_as_<t>` (linear values decoded as t) for S-Log3,
   ACEScct, Log3G10, BT.1886; named when the affine fit leaves >= 1.0 DE (90th pct), the
   candidate removes at least half of it, and it is <= 2.0 DE.
7. Verdict per plate: named -> profile severity (WARN); else above any `warn_*` limit -> WARN
   "large global colour change"; else above any `info_*` limit -> `moderate_severity` (INFO,
   "a grade?"); else PASS with the numbers. Always a PASS summary (frames, unexplained share,
   limits).

8. Base plate (D41 addendum, user rule): on a shot with two or more plates the background plate
   (`inputs.sources` entry with `role: base`, at most one, else the first; shots.csv `base`
   sets the role per shot) must explain >= `min_base_share` (0.40) of the frame: its owned
   tiles over the WHOLE picture of the sampled frames (slate excluded; areas no plate explains
   count against it, as the user means share of the frame). Below = WARN "background plate
   explains only N % of the frame (expected >= 40 %): the render may not match its plates";
   else a PASS finding with the share (evidence `kind: base`, `role` set / first entry).
   Single-plate shots: no base finding (the plain not-found WARN covers them).

## Params (all optional) and defaults
`final_colour`, `frames` (high 8 / fast 3), `analysis_width` 640, `own_max_unexplained` 0.2,
`own_ratio` 0.5, `min_share` 0.005, `min_base_share` 0.40, `name_ratio` 0.6, `name_max_de` 2.0, `warn_stops` 1.0,
`warn_balance_pct` 15, `warn_de` 8.0, `info_stops` 0.1, `info_balance_pct` 2.0, `info_de` 1.0,
`moderate_severity` info, `not_found_severity` warn, `split_not_found_severity` info. `inputs.source_offset`: params of
inputs.matte_offset (`search` 3, `frames` high 4 / fast 2 for plates, `width` 512, `min_margin`
0.05, `mismatch_severity`); score = 25th percentile over tiles of the plate's misfit (lower =
better), margin relative to the runner-up.

## Validation on the surrogate (2026-12-01; tests/offline/make_source_surrogate.py)
Plates: A = farm clip (S-Log3/S-Gamut3.Cine 4K stock, linearised), B = city clip (display
Rec.709 stock through BT.1886 + inverse tone map, converted to S-Gamut3.Cine), both lin
S-Gamut3.Cine EXR half/ZIP, 1920x1080, 48 frames 1001-1048. Split render: left A, right B, 4 %
smoothstep seam, a CG stripe element (3 % of the frame), 1-frame slate. Quality high, conda
ffmpeg 7.1.1, akcommon 0.1.2. Numbers = plate B unless noted (plate A identical to clean in every
split case: PASS, 0.0 DE, share 45-47 %).

| variant | verdict B | share B | exposure | colour DE | 3x3 dev | named / best (error DE) | balance-model DE |
|---|---|---|---|---|---|---|---|
| clean | PASS | 0.49 | 0.00 | 0.00 | 0.00 | - | 0.00 |
| B read as ACEScg | WARN named | 0.48 | -0.02 | 3.58 | 0.31 | sgamut3cine_read_as_ap1 (0.00) | 3.98 |
| B read as ACES2065-1 | WARN named | 0.49 | -0.01 | 20.5 | 0.72 | sgamut3cine_read_as_ap0 (0.00) | 22.4 |
| B S-Log3 code as linear | WARN named | 0.42 | +1.00 | 25.3 | 1.58 | slog3_code_as_linear (1.68; affine 5.67) | 32.0 |
| B moderate grade (+0.25 st, R +4 %, B -3 %, sat +8 %) | INFO | 0.49 | +0.27 | 2.95 | 0.15 | - (best 3.17) | 1.77 |
| B large shift (+1.3 st, R +20 %, B -15 %) | WARN large | 0.49 | +1.38 | 8.35 | 0.24 | - | 0.00 |
| B repositioned (x1.05, +40/+24 px) | PASS (aligned) | 0.48 | 0.00 | 0.07 | 0.01 | - | 0.08 |
| clean + 4 % regrain | PASS | 0.49 | 0.00 | 0.02 | 0.00 | - | 0.02 |
| ACEScg + 4 % regrain | WARN named | 0.48 | -0.03 | 3.57 | 0.31 | sgamut3cine_read_as_ap1 (0.01) | 4.01 |
| B = same clip 60 frames later | PASS | 0.27 | -0.01 | 0.21 | 0.05 | - | 0.16 |
| B = another clip (wrong take) | WARN not found | 0.00 | - | - | - | - | - |
| plain (A only) clean | PASS | A 1.00 | 0.00 | 0.00 | 0.00 | - | 0.00 |
| plain, wrong take | WARN not found | A 0.01 | - | - | - | - | - |

False positives: none (every clean plate PASS at <= 0.02 DE, also with regrain; the best
confusion on a clean plate scores >= 0.87 DE against a deviation of 0.00, so the EXPLAINS rule
rejects it). Margins: named confusions leave 0.00-0.01 DE (gamut) / 1.68 DE (transfer) against
balance models of 3.98 / 22.4 / 32.0 DE; the moderate grade is INFO through all three info
limits and below all warn limits (exposure 0.27 vs 1.0, balance 6.0 % vs 15 %, 2.95 vs 8 DE);
the large shift WARNs on exposure (1.38) and balance (19.5 %). Limits are surrogate-calibrated:
real plates with a legitimate comp grade are UNVERIFIED. A plate that only partly appears
because of another take of the same setup ("60 frames later") is still matched where it is the
same (27 %) and judged correctly; offline.content does not see it either (94 %): a same-setup
other take is not detectable by these methods.
inputs.source_offset: offset 0 confirmed for every plate that moves (margins 0.87-1.0; with 4 %
regrain A 0.40); NOT measurable (INFO) for the repositioned plate (no alignment in the
measurement), the 60-frames-later plate and the wrong take.

## Generic split screens (2026-12-01; tests/offline/make_element_surrogate.py, validate_source.py --set generic|half)
Surrogate as in offline/CLAUDE.md "Generic split screens". Shares are of the frame; A = base.

| variant | A (base) | B / C | source.colour |
|---|---|---|---|
| actor 5 / 12 / 25 / 50 % | 0.93 / 0.85 / 0.71 / 0.50 | 0.035 / 0.10 / 0.22 / 0.43 | PASS, 0.0 DE |
| actor 70 % | 0.379 | 0.55 | plates PASS; base WARN (< 0.40) |
| actor 25 % refined seam | 0.71 | 0.22 | PASS |
| refocus + regrade 30 / 60 % | 0.66 / 0.416 | 0.20 / 0.41 | A PASS; B INFO moderate (+0.4 stop, 2.45 DE: the regrade, no confusion named) |
| three plates (2 x 12 %) | 0.70 | 0.10 / 0.10 | PASS |
| half split clean / B graded | 0.455 | 0.49 | PASS / B INFO moderate |
| GROSS actor B read as ACEScg 2 / 3 / 5 / 10 / 25 % | 0.97-0.71 | 0.010 / 0.018 / 0.035 / 0.08 / 0.22 | B WARN named sgamut3cine_read_as_ap1 at every size (residual 0.00 vs balance 1.86-1.90 DE); A PASS |
| GROSS three, C read as ACEScg | 0.70 | 0.10 | C WARN named; A, B PASS |
| GROSS half, B read as ACEScg | 0.455 | 0.48 | B WARN named |
| GROSS refocus 60 % + B read as ACEScg | 0.417 | 0.40 | B INFO moderate 6.6 DE, NOT named (confusion under a regrade + blur) |
| GROSS whole render another shot (2 / 3 plates) | 0.0001 / 0.0 | INFO not found | base WARN |
| GROSS half, plate B another clip | 0.47 | 0.0 (INFO not found) | base PASS: only offline.content WARNs (0.159) |

Clean false positives: 0 WARN on 13 clean variants except the base rule on the 70 % region
(0.379): a legitimate split where plate B covers most of the frame should declare B the base
(`role: base` or the shots.csv base column: B then owns 0.55), or the default could move to
0.30 (lowest other clean base share 0.416); kept at the user's 0.40. Smallest region that still
names a confusion: 2 % of the frame (owned 0.97 %, 17 400 samples) after lowering `min_share`
0.02 -> 0.005 (at 0.02 the 2 % and 3 % regions were "not found"); spurious shares of an absent
plate measured <= 0.0004. A refocused/regraded region keeps most tiles (log-luma structure
survives a 6 px blur at 1920) and reports the regrade as moderate, never a false confusion.

## Runtime (dev machine, `heavy` fast mode, 12 threads)
HD (1920x1080, 49 frames, 2 plates, all six checks of the run): 10-15 s per case. UHD
(4096x2304, 41 frames, JPEG offline 1920): high 71 s, fast 38 s for the whole run. Breakdown
high: inputs.source_offset 33 s with 6 samples (each sample reads up to 7 plate frames; ~0.3 s
per 4K EXR read) -> default lowered to 4 (high) / 2 (fast) samples for plates (~22 s / ~11 s
estimated); source.colour ~9.5 s (8 frames x 3 reads); offline pipeline: final scan 0.38 s per
4K frame (all frames, also fast), shot samples 10.6 s high / 3.8 s fast, content 0.1 s,
matte 0.35 s. Estimate for the real shot (152 frames 4K, 2 plates): ~100 s high, ~75 s fast,
dominated by the offline pipeline's full final scan (existing limit).

## Known limits / open
- Ownership is per 16 px tile at 640 px: elements smaller than ~2 % of the width are not
  judged; seams and soft blends are owned by nobody (left out, by design).
- Two plates that both explain a region (identical static background of two takes) leave that
  region undecided; with real grain differences between takes the owner should still win
  (UNVERIFIED on real same-setup takes).
- A comp that grades one plate strongly AND has the wrong colour space: the confusion must
  explain the change better than a balance model; a grade on top of a confusion is UNVERIFIED.
- Repositioned plates: aligned in source.colour (small transforms only), not in the offset
  measurement.
- Display-referred plates use the stand-in tone map (as offline.colour); only scene-referred
  plates were validated.
- Transfer candidates are named with a free scalar gain only; a log-as-linear plate that was
  also exposure-corrected per channel is UNVERIFIED.
