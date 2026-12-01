# tests

Run: `CMR_TEST_MEDIA=<dir> PYTHONPATH=src python3 -m pytest -q tests` (media is generated with ffmpeg, never stored in the repo).

`python3 tests/media/make_media.py OUTDIR [case...]` - cases good, wrong_meta, wrong_tc, short,
no_captions, corrupt; matches tests/media/spec_test.yaml (48-frame program, 1+23 head, 24 tail).
Case `one_track` = good with ONE stereo track and no captions: the demo for USERGUIDE quick
start A, matching templates/specs/spec_review_render.yaml (one audio track).
`make_media.make(outdir, name, vf_extra=..., af_extra=..., ...)` for planting content defects.
Tests use $CMR_TEST_MEDIA (default <tmp>/cmr_test_media); media is never written to the repo.

Portability (ffmpeg 5.1 on Rocky 9 and 6.1 locally; details src/cmr/CLAUDE.md):
- ProRes generators that need colour tags must use `-bsf:v prores_metadata=...` (5.1 prores_ks
  leaves the frame header unspecified, and 5.1 ffprobe reports the header). make_media does.
- Never cut a file with audio by `-frames:v` (5.1 drops queued audio): use `trim=end_frame=N`
  in the video chain (make_media) or `-t` (test_engine `tiny`). Video-only clips may use `-frames:v`.

## Slate test media (D27, Extreme Reach short form)
`python tests/slate/make_spot.py OUTDIR [--values FILE] [--short] [--defect NAME ...]`
(`python` = a Python with numpy and Pillow: not /usr/bin/python3 on Rocky, which is 3.9 without them). Default writes OUTDIR/clean/ and OUTDIR/errors/
(all defects except `slate_4s`); `--defect` (repeatable) writes one file to OUTDIR/<NAME+NAME>/.
Each run writes OUTDIR/values.yaml (slate text per file: frames 0-119 and the last countdown
second 120-149, render date, measured loudness) and OUTDIR/manifest.yaml (each planted defect:
frames, timecode, checks that should catch it, `detectable_now`). Refuses OUTDIR inside the repo
(only when `<parents[2]>/pyproject.toml` exists, i.e. in a checkout).
- Also the installer's demo generator: build_bundle.sh copies make_spot.py + values_fictional.yaml
  into the bundle as `demo/` (this file is the single source; keep it runnable with only numpy,
  Pillow, PyYAML and ffmpeg on PATH), and install.sh runs `--short` and `--short --defect
  client_typo` once into the workspace (installer/CLAUDE.md "Demo spots"). A change to the CLI,
  the output folder names (`clean/`, `errors/`, `<defect>/`) or `manifest.yaml` must be mirrored
  in install.sh step 10 and in the fake `tests/installer/fakes/python`.
- Layout: 1920x1080 ProRes 422 HQ, 30000/1001 NDF, tmcd 00:59:53:00; slate 150 (countdown 5..1)
  + black 60 -> program at frame 210 = 01:00:00:00, 1800 frames, no tail (2010 frames). One
  stereo 48k pcm_s24le stream: silent head except a 2-pop (1 kHz, -20 dBFS, frame 150);
  program noise + chords tuned to -24.0 LUFS (ebur128), true peak ~-9.7 dBTP.
- Pictures are built as 10-bit Y'CbCr and piped as rawvideo: bars/steps decode to the exact
  BT.709 limited-range codes (0 code error after ProRes). TITLE = filename stem; the values
  file's `title` is a template ({seconds} {ad_id} {resolution}); DATE = UTC render date =
  container creation_time.
- `--short`: program 90 frames (3 s; DURATION ":03"); head/slate/bars/2-pop/timecode identical,
  program defects at the same fractions of the program. Spec for it: program_duration_frames 90.
- Values: `tests/slate/values_fictional.yaml` (fictional only, tracked). Real-client values stay
  outside the repo (check_my_render_testdata/private/values_input.yaml on the dev machine).
- Known: audio.clipping at 29.97 reports the clipped frames up to 1 frame early (1601-sample
  chunks spill into the next frame; documented in src/cmr/checks/CLAUDE.md). `slate_4s` is
  caught only by timing.frame_count (layout/timecode checks trust the spec layout).

Waivers (D17): `tests/unit/test_waivers.py` (matching logic with fake fingerprints: inside /
outside / margin / fast uncertainty / locator / changed / incomparable / stale / expiry / file
round trip), `tests/test_waivers_media.py` (black run 30-49 waived -> WAIVED exit 0; re-render
with dim stripes at Y~23, still a black run -> content_changed; clean file -> stale; audio
clipping waived; loudness integrated waived while true peak stays FAIL; metadata not waivable;
new waivers carry fingerprint v2 + `ffmpeg`; a v1 waiver file still matches with the v1 chain and
the report/console say "fingerprint v1 ... re-create the waiver").
Video fingerprint v2: `tests/unit/test_waiver_fingerprint.py` (no media: cell edges for odd
sizes, the same picture at 8/10/12/16 bit and big-endian gives the same cells, known hashes,
dim stripes Y 23 vs black = 32 bits, rounding dead zone + half-up, RGB stacked planes =
BT.709 luma, bad sizes/depths raise, pix_fmt table parsing, v2 record keys, v1 recompute +
report note, unsupported pix_fmt -> v1), `tests/test_fingerprint_media.py` (generated 640x360
mandelbrot: ProRes 10-bit vs H.264 crf 18/28, 10-bit H.264 and rgb24 PNG within the 10-bit
tolerance; Y-23 stripes 10-bit ProRes and 8-bit H.264 vs black beyond it; `extractplanes=y`
equals the Y part of a native decode). Both pass on ffmpeg 6.1.1 (dev machine) and conda-forge
7.1.1 / 9.0.2 (Rocky machine), as do the waiver media tests.

Category waivers + findings cap: `tests/unit/test_waivers_category.py` (ceiling on raw severity,
sharp FAIL through a WARN ceiling, class/edge/channel/frame range, metadata never waived,
expiry, stale, per-finding first, file versions 1/2; cap ordering worst-first, FAIL not hidden
behind INFO, counts + exit code include suppressed, per check, 0 = unlimited, profile override,
waived not counted and summarised), `tests/test_waivers_category_media.py` (12 one-frame top
lines + 2 side bars planted via vf_extra: default cap 10 -> 4 suppressed, `--max-findings 0`,
profile `max_findings` and flag override; `--category` WARN ceiling waives the 2 mattes while 12
edge FAILs stay; stale category; edge FAIL ceiling -> exit 0; CLI validation).

Spatial waivers (bbox locator): `tests/unit/test_waivers_spatial.py` (bbox validation, scaling,
containment + pad, crop size/borders, jitter/moved/grown boxes, min overlap, other raster, region
distance level-invariant, category region + ceiling, validation, file versions 1/2/3, profile
schema), `tests/test_waivers_spatial_media.py` (slow; a TEST-ONLY check `comp.test_region`
registered in the module reports profile-listed boxes with bbox + raster; waive -> WAIVED, change
elsewhere still WAIVED, change inside = content changed, jitter/moved box, UHD scaled, category
`--region`, CLI validation, ffmpeg crop == Python slice of the native plane).
Markers (pyproject): `smoke` (quick gate), `slow` (>= ~2 s).

## QC test suite (real renders; PROPOSED; runner + comparison built, phase 2)
Real client material never enters the repo: the suite lives OUTSIDE it (path per machine in
CLAUDE.local.md); media stays on the read-only file share and is referenced, never copied.
Only generic profiles (no real names) come into `profiles/`. Layout:

    suite/
      suite.yaml              runs: id, file "<root>:<path>", project, spec, [job], profile, size_mb, tags
      notes.md                inventory, smoke timings, open questions
      projects/<id>/          one folder per project/family (short neutral id)
        spec*.yaml            spec sheet(s) (one per resolution/length variant)
        job.yaml, deliverables.csv, slates/*.yaml   slated jobs only (D27)
        expected.yaml         expectations per run id
        waivers.yaml          reviewed waivers for this project (`cmr waive`, D17), when needed
        notes.md              what the deliverable is, what QC should check, answers to questions
        profile.yaml          optional job profile (run `profile:` = path ending .yaml, suite-relative)
      baselines/<run-id>.json reviewed report the run is compared against (`<id>@fast.json` for smoke)
      runs/<date>_<tier>/     scratch reports of each run
      stills/                 small contact sheets for orientation

`suite.yaml` (`suite_version: 1`): `roots` (name -> directory; the share path is the same on the
dev machine and the Rocky workstation), `defaults` (mode background, max_findings 0, timeout),
`runs[]`. `expected.yaml` (`expected_version: 1`): `runs.<id>`: `exit` (expected exit code or
null = not yet known), `source` (smoke-/meta-<date> | predicted), `findings[]` (`check`,
`severity`, optional `kind`/`edge`/`channel`, `frames: [a, b]`, `count`, `status`, `note`),
`absent[]` (checks that must report no problem), `other: fail|allow` (unlisted problem findings).
`status`: `real_issue` (a defect in the file; the tool must keep finding it), `intended` (picture
or sound meant that way; candidate for a waiver; `intended-tentative` until reviewed), `tool_gap`
(wrong or missing result the tool must fix; the expectation flips when fixed), `unconfirmed` /
`assumed-default` (awaiting the user). The material is past work, not all of it QC'd: real
failures stay `real_issue`, expectations are never bent to make a run pass. Matching: same check +
severity (+ locator when given), frames overlap within 5 frames (or the fast-mode uncertainty).
Kept small on purpose: no per-finding message text (wording changes), no timings.

Runner: `PYTHONPATH=src python tests/suite/run_suite.py [SUITE] --tag smoke|acceptance|meta
[--run ID] [--slow] [--quality fast|high] [--meta] [--update-baseline] [--dry-run]` (SUITE or
`$CMR_SUITE`). One file at a time: `cmr check` via the CLI (`--mode background`, `--max-findings 0`,
JSON) into SUITE/runs/<stamp>_<tier>/<id>/ + <id>.log + summary.json; verdict per run PASS / FAIL
/ ERROR / NEW (no expectation) / SKIP; exit 1 on any FAIL/ERROR. Quality: passed as
`cmr check --quality Q`; with an override the expectation key is `<id>@<quality>` (falls back
to `<id>`). `--meta`: the runner writes a wrapper profile (`extends: <profile file>`, every check
with taps / `needs decode` and the slate checks disabled) into runs/<stamp>/profiles/
(expectations not compared). The runner passes `--job` when the run lists one, else `--no-job`
(a stray ./job.yaml is never used, D31). Comparison logic:
`tests/suite/compare.py`, unit tests `tests/unit/test_suite_compare.py` (synthetic reports only).
Tiers by tag: `meta` (no decode pass: safe on any size), `smoke` (quality fast; the runner skips
files > 500 MB by real size; seconds per file), `acceptance` (all runs, profile quality, compare
with expected.yaml / baseline), `slow` (> 5 GB: only with --slow or --run, on the workstation),
`needs-tesseract` (SKIP without `$CMR_TESSERACT` / tesseract on PATH). Load check for every pair:
`PYTHONPATH=src python -m cmr profiles show PROFILE --spec SPEC [--job JOB]`.
Rules on the shared server: one file at a time, `--mode background`, `timeout`, no full decodes
outside the acceptance tier, stills by seeking only.

## Slate checks (D27) - tests
- Unit (no tesseract, no media): `tests/unit/test_deliverables.py` (job merge + conflicts, paths,
  `${spec.*}` vs `{row.*}` tokens, blank vs `<empty>`, CSV columns, row matching key / generated
  name / both / fields (exactly one row) / `--row` forms, ambiguity = config error),
  `tests/unit/test_slate_ocr.py` (TSV parsing, label pairing incl. countdown/logo/stray label,
  alias, `line: N`, comparison rules + confusables, frames 2nd/2nd-to-last, slate.present,
  slate.consistency changed/uncertain/confusable, tesseract missing -> ERROR, per-file OCR cache),
  `tests/unit/test_slate_content.py` (content: authority TITLE/AD-ID, empty semantics, expect
  overrides, better frame wins, date policies; claims; waiver by exact OCR text + category),
  `tests/unit/test_slate_bars.py` (synthetic planar frames 8/10/12-bit 420/422/444: clean,
  elevated black, wrong hue, tinted grey, tolerance edge, range mismatch, fixed fractions,
  unsupported pix_fmt). Canned TSV builder: `tests/unit/slate_tsv.py` (sample-slate layout).
- Media: `tests/test_slate_media.py` uses `$CMR_SLATE_MEDIA` (a make_spot.py OUTDIR, full or
  `--short`) else generates `--short` into `$CMR_TEST_MEDIA/slate_short` (needs numpy + Pillow;
  skips otherwise). Spec/job from examples/spot_xr (program length + CSV length follow the
  manifest). Without tesseract: bars/filename/ERROR-path tests run, the 3 OCR tests SKIP. With
  tesseract (`CMR_TESSERACT=.../tesseract`): clean -> no problem finding (spot_delivery); errors
  -> every manifest error mapped in `EXPECT` is reported and no other slate finding; waiver of the
  CLIENT typo by text. Run on the Rocky workstation: `CMR_TESSERACT=<env>/bin/tesseract
  CMR_SLATE_MEDIA=<dir> PYTHONPATH=src <py312> -m pytest -q tests/test_slate_media.py`.

## Logging (D29) - tests
`tests/unit/test_log.py` (line format and ids, default level constant + env + flag, off, rotation
at start only, unwritable dir -> stderr, never raises, redaction stable / per salt / private,
scrub, redact_cmd, snapshot with missing ffmpeg/tesseract/nvidia-smi/ionice, two processes
appending, support bundle contents, unhandled exception -> traceback + exit 3);
`tests/test_log_media.py` (privacy grep: a recognisable file/dir name and, with tesseract, the
slate text are absent in default mode and present with --log-private; a crashing check is logged
with traceback while the report keeps its ERROR finding). conftest points CMR_LOG_DIR at a temp
dir so tests never write the user's log.

## Probe/metadata/captions gaps - tests
`tests/unit/test_probe_gaps.py` (canned ffprobe JSON: MXF format timecode + DF, OP UL, DNxHD
class, yuvj, field order, stereo inference; fps equivalence; key_severity; 436M parser on
hand-built bytes with fictional caption bytes, 10-bit coding, hexdump), `tests/test_probe_gaps_media.py`
(generated OP1a DNxHD MXF, interlaced MPEG-2 DF MXF, 2997/125 yuvj420p H.264 MOV; the 436M reader
command on a MOV tmcd stream - ffmpeg cannot write 436M). Pass on ffmpeg 6.1.1 and 5.1.10 (Rocky).

## Content-check gaps (black runs content on black, multi-stream loudness, declared silence) - tests
`tests/unit/test_black_runs_content.py` (run classification, hot pixel, split run, detector off,
bright-tap chain), `tests/test_black_content.py` (make_media vf_extra: logo on black, moving thin
lines = credits, logo then black, fade to black, true black; detector off; fast mode;
`content_min_fraction`). `tests/media/make_media_audio.py`: `make_multi(outdir, name, streams,
container="mov"|"mxf")` writes one MONO pcm_s24le stream per entry (`tone(freq, peak_dbfs)`,
`SILENT`), spec_test layout (program frames 24..71); mxf = OP1a mpeg2video. Unit
`tests/unit/test_audio_programs.py` (program chain amerge + pan without LFE, taps, config errors,
per-program findings, allowed_silence parsing/ranges, silence/silent_channel with declarations,
build_graph `Tap.inputs` routing), media `tests/test_audio_multistream.py` (5.1 + stereo programs in
mov and mxf vs analytic and independent `join` + ebur128; LFE at -1 dBFS kept out of I and true
peak; program_track unchanged; undeclared silent streams FAIL, declared INFO; declared time range;
config error). Note: test module basenames must be unique across tests/ and tests/unit/.
Per-program audio (audio.programs): unit `tests/unit/test_audio_program_silence.py` (canned peaks
per mono stream -> program runs, LFE/`-` excluded, unprogrammed stream per stream, declared
silence, silent_channel by role + include_lfe, clipping naming, older spelling + conflicts,
undeclared-programs notice), media `tests/test_audio_program_media.py` (make_media_audio
`gated()`: surround gaps pass, whole 5.1 silent = one FAIL, declared = INFO, Rs dead =
silent_channel, stereo-only head/tail passes without declarations; no programs = per stream).

## job.yaml entry point (D31) - tests
`tests/unit/test_job_entry.py` (find_job order and errors, job_settings path resolution, job id
schema, old job files, CLI precedence `apply_job`, missing-key explanations, `split_job` /
foreign summary / job field load + stamp, `_waive_job` defaults, short paths, console JOB and
foreign lines, doctor log + job.yaml lines, suite runner `--quality` / `--meta` wrapper / `--no-job`),
`tests/test_job_media.py` (job folder: `cmr check FILE` with no options, options override,
`--job-dir`, pre-D31 form; waive -> job-stamped entry -> WAIVED; other job id -> foreign; report
of another job refused; `--any-job` category; waiver files without `job`; missing-key message;
quick start A with `one_track`), `tests/test_starter_media.py` (templates/starter, which
superseded templates/quickstart: all files present and both job files load with their profile
(no media); copied unedited + make_spot `--short` media in media/: without tesseract only the 4
OCR checks ERROR; `--job job_no_slate.yaml` passes (exit 0, filename PASS, no slate checks); with
tesseract the clean spot passes (exit 0) and the errors spot FAILs slate.content (exit 2)).

## Job `input:` + `job.filename_regex` - tests
`tests/unit/test_job_input.py` (no media: input schema, folder relative/absolute/~, latest =
highest version numeric (v10 > v9, not mtime), notices for non-matching names, dot-files and
folders ignored, duplicate version / no match / missing folder / no version group = config
errors, NFD names, CLI usage error without FILE or input, FILE wins, report 1.5 `input` +
notice exit 1 + console lines, regex schema/invalid/"give only one", filename message text, lazy
tags on a picture-only spec with final/review/release-based profiles),
`tests/test_job_input_media.py` (320x180 video-only clip copied under several names: `cmr check
--job` picks v04 and lists the two non-conforming names (exit 1), a conforming v05 takes over,
clean folder exit 0, FILE argument wins + mismatch WARN text, no conforming file exit 3).

Version folders (`input: kind: sequence`): `tests/unit/test_job_input_folders.py` (header-only
EXR frames from `tests/unit/exr_bytes.py`: highest version folder, files/dot-folders ignored,
notices for empty / several-sequence / non-matching folders and a folder-vs-file version
mismatch, config errors, schemas + report 1.6 `input.kind/sequence` + console line, and one
end-to-end `cmr check --job` on two tiny ffmpeg-made EXR version folders).

## Protected read-only roots (D40) - tests
`tests/unit/test_protect.py` and the D40 block at the end of `tests/installer/test_installer.py`.
Only LOCAL temp folders are ever used as protected roots; real-bwrap tests skip when bwrap or
user namespaces are missing (they run on the dev machine: bubblewrap 0.9.0). Never point a
test at a network mount. `CMR_DEV_ALLOW_UNSANDBOXED=1` is set only inside tests that need cmr
to run with a writable "protected" folder (guards).

## Slates on EXR sequences, offsets, offline sequences (D27/D38 addenda, 2026-11-30)
- `python tests/slate/make_exr_slate.py OUTDIR [--size 4096x2304] [--frames 12] [--defect NAME]`
  (numpy, Pillow, ffmpeg; PYTHONPATH=src for cmr's colour matrix): fictional comp slate on
  frame 1000 of `XYZ_010_020_v008.####.exr` (S-Gamut3.Cine linear, RGB half ZIP16) + flat
  picture frames (hard links). Defects: wrong_version, wrong_range, wrong_handles, wrong_shot,
  old_date. `tests/test_slate_exr_media.py` (slow; needs tesseract via CMR_TESSERACT or PATH,
  skipped without): clean passes and each defect = exactly one slate.content FAIL on the
  right field at 4096x2304 and 1920x1080; version from a version folder (folder_regex); the
  `templates/comp_job` set end to end (shot list row via `--shot`, input pick, JPEG offline, matte offset). Runtime ~35 s.
- Narrow zeros (D27 addendum 2): `make_exr_slate.py --shot S --version N --value-font
  PATH[@INSTANCE]` (and `make(..., overrides={FIELD: value})`); `NARROW_ZERO_FONT` = Ubuntu
  Condensed (system font, test skipped without it). `tests/test_slate_zeros_media.py` (slow,
  ~70 s; tesseract): 4 zero-heavy clean slates x 2 sizes give no WARN/FAIL, planted wrong
  VERSION / SHOT NAME / FILE NAME / FRAME RANGE each FAIL. `tests/unit/test_slate_zeros.py`
  (smoke parts): zero-run compare rules, regex confusable, template reread defaults, re-read
  selection with the fake reader (`fake_ocr[("reread", frame, FIELDNAME)]`; crop/re-read calls
  are collected in `fake_ocr["rereads"]`, not in `calls`).

Shot list (job.yaml `shots:`): `tests/unit/test_shot_list.py` (no media: header-only EXR; smoke =
one row equals the hand-written per-shot job file, a job file without a list is unchanged; CSV
validation with row numbers, tokens and regex escaping, cell overrides, frames rules, waive picks
the report's shot, `cmr shots list`, batch with config errors; smoke: per-shot `mattes` none /
`sources` selection, base must be selected, inferred type counts the selected plates), `tests/unit/test_job_init.py`
(read-only scan, draft contents, no overwrite, protected root), `tests/test_shot_list_media.py`
(ffmpeg EXR sequences: `--shot`, `--all-shots` with a short render FAIL and a skip row, `--shots`
with `-o`; ~1 s).
  Media under $CMR_TEST_MEDIA/exr_slate. Tesseract on the dev machine: the analysis env's
  conda-forge tesseract 5.5.2 (not on PATH; set CMR_TESSERACT).
- `tests/unit/test_slate_exr.py` (no OCR; smoke): integer/regex/date rules, regex rendering,
  template validation, pixel boxes, media/folder tokens, display conversion values, drawbox.
- `tests/comp/test_matte_offset.py`, offsets/offline-sequence cases in
  `tests/unit/test_job_inputs.py` and `tests/test_offline_colour_media.py` (detail in the
  folder docs).

## Sequences, analysis tier, job inputs (D5, D39, D38) - tests
- `tests/unit/test_sequence.py` (no decode): EXR header reader on header-only files from
  `tests/unit/exr_bytes.py` (fields, BCD timecode, bad magic, cut short, long header) and on an
  ffmpeg-written file; argument forms; scan (gaps, AppleDouble ignored, unpadded, mixed padding,
  duplicates, several sequences); header issues; identity; sequence.frames/headers checks.
- `tests/test_sequence_media.py` (ffmpeg EXR, ~3 s): all argument forms PASS, the gap case keeps
  black-run frames 20-35 across missing 1005-1006 (frame links), header differences, a movie run
  leaves sequence.* out, `cmr probe` on a pattern.
- `tests/unit/test_job_inputs.py`: inputs schema strictness, path existence, defaults, matte pairing,
  EDL cuts (needs akcommon, else skipped).
- `tests/test_analysis_media.py`: requirement SKIPs (always run, no tier needed), doctor line; with
  the tier (numpy + OpenImageIO / akcommon; skipped cleanly without): EXR values as stored, gaps,
  data window placement, movie read(i) == iter, fast step 5, image.nonfinite, a matte input reaching
  a check + report 1.6 `inputs.used`.
- offline.colour (D36; detail src/cmr/checks/offline/CLAUDE.md): `tests/unit/test_offline_colour.py`
  (numpy only; vocabulary, transfer reference points, matrices pinned from colour-science,
  robust fit, neighbour rule, naming vs exposure/balance), `tests/test_offline_colour_media.py`
  (slow ~11 s, full tier: 4 synthetic shots, EDL cut points, a confused shot flagged + named,
  bad colour name = ERROR; the fixture converts RGB -> Y'CbCr explicitly with
  `scale=out_color_matrix=bt709:out_range=tv`: ffmpeg 6.1 uses BT.601 for an untagged RGB input
  and the test then failed to name the confusion on /usr/bin/ffmpeg 6.1.1; now identical numbers on
  6.1.1 and 7.1.1). Surrogate validation (not a test): `tests/offline/make_surrogate.py
  OUTDIR --slog3 CLIP --rec709 CLIP --log3g10 CLIP` (stock clips by path, refuses a checkout).
- Source plates, offline matte and content (D41, D36 addendum, D42; detail
  src/cmr/checks/source/CLAUDE.md, src/cmr/checks/offline/CLAUDE.md):
  `tests/unit/test_source_colour.py` (numpy + OpenCV; smoke gates: identity split screen =
  identity fit, "same"; B read as ACEScg named for B only; plate offset measured on a split with
  a colour error; plus log-as-linear, moderate grade, CG owned by nobody, static plate not
  measurable), `tests/unit/test_offline_matte_content.py` (matte with a burn-in in the bar,
  compare ok/mismatch/undeclared/unknown, pillarbox, exclusion union; content identity gate
  under a grade, blurred element, other picture, flat offline; shot type set/inferred),
  `tests/unit/test_job_inputs_sources.py` (schema, defaults, errors, matte/ignore_regions,
  SourceInput.pair), `tests/test_inputs_coverage_media.py::test_coverage_lines_for_source_plates`,
  `tests/test_source_offline_media.py` (slow ~17 s, full tier: synthetic split screen with B
  read as ACEScg, 2.39 JPEG offline with burn-in, +2 offset: B named, A PASS, offsets PASS,
  matte PASS / WARN declared none / INFO undeclared, content PASS split screen inferred, offline
  colour INFO only, a wrong plate offset WARNs). Surrogate validation (not a test):
  `tests/offline/make_source_surrogate.py OUTDIR --farm CLIP --city CLIP --other CLIP` then
  `tests/offline/validate_source.py OUTDIR [--cases ...] [--quality fast|high] [--json F]`;
  generic split screens: `tests/offline/make_element_surrogate.py OUTDIR --farm CLIP --other
  CLIP --city CLIP` then `validate_source.py OUTDIR --set generic` (and `--set half` on a
  make_source_surrogate.py build with `--frames 40 --variants split_clean split_b_acescg
  split_wrongtake split_b_grade --offlines split_239 split_takeA`).
- Tier env for tests: a conda env with python 3.12, pyyaml, jsonschema, pytest, ffmpeg 7.1.1,
  py-openimageio, py-opencv, pytorch cpu + the akcommon wheel; run with `PYTHONNOUSERSITE=1
  PYTHONPATH=src <env>/bin/python -m pytest` (a user site numpy otherwise leaks in). Put
  `<env>/bin` first on PATH to test on ffmpeg 7.1.1. Results 2026-11-30: with tier 44 passed
  (7.1.1); system python 3.12 (no tier) 2 passed / 4 skipped for test_analysis_media.

## macOS (D32) and other ffmpeg builds - tests
- Run on the Mac: see src/cmr/CLAUDE.md "macOS" (env python, `CMR_TESSERACT`, `CMR_TEST_MEDIA`;
  `CMR_TEST_BASH=/bin/bash` runs tests/installer with the real bash 3.2 and BSD tools; the toolbox
  takes `sha256sum` or `shasum`). No `timeout` on macOS: wrap long runs from the calling machine.
- Media made on Linux can be copied to the Mac (rsync of `$CMR_TEST_MEDIA`): tests reuse existing
  files, so OCR/slate runs see byte-identical inputs. make_media output decodes identically on
  ffmpeg 6.1.1 and 9.0.2 (generators tag frames with `setparams` when the output is tagged
  bt709); make_spot slate media differs in bytes between ffmpeg builds (prores_ks) and fonts
  (`$CMR_TEST_FONT`/`$CMR_TEST_FONT_REGULAR`, else DejaVu on Debian/Fedora, DejaVuLGC on Rocky 9,
  Arial in /System/Library/Fonts/Supplemental on macOS), but its checks pass on both.
- Platform branches are unit-tested on any OS with a faked `sys.platform` / sysctl:
  `tests/unit/test_log_darwin.py` (log dir, snapshot facts, Rosetta flag, memory without /proc,
  thread default), `tests/unit/test_runmode.py` (darwin branch: nice only, log says no memory
  cap), `tests/unit/test_nfc.py` (NFD vs NFC everywhere names/text are compared, stored disk
  name on case-insensitive volumes, unsafe TMPDIR), installer `test_macos_arm64_install_log_and_hints`
  + Rosetta/Intel refusals (fake `sysctl`, `sw_vers`).
- Strict cross-platform compare: `python tests/suite/compare.py --strict A.json B.json`
  (`compare.compare_strict`): tolerance 0 on check/severity/locator/frame ranges, integers exact,
  LUFS/LU/dBTP within 0.05, other dB within 0.1, OCR confidences ignored, tool/profile/spec stamps
  and paths ignored, ffmpeg pointer addresses masked; unit tests in tests/unit/test_suite_compare.py.
- Former build dependency (fixed by the v2 video fingerprint, 2026-10-26): tests/test_waivers_media.py
  `test_black_run_waived_then_content_changed` failed on Linux x86_64 with ffmpeg 7.1.1/8.0.1/9.0.2
  (v1 swscale dHash read Y-23 stripes as black). Now passes on 6.1.1, 7.1.1 and 9.0.2 (8.0.1 not
  re-run). See src/cmr/CLAUDE.md "Waivers".
- tests/suite/run_suite.py runs each `cmr check` in its own session and kills the whole process
  group on timeout (SIGTERM, SIGKILL after 10 s), so no ffmpeg is left behind (unit test
  `test_run_group_timeout_kills_grandchildren`).

## Comp edge detectors (D37) - tests/comp
- `tests/comp/test_comp_*.py` (analysis tier: numpy + OpenCV; EXR/movie end to end also
  OpenImageIO / akcommon; skipped cleanly without): smoke = invariant gates on small synthetic
  comps (`tests/comp/synth.py`: textured grainy linear plates, soft disc matte): a clean
  premultiplied over gives no region above the default threshold, each planted defect is found
  on its truth mask; slow = `cmr check` end to end on a 4-frame EXR sequence (+ matte input,
  red matte output, category region waiver) and on a ProRes movie.
- Surrogate validation (numbers only, never in pytest): `tests/comp/surrogate.py` decodes
  1920x1080 native-resolution crops of cleared stock (16 frames, scene-linear float16 .npy) into
  a cache folder OUTSIDE the repo and builds comps in scene-linear (element = crop of another
  plate under a moving soft blob matte with motion blur, CORRECT premultiplied over, planted
  defects with truth masks: double_premult, missing_premult, spill, chatter, holes, hard_edge,
  soft_edge, grain; plus `sharpened` clean). Stock locations from the environment:
  `CMR_COMP_STOCK` (folder with the three stock movies named in `surrogate.PLATES`) and
  `CMR_COMP_PLATE7` (the plate_7 EXR folder); the actual paths go in CLAUDE.local.md.
  Run: `PYTHONNOUSERSITE=1 PYTHONPATH=src heavy <tier env>/bin/python tests/comp/validate.py
  CACHE --check comp.dark_fringe [--frames 6] [--json OUT] [--threshold T]`; results in
  src/cmr/checks/comp/CLAUDE.md.
- Matte stability (D43): `tests/comp/test_matte_stability.py` (smoke gates on small synthetic
  mattes from `tests/comp/matte_synth.py`, incl. planted `hold` / `near_hold` and the
  `kind_severity` schema; slow end to end + category waiver + hold/soft severities on two
  mattes). The validator also keeps a "render" proxy per control (`*_render.npy`, 512 px:
  synthetic = the clean matte, keys = the plate) for the hold render test. Surrogate
  validation (numbers only, never in pytest): `PYTHONNOUSERSITE=1 PYTHONPATH=src heavy <tier
  env>/bin/python tests/comp/validate_flicker.py CACHE [--width 1024] [--sweep] [--only a,b]
  [--json OUT]` (CACHE outside the repo: clean mattes as float16 .npy, ~200 MB per shot; stock
  keys need CMR_COMP_STOCK / CMR_COMP_PLATE7, `--no-plates` without); results in
  src/cmr/checks/comp/CLAUDE.md "inputs.matte_stability".

## Parallel shots (`cmr check --jobs N`) - tests
`tests/unit/test_batch.py` (smoke: cpus // N per worker, thread env keeps user-set variables,
`--jobs 0/-1/x` = exit 3, `log.setup_worker` appends to the same file with the same run id and
redaction registry and never rotates), `tests/test_shot_list_media.py` parallel tests (smoke:
`--all-shots --jobs 2` gives byte-identical reports and the same BATCH lines as the sequential
run, a shot with a missing render is a config error for that shot only; one log file, one run
id, two worker pids, no rotated file). Workers are spawned: they need `PYTHONPATH=src` (inherited
from the test environment) to import cmr.

## Analysis speed-ups (frame store, concurrent checks, box shrink) - tests
`tests/unit/test_analysis_cache.py` (smoke: `_box_sum` == np.add.reduceat bit for bit for cell
sizes 1..300 incl. non-uniform cells, 1-4 channels, NaN/Inf/-0 (NaNs compared as equal: only
their sign may differ); `_shrink` == `_shrink_reduceat` incl. width None/native; FrameStore
decodes a frame once for 4 concurrent readers and hands out copies; LRU budget eviction; a
failing load is not stored, a failing read-ahead is silent; ExrFrames reads through the store
(streams forward/backward and jumps, two widths, a channel subset) equal direct reads and full
size is never stored), `tests/test_analysis_media.py::test_concurrent_analysis_checks_keep_
profile_order_and_errors` (smoke: five test checks with delays, one raising: findings in profile
order, the raising one is its own ERROR, a shared `concurrency_group` runs in one thread, and
`CMR_ANALYSIS_WORKERS=1` gives the same report).
Perf set (measurements, never in CI): `python tests/perf/make_perf_set.py OUTDIR --farm CLIP
--city CLIP [--width 4096] [--frames 151]` (cleared stock clips, see CLAUDE.local.md; streams
frame by frame, ~13 GB at 4K x 151): render with slate + 2 plates + 1 matte (offset +1) + JPG
offline (offset +8), laid out like a comp shot; write a job.yaml with `input:` and `inputs:`
pointing at it (see the perf branch notes in src/cmr/CLAUDE.md).
