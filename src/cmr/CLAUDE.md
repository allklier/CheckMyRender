# src/cmr - core (engine, model, config, timecode, media, cli, report)

Design notes for the core package. Overview and numbered decisions: ../../CLAUDE.md.
Run without install: `PYTHONPATH=src python3 -m cmr ...` (entry point `cmr`).

## Check interface (contract for plugin authors) - STABLE v1.0
Adding a check = one new module (or package) under `src/cmr/checks/`; every module there is
auto-imported by `engine.load_checks()` (a module that fails to import becomes ERROR findings
for its check ids and is listed by `cmr doctor`, it does not break other checks).

```python
from cmr.engine import Check, Skip, Tap, MetaRecord, register
from cmr.model import Candidate, Finding, Severity

@register
class Black(Check):
    id = "video.black_runs"                 # profile key under `checks:`
    needs = frozenset({"probe"})            # add "decode" to force the pass without taps
    requires_filters = ("signalstats",)     # checked against `ffmpeg -filters`; missing -> ERROR
    params_schema = None                    # optional jsonschema for the profile params

    def taps(self, ctx) -> list[Tap]:       # (a) what to run in the single pass
        v = ctx.media.video[0]["index"]     # ABSOLUTE ffprobe stream index
        return [Tap(name="full", stream=v, chain="signalstats")]

    def detect(self, ctx, records: dict[str, list[MetaRecord]]) -> list[Candidate]:   # (b) stage 1
        # records["full"] = [MetaRecord(frame=int, pts_time=float, values={"lavfi.signalstats.YAVG": "64", ...})]
        ...

    def evaluate(self, ctx, candidates) -> list[Finding]:   # (c) verdict; [] means PASS
        return [ctx.finding("black run", frame_start=c.frame_start, frame_end=c.frame_end,
                            candidate=c) for c in candidates]
```
- `Tap(name, stream, chain, keys=(), inputs=())`: `inputs` = extra absolute stream indices the
  chain reads as `[in1]`, `[in2]`, ... (audio.loudness merges mono streams); `stream` is the
  main input (prefixed), time base and metadata kind. `chain` is an ffmpeg filter chain with NO metadata
  print and NO output label; it may contain internal `;`-segments whose labels are prefixed
  uniquely (video.blanking uses `bk<edge>...` for split/lut2). The engine appends
  `,metadata=mode=print:file=<tmp>` (`ametadata` for audio streams), or with `keys` one
  `metadata=mode=print:key=K:file=<tmp_i>` per key (merged per frame; prefer this: all ~28
  signalstats keys are ~840 B/frame/tap), splits the input (`split`/`asplit`) when several taps use one stream, labels every
  branch and maps it to `-f null -`. All taps of all checks run in ONE ffmpeg process per file
  (`-v error`; stderr kept in `ctx.passinfo.stderr`).
- `MetaRecord.frame`: t = exact integer `pts` x time base (stream `time_base`, else
  1/sample_rate, whichever matches every printed pts_time; none matches -> check ERROR);
  video = `round(t * fps)`; audio = frame containing the chunk start, `floor(t * fps)`.
  The printed pts_time has only 6 significant digits and is not used for frames.
  Only frames that carry metadata are printed by ffmpeg, so a frame can be absent.
- `ctx` (`CheckContext`): `check_id`, `media` (MediaInfo, mapped probe), `spec` (dict),
  `params` (profile params after ${spec.*} substitution, without `enabled`/`severity`/`quality`),
  `severity` (profile severity for a problem, default FAIL), `timeline`, `passinfo`,
  `quality` (`fast`|`high`, default high; a check lists supported modes in class attr
  `qualities`, default `("high",)`; see src/cmr/checks/CLAUDE.md).
  `ctx.finding(msg, severity=None, **Finding fields)` builds a Finding at the profile severity.
- `ctx.timeline` (`Timeline`): `fps` (Fraction), `drop`, `file_frames`, `start_frame`
  (TC of frame 0 as frame count), `tc_source` (file|spec|none), `head_frames`, `tail_frames`,
  `program_start`, `program_end` (inclusive file frame indices; None if layout does not fit),
  `tc(frame) -> "HH:MM:SS:FF"`, `segments` (head/tail layout segments `{type, start, end}` in
  file frames, inclusive; D27) and `segment(type)` (first segment of a type or None).
  Layout vs file length (D7): the spec loader checks only the layout's SHAPE (one `program`
  segment, last in head_layout; `frames` on every other segment; no program in tail_layout),
  because the file length is unknown at load time. A layout that does not fit the file
  (head + tail >= file frames) is found at run time: `Timeline.problems`, program range None,
  a `timing.layout` FAIL, and SKIPPED for the checks that need the program range (audio
  content incl. loudness, black runs, slate.claims).
- `ctx.passinfo` (`PassInfo`): `ran`, `returncode`, `stderr` lines, `decoded_frames`
  (engine counter tap on the first video stream), `command`.
- Raise `Skip("reason")` -> SKIPPED (from `taps()` too: the check is then SKIPPED without
  running detect/evaluate). Raise `engine.ConfigError("...")` for unusable
  params/spec values -> ERROR "configuration error: ..." (from taps() too). Any other exception -> ERROR
  finding ("check crashed").
- `-filter_complex_threads`: `engine.default_filter_threads()` = min(8, cpu_count//2)
  (macOS: min(8, performance cores), see "macOS" below);
  override `run_file(filter_threads=N)` / `cmr check --filter-threads N`.
  Measured (16 CPUs, 1080p ProRes, 1440 frames, s): blanking only 1:1.8 2:1.6 4:1.7 8:2.1
  16:3.6; blanking+black_runs 1:65 2:39 4:25 8:21.6 16:20.2 (decode only 0.8). 16 (= ffmpeg
  default, all CPUs) hurts small-strip taps, 1-2 starve full-frame taps; 8 is the compromise.
  black_runs dominated with full-frame `format=yuv444p,signalstats` (~19 s/1440 frames);
  now `format=yuv420p,signalstats` (high, ~9 s) or quarter-res (fast, ~1.2 s), see
  src/cmr/checks/CLAUDE.md.
- Engine fills `timecode_start/end` from `frame_start/end` for every finding; reports show
  TC + frame. Frame ranges are INCLUSIVE.
- Candidate: `{check_id, stream, frame_start, frame_end, score, evidence[]}`.
- Finding: `{check_id, severity, raw_severity, message, stream, frame_start, frame_end,
  timecode_start, timecode_end, expected, actual, candidate, evidence[], verifier, waiver_ref,
  quality, waiver}` (`quality` filled by the engine with the check's mode; null for engine errors;
  `waiver_ref`/`waiver` see Waivers below).
- Waiver location: evidence[0] keys `edge`, `kind`, `channel` (finding.evidence, else
  candidate.evidence) are part of a waiver's location. A check that emits several finding types
  for one stream and range must tell them apart with `kind` (blanking classes; audio.loudness
  `integrated`/`true_peak`/`lra`), or a waiver of one would cover the others.
- Verifier hook: `engine.VERIFIERS[check_id] = fn(candidate, ctx) -> {"decision", "p",
  "model_hash", "severity"}`; applied to findings that carry a `candidate`; the engine calls
  `Finding.lower_to()` so a verifier can only LOWER severity. Empty in v1.
- Severities: PASS < SKIPPED < INFO < WARN < FAIL < ERROR. Exit: 0 pass, 1 warn
  (0 with `--fail-on fail`), 2 fail, 3 ERROR / config error / command-line usage error
  (`cli._Parser`; argparse's own 2 would read as FAIL).
- File and run verdict (`model.file_verdict`): the worst severity, except that SKIPPED alone is
  PASS (a file whose only non-PASS results are SKIPPED shows PASS; user decision). SKIPPED
  findings stay in `summary.counts` and are listed (console without -v too). Exit code unchanged.
- `params_schema`: build it with `schemas.check_params(required, **props)` (additionalProperties
  false). `engine.validate_profile_params(profile, substituted)` runs at config time (`cmr check`
  after substitution, `cmr profiles show`): unknown param names for every check entry (enabled
  or not), values only for enabled checks once substituted; errors = ConfigError, exit 3,
  message `checks.<id>: unknown parameter(s) 'x' (allowed: ...)`. run_file still validates
  (ERROR finding) for library callers. Strict: every check (the four audio content checks
  joined in the D31 round; every stock profile, template and example pair still loads).
- Profile check entry: reserved keys `enabled` (default true), `severity` (default fail),
  `quality` (fast|high, default high), `max_findings` (report cap, see "Findings cap"; not
  passed to the check; `engine.RESERVED_KEYS`); everything else is params. Spec values reach checks only via `${spec.*}` refs in the profile
  (whole-value refs keep type; pass whole sections like `timing: "${spec.timing}"` when a
  check needs optional keys). Substitution is LAZY for checks with `enabled: false`
  (`config.resolve_profile`): their entries keep the refs verbatim, so a spec without e.g. an
  audio section loads a profile whose audio checks are off; an enabled check with a missing key
  is still a ConfigError (D4). Spec scalars that checks treat as "not specified" may be null:
  video width/height, timing file_start_timecode / program_start_timecode /
  program_duration_frames, audio sample_rate / bit_depth (`schemas._opt_int`).

## Image sequences (D5; built 2026-11-30, report schema 1.6) - `exr.py`, `sequence.py`, `media.py`
- Arguments (`cmr check`/`cmr probe`, job `inputs.mattes`; `sequence.parse_arg`): `DIR/sh.####.exr`
  (hashes = padding asked for), `DIR/sh.%04d.exr` (`%%` = literal %), one frame `DIR/sh.1001.exr`
  (an .exr always means its sequence), or a folder with exactly ONE sequence (several = error
  listing them). Only `.exr` (any case) is a sequence (`is_sequence_arg`: suffix or folder; a movie
  named `spot#1.mov` stays a file). Frame number = LAST digit run before the extension. Dot-files
  (`._x`) ignored. Job `input:` (pick latest) still picks FILES only.
- Scan (`open_sequence`): frames, `missing`, `duplicates` (one number, several names), `padding`
  (one width = W; differing widths without leading zeros = 0 unpadded; else None + `odd_names`),
  every frame's EXR header via `exr.read_header` (pure Python: magic, version flags, attribute list;
  reads 64 KiB, more if the header is longer; first part only for multi-part). Verified against
  OpenImageIO 3.2.2 / 2.5.18 on ffmpeg- and OIIO-written files. Cost: one small read per frame.
- Time model (D6): FILE frame index = frame number - first number; gaps keep their place, so
  timecodes stay continuous; findings carry file frames + TC and (sequence checks) evidence
  `frame_numbers`. `MediaInfo.kind == "sequence"`, `.sequence` = SequenceInfo, `path` = display
  pattern `DIR/sh.####.exr`, `container` `image_sequence`; video[0] from ffprobe of the FIRST frame
  file, then overridden: `nb_frames` = first..last, `fps` = EXR `framesPerSecond` (either case: OIIO
  3.2 writes `FramesPerSecond`) or None (timeline falls back to spec `video.fps`, else 25 with a
  problem, as for files), width/height = display window, `channels`, `pixel_types`, `compression`;
  timecode = first frame's `timeCode` attribute (`timecode_source` "exr timeCode"), else spec.
- Verified ffmpeg facts (6.1.1 dev machine AND conda-forge 7.1.1, same results): ffprobe of one .exr
  says r_frame_rate 25/1 (image2 default) whatever framesPerSecond says, pix_fmt gbrpf32le /
  gbrapf32le for half AND float (decoder output), color_transfer linear, NO timecode tag even when
  the EXR has timeCode; image2 `-framerate R -start_number N -i pat` STOPS at the first missing
  number ("Could not open file"); the concat demuxer gives non-monotonic dts. EXR decoder option
  `-apply_trc` (`ffmpeg -h decoder=exr`): linear 0.02 measures signalstats YAVG 20 without, 36 with
  `-apply_trc bt709` (both builds).
- Main pass input (`media.ffmpeg_input`): `-apply_trc bt709 -framerate FPS -start_number FIRST -i
  DIR/printf` when no gaps, no duplicates, one padding; otherwise numbered symlinks `f%08d.exr`
  (0..N-1) in the pass temp dir and a frame map (pass frame k -> file frame), applied to every
  tap's records (`engine._remap`). Time base for sequences = 1/FPS (ffprobe's 1/25 is wrong).
  `-apply_trc bt709`: EXR is scene-linear, the chains' thresholds are video codes; BT.709 OETF only,
  no gamut conversion (documented, not silent). `file_identity` of a sequence: total size, frame
  count, first MiB of first frame + last MiB of last.
- Which checks run (`Check.media_kinds`, default `("file",)`): on a sequence a file-only check is
  SKIPPED "not applicable to an image sequence (reads movie container, codec or audio data)"; a
  sequence-only check is LEFT OUT of a movie run (logged INFO), so movie reports are unchanged.
  Opted in: filename, timing.*, decode.errors (expects the EXISTING frame count), video.resolution,
  video.fps (one rate; SKIPPED when no framesPerSecond), video.black_runs, video.blanking. New:
  `sequence.frames` (missing runs at severity; duplicates and mixed padding at `naming_severity`,
  default warn), `sequence.headers` (unreadable headers; `size`/`data_window` (only when size
  equal)/`channels` ("R:half ...")/`compression`/tiled/deep/multipart differing from the first
  readable frame, one finding per run; `timeCode` not following the frame numbers; param
  `timecode: false` turns that off). Both in `final.yaml` (so every stock profile).
- A sequence whose frames differ in size: the ffmpeg pass decodes only part (decode.errors says
  how many); sequence.headers names the frames.
- Known limits: per-finding WAIVERS on sequences cannot fingerprint (waivers.Fingerprinter opens the
  path with ffmpeg as a movie): matching fails = "content changed"; category waivers work. DPX and
  other formats: not supported (needs a header reader). Slate checks run on sequences
  (D27 addendum; checks/slate/CLAUDE.md "EXR sequences"); `sequence.parse_arg/open_sequence`
  take `exts=` (default EXR only); `IMAGE_EXTS` (.exr .jpg .jpeg .png .tif .tiff) is used for
  the job's OFFLINE only (no headers for non-EXR); finals and mattes stay EXR. Report path is
  the argument as given (folder, pattern or frame), `files[].sequence` has the display pattern.

## Analysis tier (D39; built 2026-11-30) - `analysis.py`, `checks/nonfinite.py`
Optional checks on decoded frames as numpy arrays (D36/D37 build on this). Core stays PyYAML +
jsonschema + ffmpeg: nothing imports numpy/OpenImageIO/akcommon at module import.

```python
from cmr.analysis import AnalysisCheck        # subclass of engine.Check
from cmr.engine import register
from cmr.model import Candidate

@register
class DarkFringe(AnalysisCheck):
    id = "comp.dark_fringe"
    requires_modules = ("numpy", "cv2")       # top-level names, find_spec (cheap); + frame modules
    requires_inputs = ("mattes",)             # edit | offline | mattes (job.yaml inputs:, D38)
    qualities = ("fast", "high")              # fast: frames.step(ctx) == 5
    params_schema = check_params(threshold={"type": "number"})

    def analyse(self, ctx, frames):           # replaces detect(); runs after the ffmpeg pass
        m = ctx.inputs.mattes[0]; mseq = m.sequence(); msrc = m.frames()
        out = []
        for i, rgb in frames.iter(step=frames.step(ctx), width=1024):  # i = FILE frame index
            k = m.pair(ctx.media, i, mseq)    # matte file frame index or None
            alpha = msrc.read(k, channels=(m.channel,)) if k is not None else None
            ...
            out.append(Candidate(self.id, 0, i, i, score, [{"kind": "dark_fringe", "bbox": [...]}]))
        return out

    def evaluate(self, ctx, cands):           # as for every check: ctx.finding(...)
        return [ctx.finding("...", frame_start=c.frame_start, frame_end=c.frame_end,
                            candidate=c, evidence=c.evidence) for c in cands]
```
- Requirements: `AnalysisCheck.taps()` calls `requirements(ctx)` BEFORE the pass: missing modules
  (own `requires_modules` + the frame source's: file = numpy, akcommon; sequence = numpy,
  OpenImageIO) or a missing job input (`analysis.INPUT_MODULES`: edit -> akcommon; offline ->
  numpy, akcommon; mattes -> numpy, OpenImageIO) = SKIPPED with "needs Python module(s) X (not
  installed): install the analysis tier: install.sh --with-analysis" / "needs the job input
  `mattes` (job.yaml `inputs: mattes:`)". Never ERROR. Default `media_kinds` both kinds.
- `FrameSource` (`analysis.open_frames(ctx)`; `detect()` opens and closes it): `kind`,
  `encoding` ("video_rgb" | "exr_float"), `count` (frames on the timeline incl. gaps), `available`
  (readable file indices), `width`/`height` (native; EXR display window), `channels` (default),
  `read(index, channels=None, width=None)` -> float32 [h, w, c], `iter(start=0, stop=None, step=1,
  channels=None, width=None)` -> (index, array), `step(ctx)`. `width` = area reduction (box, integer
  cell edges, height keeps aspect rounded to even). `FrameMissing` for a gap / outside the file.
  - Movies (`MovieFrames`): akcommon.editorial.decode (`probe`, `FrameReader(info, width, hwaccel=
    "none", start, count, ffmpeg)`): RGB 0..1 FULL range (legal->full once in swscale from the range
    tag; untagged YUV assumed legal, `frames.info.range_assumed`), transfer as encoded; CPU decode
    (no NVDEC: comparable results). read(i) seeks `-ss` before `-i`; iter decodes once and skips
    for step > 1. Tested: read(i) == iter frame i on ProRes 422 10-bit (6.1.1 and 7.1.1).
  - EXR (`ExrFrames`): OpenImageIO `ImageInput.open`/`read_image(0, 0, chbegin, chend, "float")`
    (signatures from `help()` on OIIO 3.2.2; also run on 2.5.18): values AS STORED (no transfer,
    gamut or range change; negatives and > 1 kept; NaN kept), data window placed in the display
    window (outside = 0, overscan cut). Default channels R,G,B when all present, else all;
    `all_channels` lists the file's. `read_exr(path, channels)` is the single-frame helper.
- Run integration: same `cmr check` run, after the ffmpeg pass (analysis checks have no taps;
  since 2026-12-01 they run concurrently, see "Concurrent analysis checks" below; findings
  still in id order). `--quality`, findings cap, waivers (category; per-finding fingerprints
  only for movie files), logging (paths redacted) apply unchanged. Run modes (D26): the decode
  ffmpeg and numpy inherit nice/limits; `ctx.threads` = the run's filter-thread budget (2 in
  background mode) for checks that set torch/OpenCV threads (not enforced by cmr).
- CheckContext gained (additive): `inputs` (JobInputs or None), `ffmpeg_bin`, `ffprobe_bin`,
  `threads`. Check gained `media_kinds`, `requires_inputs`.
- D37 additions (additive): `Check.default_severity` (default "fail"; the profile entry's
  `severity` wins; comp.* use "warn"); `CheckContext.used_inputs` (list): OPTIONAL job inputs a
  check actually used (comp.* append "mattes"/"edit" when given and read); the engine reports
  `requires_inputs + used_inputs` in report 1.6 `inputs.used`. Optional inputs never SKIP.
  Comp checks: src/cmr/checks/comp/CLAUDE.md.
- Built-in: `image.nonfinite` (sequence only, off in stock profiles): NaN/Inf per frame over ALL
  channels; one finding per run of affected (sampled) frames with max pixel count and channels.
- `cmr doctor`: `analysis tier: available (numpy V, OpenImageIO V, cv2 V, torch V, akcommon V)` /
  `partly installed (...); missing X: install the analysis tier: install.sh --with-analysis` /
  `not installed`; never a doctor problem. OIIO 2.5 has no `__version__` (VERSION_STRING used).
- Caution for tests/tools: a user site-packages (e.g. numpy in ~/.local) leaks into a conda
  python; run env pythons with PYTHONNOUSERSITE=1 (the launcher uses `-I`).

### Concurrent analysis checks, frame store, fast box shrink (2026-12-01)
Results are IDENTICAL to running the checks one after the other (report JSON compared field by
field on the 4K perf set, fast and high, against the pre-change code 558258b).
- **Concurrency** (`engine.run_file`): checks with a `concurrency` key (AnalysisCheck: the
  class attribute `concurrency_group`, default the check id; `offline.colour/content/matte`
  share group `offline` because they share `pipeline.prepare()` / matte caches at module level)
  run in a ThreadPoolExecutor, one task per group (the group's checks in profile order); all
  other checks run in the main thread meanwhile. `engine.analysis_workers(budget, groups)` =
  min(groups, thread budget) (budget = filter threads: engine default min(8, cpus/2), 2 in
  background, the --jobs share, or --filter-threads); env `CMR_ANALYSIS_WORKERS=N` overrides
  (1 = sequential, for diagnosis). Findings are collected in profile order after all tasks
  end, so ordering never depends on which check finished first; `run_one` keeps the old body
  (Skip / ConfigError / crash -> that check's SKIPPED / ERROR finding; per-check log lines
  unchanged, from the worker thread). numpy, OpenCV and OpenImageIO release the GIL (measured:
  8 threads give 3-5x on EXR decode and the box shrink).
- **Library threads pinned** (`analysis.pin_threads`, in the main thread when the store opens
  and at the start of every worker task): torch 1 thread, OpenCV = budget. Found while proving
  identity: `torch.set_num_threads(1)` (offline.*, source.colour alignment) also sets numpy's
  MKL BLAS threads, and np.linalg.lstsq gives different low bits with 1 vs 12 MKL threads
  (verified with a probe), so before this change source.colour's numbers depended on whether
  offline.colour had run before it (alphabetical order). OpenMP/MKL thread counts are PER
  CALLING THREAD: pinning only in the main thread did not help (verified).
- **Frame store** (`analysis.FrameStore`, `frame_store(threads)` context manager; active one in
  `analysis._STORE[0]` during the analysis phase of one file, so ExrFrames from `open_frames`
  and from job inputs (`MatteInput/SourceInput.frames()`) share it without a ctx): EXR reads at
  REDUCED width (width < native) are kept by key (path, channels, width), LRU bounded by
  `STORE_BYTES` (1 GiB; entries > budget/4 not kept); full-size reads (width None/native, e.g.
  image.nonfinite) bypass it. A frame being decoded is decoded once (others wait on its Future);
  get() always returns a COPY (a check changing its array in place cannot change another
  check's input). Read-ahead: an ExrFrames read that continues the previous one of the same
  (channels, width) by a step of 1..8 (either direction) prefetches the next `2 x threads`
  frames on the store's pool (`threads` = budget); a failing read-ahead is dropped silently
  (the real read raises as before). The log line `frame store: {miss, wait, hit, prefetch,
  evicted}, peak N MB` closes each file. MovieFrames (offline movie, movie renders) unchanged.
- **Box shrink** (`analysis._shrink`): `_box_sum` reproduces `np.add.reduceat` BIT FOR BIT
  (numpy 2.5.5: reduceat = a0 + pairwise(a1..a(n-1)), numpy's pairwise sum with 8 accumulators
  for 8 <= n <= 128, split above) with whole-plane vector adds: 10-25x faster at 4K
  (0.33 s -> 0.014-0.10 s per RGB frame; it was 3x the EXR decode). Only exception: the SIGN of
  a NaN produced inside a cell from +Inf + -Inf. The old definition stays as
  `_shrink_reduceat`; `tests/unit/test_analysis_cache.py` compares both (cell sizes 1..300,
  1-4 channels, NaN/Inf), so a numpy change that alters reduceat's order is caught.
- Measured (16-CPU dev box, cpu-mode fast: OMP/MKL 12 threads; `tests/perf/make_perf_set.py`
  4096x2304 half EXR, 151 frames + slate, offline 135 JPG, 1 matte, 2 plates; page-cached local
  disk, so I/O latency of a network mount is NOT in these numbers): fast 128 -> 40 s, high
  258 -> 138 s. Per check in seconds, old / new sequential (CMR_ANALYSIS_WORKERS=1) / new
  concurrent (concurrent per-check times include CPU contention):
  fast: offline.colour 61 / 12 / 15, inputs.matte_stability 45 / 26 / 37, source_offset
  10 / 1.8 / 4.2, matte_offset 3.6 / 0.7 / 1.7, source.colour 3.3 / 1.2 / 4.5, nonfinite
  2.5 / 2.5 / 5.8; whole file 128 / 47 / 41. high: offline.colour 67 / 15 / 25,
  matte_stability 139 / 120 / 134, source_offset 23 / 5.3 / 11, matte_offset 6.9 / 1.4 / 4.8,
  source.colour 8.3 / 3.0 / 14, nonfinite 12 / 12 / 24; whole file 260 / 160 / 138 (main pass
  2.8-3.2 s in all). The critical path is now inputs.matte_stability's OWN compute (DIS
  optical flow, Gaussian blurs, numpy reductions in comp/flicker.py; 28 s of CPU in fast,
  single-threaded): parallelising its per-run analysis is the next lever (not done: outside
  this round). Memory: Python peak RSS ~1.6-2.1 GB (store <= 1 GiB), ffmpeg main-pass child
  peak ~4.6 GB, unchanged.

## Job `inputs:` (D38; report schema 1.6) - `inputs.py`, `config.job_inputs`
- `inputs: {edit: PATH, offline: {file, edit, colour}, mattes: [{folder, pattern, channel}]}`
  (JOB_SCHEMA, additionalProperties false at every level; `offline.file`, matte `folder` and
  `pattern` required; `pattern` has no `/` and must be an EXR sequence name; `colour` matches
  `^[A-Za-z0-9][A-Za-z0-9_.+-]*$`, default `rec709` = display-referred Rec.709/BT.1886 (D36); the
  D36 check decides which names it understands; `channel` default `A`). Paths resolve like the
  job's other paths and MUST exist: ConfigError exit 3 (`job inputs: edit PATH not found`).
- `job_settings()["inputs"]` -> `JobInputs.from_settings` in `cmr check` -> `run_file(...,
  inputs=)` -> `ctx.inputs` (None without the block). `JobInputs.has(name)`, `.given()`,
  `.read_edit("edit"|"offline", fps)` (akcommon.editorial.editxml.Edit), `.cuts(timeline,
  which="edit")` -> sorted FILE frames f with a cut between f-1 and f (every event's rec_in and
  rec_out, all tracks, inside 1..file_frames-1). Placement: EDL by record TC (f = record_start +
  rec - timeline.start_frame) when the file has a TC source; otherwise edit frame 0 = program start
  (else 0). InputError when the edit rate differs. UNVERIFIED on real exports (unit-tested on a
  hand-written CMX3600). `MatteInput.sequence()`, `.frames()` (ExrFrames), `MatteInput.pair(media,
  i, matte_seq)`: EXR final = same frame NUMBER; movie final = matte first + i; None = no frame.
- Report 1.6 (additive; `cmr waive` accepts 1.0-1.6): top-level `inputs: {given {edit, offline,
  mattes}, used {input: [check ids]}}` only when the job file has `inputs:`; "used" = checks that
  declare the input and ended with a result other than SKIPPED/ERROR (engine `inputs_used` per
  file, merged by build_report). Also `files[].sequence` (summary) for sequences.
- Frame offsets (D38 addendum, built 2026-11-30): `inputs.offline.offset` and per matte
  `offset` (integer, may be negative). Meaning: render frame = input frame + offset, by frame
  NUMBER (a movie: its file frame index). Not given = None (pairing uses 0; the measurements
  then report INFO with the measured value). `MatteInput.pair` is an INSTANCE method now
  (reads self.offset): EXR final number R pairs matte number R - offset; movie final file
  frame i pairs matte first + i - offset. Measured by offline.colour (shot mapping,
  checks/offline/CLAUDE.md) and `inputs.matte_offset` (comp/CLAUDE.md "Matte offsets").
- Offline image sequences: an `inputs.offline.file` that `inputs.is_image_sequence` accepts
  (folder, `#`, printf `%0Nd`, or an IMAGE_EXTS suffix) is scanned with
  `open_sequence(read_headers=False, exts=IMAGE_EXTS)` at config time (no frames / wrong type
  = ConfigError); the `offline` dict gets `sequence: bool` and `offset`.
- Input coverage: check `inputs.coverage` (INFO line per input; comp/CLAUDE.md).
- Source plates (D41, built 2026-12-01): `inputs.sources: [{file, colour, offset}]` (JOB_SCHEMA,
  additionalProperties false; `file` required: an EXR sequence pattern, printf form, one frame or
  a folder with one sequence, scanned at config time, ConfigError when missing / not EXR;
  `colour` = colour space name, default None = the render's working space; `offset` as for
  mattes). `config.job_inputs` adds the `sources` key only when given (older dict shapes
  unchanged). `inputs.SourceInput(file, colour, offset)`: `.name` (sequence display name),
  `.sequence()`, `.frames()` (ExrFrames), `.pair(media, i, seq)` (number - offset, as
  MatteInput). `JobInputs.sources`, `has("sources")`; `given()` has `sources` only when given
  (report 1.6 schema: optional `inputs.given.sources`, additive, schema version unchanged).
  `analysis.INPUT_MODULES["sources"] = (numpy, OpenImageIO)`. Checks: `inputs.coverage` (one
  line per plate), `inputs.source_offset` (inputs_offset.py), `source.colour`
  (checks/source/CLAUDE.md).
- Offline matte declaration (D36 addendum): `inputs.offline.matte: none | {aspect: N}` and
  `inputs.offline.ignore_regions: [{x0, y0, x1, y1}]` (frame fractions, as slate templates;
  x1 > x0 and y1 > y0 or ConfigError); both keys appear in the offline dict only when given.
  Used by offline.matte / offline.colour / offline.content (checks/offline/CLAUDE.md).
- Shot type (D42): `job.shot_type: plain | split_screen | comp` (JOB_SCHEMA `job` and
  SPEC_SCHEMA `job`; job data, merged into the spec as the other job keys, read by
  offline.content as `ctx.spec["job"]["shot_type"]`); not set = inferred from the number of
  `inputs.sources`.

## job.yaml as the entry point (D31; report schema 1.4)
- Job file (`config.JOB_SCHEMA`, `job_version: 1`): sections `job` / `deliverables` / `slate`
  (merged into the spec as before, D27) plus top-level run keys `spec`, `profile`, `waivers`,
  `output`; `job.id` = short job id (`^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$`; `*` reserved). All
  paths relative to the job file (`config.job_settings`); `profile` stays a stock name unless
  it has a `/` or ends in .yaml/.yml. A job file without the new keys works as before.
- Which job file (`config.find_job`): `--job PATH`, else `--job-dir DIR` (DIR/job.yaml), else
  `./job.yaml` when it exists, unless `--no-job` (the three are mutually exclusive; on `cmr
  check` and `cmr waive`). An explicit one that is missing = config error (exit 3). When
  ./job.yaml is picked up by itself, `cmr check` prints `job file: PATH (job ID)` to stderr.
- `cmr check` (`cli.apply_job`): options win; the job fills only what the command line left
  out: spec, profile, waivers (the job's `waivers`, default `waivers.yaml` next to job.yaml,
  used only when the file exists: no waiver file yet = no waivers, logged), `output` (report
  folder; it also turns `--report json` on, also when `-o` moves the folder). Without spec or
  profile from either side: `error: --spec and --profile required: ...` exit 3. `--spec` and
  `--profile` are no longer argparse-required.
- Report 1.4 (additive): `summary.job_id` (job file `job.id`, null without one; a spec sheet's
  own `job.id` is not used), `waivers.foreign`; console `JOB <id>` line before `RESULT`, and
  `foreign N` + `foreign (job X, not applied): Wnnnn ...` lines. Log `check:` line: job file
  (redacted path), job id (redacted `name` token in default mode) and how it was found.
- Waivers carry the job (`waivers.split_job`): an entry with `job: <id>` applies only to runs
  of that job id; `job: "*"` to every job; an entry WITHOUT `job` (files from before D31)
  applies to every run (backward compatible); entries of another job (or any `job:` entry in
  a run without job id) are skipped and listed in `waivers.foreign` (with `job`). Summary
  entries carry `job` when set. Waiver file version unchanged (1/2): `job` is an optional key.
- `cmr waive` (`cli._waive_job`): in a job (same three options) the default `-o` is the job's
  waiver file (else ./waivers.yaml) and new entries get `job: <job.id>`; without a job file the
  report's `summary.job_id` is stamped; a report of another job than the job file = error;
  `--any-job` stamps `job: "*"`. Listings show the media path relative to the job folder (else
  the cwd), or the base name when outside it (`cli._short`, symlinks not resolved).
- Missing `${spec.*}` keys raise `config.MissingSpecKey` (a ConfigError; `str()` unchanged:
  `missing spec key ${spec.x} (no 'x')`) with `where` (`profile check ID (profile 'P')`, or the
  job section); `explain(spec_path, job_path)` is what `cmr check` / `cmr profiles show` print:
  the field as YAML path (`audio: loudness:`), the spec sheet path, for job sections
  (job/deliverables/slate) the job file (or "none is in use"), "switch that check off" for
  profile checks, and the guide section "Spec sheets: the job facts".
- `cmr doctor` also prints `log: PATH` and `job.yaml in the current folder: none | PATH (job
  ID) | PATH - INVALID: ...` (informational, never a doctor failure).

## Shot list: one job file per production (built 2026-12-01) - `shots.py`, `jobinit.py`, `config.load_job_full`
- Job file key `shots: FILE.csv` (JOB_SCHEMA; relative to the job file, `~` allowed). With it the
  job file is the PRODUCTION's: every string may use `{shot}` (the shot name) and
  `{shot.COLUMN}` (a cell; normalised header name; blank cell or unknown column = ConfigError);
  values of keys ending in `_regex` get the value `re.escape`d. Token regex `shots.TOKEN`
  = `\{shot(?:\.([A-Za-z0-9_]+))?\}`, so `{file.shot}`, `{job.x}`, `\d{3}` are untouched. A job
  file WITHOUT `shots:` that uses a token = ConfigError; `--shot` on it = ConfigError.
- CSV (`shots.load`): `csv.reader`, utf-8-sig, headers through `deliverables.norm_header`, NFC
  cells, blank lines skipped; error text `shot list PATH row N ...` (N = CSV line, header = 1).
  Columns `shots.COLUMNS` = shot (required, `SHOT_NAME` `^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$`, it
  goes into paths), frames (required COLUMN; int >= 1), handles (`H/T` or `N`; `head` = H),
  type (plain|split_screen|comp), matte_offset, offline_offset (ints, may be negative), base
  (base plate: digits = 1-based position in `inputs.sources`, else a substring that must occur
  in exactly ONE source file NAME after substitution; that entry gets `role: base` and the
  others lose theirs, the order is kept; without a base cell the job's `role: base`, else the
  first source, is the base plate; with `sources` the base must be selected), mattes (`none`
  only: `Shot.no_mattes`), sources (`;`-split, each by `shots._plate` = the same number/text
  rule as base; empty entries and a plate selected twice = ConfigError), skip
  (yes/y/x/true/1/skip vs blank/no/n/false/0), notes (ignored); user columns `x_*` (ignored,
  usable as tokens). Unknown/duplicate/missing columns, a header-less column, extra cells, a
  duplicate shot = ConfigError. Blank cell = not set.
- Mapping (`shots.apply` after substitution, then the job dict is validated against JOB_SCHEMA
  again): handles -> `job.handles`, type -> `job.shot_type`, matte_offset -> `offset` of EVERY
  `inputs.mattes` entry, offline_offset -> `inputs.offline.offset`, mattes `none` ->
  `inputs.mattes` removed (with matte_offset = ConfigError), sources -> `inputs.sources`
  reduced to the selected entries in the job file's order BEFORE job_inputs validates paths
  (unselected plates need not exist; the D42 inference counts the selected ones); `role: base`
  = the base cell's plate (must be selected, else ConfigError), else the job's `role: base`
  plate when selected, else the first selected one; base -> source order (no
  sources = ConfigError; index out of range / 0 or >1 name matches = ConfigError); else the head handle becomes
  `inputs.offline.offset` when the job file sets none. A SET cell OVERRIDES the job file (the job
  file holds production defaults); an offset column without that input = ConfigError. frames ->
  spec `timing.program_duration_frames` in `build_spec` (`config.apply_shot_frames`): blank +
  spec without the count = ConfigError ("required"); spec and shot list both set and different
  = ConfigError (like spec vs job file). The comp_job template spec therefore leaves it out.
- API: `config.load_job_full(path, shot) -> (job, sha, shots.Shot|None)` (`load_job` wraps it);
  `job_settings(path, shot=None)` adds `shot` {name, row, csv, skip, frames} (None without a
  list) and prefixes input errors with `shot NAME (CSV row N)`; `build_spec(..., shot=None)`;
  `job_shots(path) -> (csv, [Shot], raw job dict) | None`. A list without a shot =
  `shots.ShotRequired` (a ConfigError): "give --shot NAME, --shots A,B or --all-shots".
- CLI: `cmr check --shot NAME | --shots A,B | --all-shots` (mutually exclusive). `cli.check_one`
  is the old cmd_check (prints `shot: NAME (CSV row N)` to stderr, logs the shot redacted as
  `name`, sets `a.result` {worst, exit, report}); `cli.check_batch` runs check_one per shot on a
  copy of the Namespace (`=== SHOT name (k of n) ===` on stdout), continues after config errors
  (`_LAST_ERROR` keeps the first line), prints `BATCH PATH: N shot(s)[, skipped (shot list
  skip): ...]`, one `  SHOT name  WORST (exit N)  report: PATH | config error: ...` per shot and
  `BATCH RESULT WORST (exit max)`; exit = max of the shots' exit codes. FILE arguments with a
  batch = usage error. `--shots` runs the named rows even when marked skip. Report folders: the
  job's `output` per shot; when it is shared (`-o DIR`, `output` without `{shot`, or `--report
  json` without output) each shot gets `DIR/<shot>/` (same run id in every file name: one
  process).
- Report (additive within 1.6): `summary.shot` (only with a shot list); console `JOB id SHOT
  name`. `cmr waive`: `--shot NAME`; without it, with a job file that has a list, the report's
  `summary.shot` selects the waiver file (a different `--shot` = error); `--category` (no
  report) needs `--shot`. `cmr profiles show --job J --shot NAME`.
- Waivers per SHOT (template `waivers: waivers/{shot}.yaml`): per-finding waivers fingerprint a
  picture, so one shared file would show other shots' waivers as stale / "content changed".
  A production-wide category waiver goes into each shot's file (or point `waivers:` at one file
  without `{shot}`, which is allowed).
- `cmr shots list [SHOT...]` (`cli.cmd_shots`, read only): per row the cells (`frames MISSING`,
  `SKIP`), then per path of the substituted job dict (`load_job_full`) input folder, offline
  (sequence: `N frames A-B`), mattes, sources, output/waivers (exists / not yet), then what
  `check` would load and pick (`job_settings` + `build_spec` + `pick_input`: `picks NAME
  (version V of K)`); problems per shot; exit 3 when any shot has one.
- `cmr doctor` with a shot-list job.yaml: validates the job file and the whole CSV and prints
  the count (per-shot paths: `cmr shots list`).
- `cmr job init SHOT_ROOT [--job-dir DIR (default .)] [--shot NAME (default basename)] [--depth
  N (8)]` (`jobinit.run`): `os.walk` without following symlinked folders, dot entries skipped;
  sequences = files `^(.*?)(\d+)(\.ext)$` with IMAGE_EXTS grouped per folder/prefix/suffix (first
  EXR frame's header via `exr.read_header`), movies .mov/.mp4/.mxf/.m4v. Classification:
  version folders = folder name `...v<digits>` holding exactly one EXR sequence, grouped by
  parent; the render parent = the group whose folders contain the shot name, then the most
  versions; offline = non-EXR sequences + movies, those under ref/offline/editorial/edit/cut
  first, image sequences before movies; EXR with `matte` in the relative path = matte
  candidates (channel hint A if present else R), `plate|source|src|scan` = source plates, rest
  = other. Draft: absolute paths with the shot name replaced by `{shot}`, single-quoted;
  `input:` and the first offline candidate active, mattes/sources COMMENTED (the user names
  them), offsets and colour as `CHECK:` comments, EXR header attributes containing
  chroma/colo/aces/gamut/space/transfer as comments; `inputs:` commented out when nothing is
  active. shots.csv: `shot,frames,handles,type,notes` with frames EMPTY and the measured count
  only in `notes` (user rule: the expected count never comes from the render). Refuses to
  overwrite job.yaml/shots.csv; `protect.guard_output` on both targets. Tests:
  `tests/unit/test_shot_list.py`, `tests/unit/test_job_init.py`, `tests/test_shot_list_media.py`.

### Parallel shots (`cmr check --jobs N`, 2026-12-01) - `batch.py`
- `--jobs N` (int >= 1, default 1; usage error exit 3 otherwise) applies to `--shots` /
  `--all-shots` only (with one run it prints a note and checks normally). N = 1 (or one shot)
  is exactly the old sequential loop. N > 1: `batch.run_parallel` = ProcessPoolExecutor with
  the **spawn** context (no fork: torch/OpenCV/OIIO thread pools; `python -m cmr` is safe
  because multiprocessing never re-runs a `*.__main__` module in a spawned child:
  multiprocessing/spawn.py line 256, Python 3.12.16), min(N,
  shots) workers, each shot = `cli.check_one` on its own Namespace copy (`thread_cap` set).
- Output: a worker's fd 1 / fd 2 are redirected to temp files for the shot (ffmpeg and C
  libraries included); when the shot finishes the parent prints `=== SHOT name (k of n;
  finished j of n) ===`, the shot's stderr, then its stdout. Then the BATCH lines in shot-list
  order (identical to sequential). A crash inside check_one = that shot's ERROR (`internal
  error: ...`, traceback in its block and the log), a dead worker process = `worker failed`;
  the batch goes on (sequential mode still lets an unhandled exception end the run, D8).
- Threads per worker (`batch.worker_threads`): per = max(1, cpus // N), cpus =
  `len(os.sched_getaffinity(0))` (cpu_count on macOS). Env set in the worker initializer before
  anything heavy is imported (`batch.THREAD_ENV`: OMP/MKL/OPENBLAS/NUMEXPR_NUM_THREADS,
  OPENCV_FOR_THREADS_NUM, OPENIMAGEIO_THREADS = per; a variable the user set is kept). Verified
  on the analysis env: OMP_NUM_THREADS -> torch.get_num_threads (2.8) and cv2.getNumThreads
  (4.12, OpenMP framework); OPENIMAGEIO_THREADS -> OIIO `threads` and `exr_threads` (2.5.18);
  numpy BLAS = MKL (libblas -> libmkl_rt). ffmpeg filter threads = min(mode or engine default,
  per) unless `--filter-threads` (logged as `--jobs worker, N CPU(s)`); ctx.threads follows,
  so cv2.setNumThreads(ctx.threads) and the stringout workers do too.
- Run mode: the parent applies `--mode` before starting workers (children inherit nice/ionice/
  RLIMIT_AS) and each worker re-applies it in check_one. RLIMIT_AS (background) is per process.
- Log (D29): the parent's setup() rotates; workers get `log.worker_state()` (level, path,
  privacy, salt, run id, redaction registry) and `log.setup_worker()` appends to the same file
  WITHOUT rotating (a worker rotating would move the file under the parent's open fd). Run id
  is SHARED: one `cmr check` invocation = one run, as in the sequential batch; lines of
  different shots differ by pid and `file=`; report names keep `<date-time>_<run id>` (one
  folder per shot, so no clash). Tests: `tests/unit/test_batch.py`, the two `parallel` tests in
  `tests/test_shot_list_media.py` (identical reports and BATCH lines vs sequential, config error
  per shot, one log file / one run id / two worker pids, no rotated file).
- Measured (16-CPU dev box, 4 shots of the 4K perf set, `--mode background --quality fast`,
  page-cached local disk): --jobs 1 151 s (316 % CPU), 2 106 s (612 %), 4 98 s (1080 %, 4
  CPUs per worker; each shot 97 s instead of 37-40 s alone: CPU-bound). One shot in
  background takes as long as in foreground (38 vs 40 s): the critical path is single-threaded.
  Per shot ~120 CPU-seconds (fast), ~3 busy cores on average; memory per worker: Python
  ~1.6-2.1 GB + the ffmpeg main pass ~4.6 GB at its start (all workers start their pass
  together). Reports of every shot identical for N = 1, 2, 4, and equal to a foreground run
  apart from `summary.mode`.
- Suggested N on a 64-core workstation in background mode (EXTRAPOLATED from the 16-CPU
  numbers, verify there): about cpus // 8 = 8 (~3 busy cores each = ~25 of 64 cores, leaving
  the machine usable), but no more than free RAM / 8 GB (pass + Python per worker); 4 when
  RAM is tight. Network mounts add read latency that more workers hide (not measured here).

## Job `input:` + spec `job.filename_regex` (report schema 1.5; 2026-10-27)
- Job file `input: {folder (required), pattern (default "*"), pick (only `latest`)}`
  (`JOB_SCHEMA`, additionalProperties false; pattern must not contain `/`). `folder` resolves
  like spec/profile/output (`config.job_settings`: absolute, `~`, else relative to the job
  file's folder) -> `js["input"]` (None without the block).
- Spec `job.filename_regex` (`SPEC_SCHEMA`; may also come from the job file's `job:` section,
  merged as usual): Python regex, `re.fullmatch` on the file NAME (`MediaInfo.name`, NFC).
  `config.filename_regex(job)` compiles it; invalid regex, or given together with
  `job.filename` / `job.naming_pattern` = ConfigError "give only one" (checked in `build_spec`,
  so exit 3 before anything runs; the filename check calls it too -> ERROR "configuration
  error" for library callers). Filename check: mismatch = `filename: expected a name matching
  '<regex>', got '<name>'` (expected = regex, actual = name) at the check severity; no tags used.
- `cmr check` FILE is `nargs="*"`. `cli.apply_job`: no FILE and no job `input` = usage error
  `no file to check: ...` (exit 3). `cli.pick_job_input` (after build_spec + profile, inside the
  config-error block): FILE arguments win (log INFO "job file's `input:` is ignored"); else
  `config.pick_input(js["input"], spec["job"])`: candidates = `os.listdir(folder)` names that
  are files, do not start with `.` (AppleDouble `._*`), `fnmatch.fnmatchcase(nfc(name),
  pattern)`; each candidate `fullmatch`ed (NFC) against the regex; group `version`
  (`config.VERSION_GROUP`) must be ASCII digits -> int. latest = highest int (NOT mtime).
  ConfigError (exit 3): folder missing; no regex or no `version` group (message shows
  `(?P<version>\d+)` and the example `^Color_6K_v(?P<version>\d+)\.mov$`); no conforming
  candidate (lists what the glob found, or "nothing"); ANY two conforming candidates with the
  same version number (both listed, e.g. `v4` + `v04` with `\d+`). Non-conforming candidates
  (regex mismatch, non-numeric version) = notices `{severity: WARN, file, message}`, never
  silent. stderr `input: NAME (version N) from FOLDER[; K file(s) not considered, see NOTICE]`;
  log INFO pick (redacted) + WARN per notice.
- Report 1.5 (additive; `model.SCHEMA_VERSION`, `cmr waive` accepts 1.0-1.5): top-level `input`
  (only when picked: folder, pattern, pick, picked, version, conforming, notices[]) and
  `summary.notices` (count, always present). The notices' severity raises `summary.worst` and so
  the exit code (WARN -> 1, 0 with `--fail-on fail`, D8), but NOT the file verdict
  `files[].worst`; `summary.counts` stay finding counts. Console: `INPUT NAME (version N,
  highest of K matching job.filename_regex) from FOLDER, pattern 'P'`, one `  NOTICE  WARN
  FILE: message` line each, and `; NOTICE K (see INPUT)` on the RESULT line. This is the
  run-level notice mechanism (none existed); reuse it for other run-level notices.
- Lazy params (`Check.lazy_params`, `config._substitute_check`): mapping params a check lists
  there are substituted entry by entry; an entry with a missing `${spec.*}` key becomes
  `{config.MISSING ("$missing"): "missing spec key ..."}` instead of a load error. filename
  declares `("tags",)`; `filename._tag` raises it as KeyError only when the naming_pattern uses
  that tag -> ERROR `cannot build expected filename: tag audio_tag: missing spec key ...` (exit 3
  as before, but at run time; a pattern without `{audio_tag}`, or filename_regex, needs no
  audio). So a picture-only spec (`audio: {tracks: []}`) loads final/review/release-based
  profiles with the filename check ON, once the audio content checks are off (they still need
  `${spec.audio.codec}` etc.). `config._lazy_params` imports engine late (engine imports config).
- Known limits: a render still being written is picked like any other file (no size/mtime
  stability test); the glob is case-sensitive (also on case-insensitive APFS); one file per run.
- **Version folders (D31 addendum; built 2026-11-30, agent/sandbox-versions).** Job file
  `input: {..., kind: file|sequence}` (`JOB_SCHEMA`; `job_settings` copies `kind` only when
  given, default = files). `kind: sequence` -> `config._pick_version_folder`: candidates =
  SUBFOLDERS (`is_dir`, not `.`-prefixed, glob on the NFC name); version = group `version` of
  the spec's NEW key `job.folder_regex` (`SPEC_SCHEMA`; fullmatch on the folder name; missing /
  no group / invalid = ConfigError, example `^SHOT_v(?P<version>\d+)$`). A candidate counts only
  when `sequence.open_sequence(folder, read_headers=False)` finds exactly one EXR sequence
  (else notice with the SequenceError text: empty folder, several sequences). Agreement: when
  `job.filename_regex` has a `version` group and fullmatches the sequence's display name
  (`SHOT_v008.####.exr`, the name the filename check sees), a different number = WARN notice,
  the folder number still decides (decision: the folder is what was published; the filename
  check reports the frames' names). Duplicate version = ConfigError "several folders have the
  same version number". Result dict as for files plus `kind: "sequence"` and `sequence`
  (display pattern); `path` = the folder (open_media takes a folder). Report: `input.kind` and
  `input.sequence` only for sequences (optional properties, schema version unchanged at 1.6);
  console `INPUT FOLDER/PATTERN (version N, highest of K version folders matching
  job.folder_regex) ...`. Tests: `tests/unit/test_job_input_folders.py`.

## Protected read-only roots (D40; built 2026-11-30) - `protect.py`, launcher in installer/install.sh
- **Configuration per install**: `<prefix>/protect.conf` (= the launcher folder, next to `env/`),
  written only by `install.sh --protect PATH` / `--no-protect`: comment lines `#`, then one
  absolute path per line (no trimming; a non-absolute line = refuse). `$CMR_PROTECT`
  (colon-separated) ADDS roots (tests, ad-hoc) and can never remove configured ones; there is
  deliberately no env var that points cmr at another protect.conf. Python finds the file from
  `sys.prefix` (`<prefix>/env`) when `<prefix>/.cmr-install-prefix` exists, so a direct
  `env/bin/python -m cmr` sees it too; a development checkout has none.
- **Launcher** (POSIX sh): with any root it runs `bwrap --dev-bind / / --ro-bind R R ... --
  "$CMR_ENV/bin/python" -I -m cmr ARGS` with `R` = `cd -P ROOT && pwd -P` of every root that
  exists (the resolved path also covers access through a symlink alias; a missing root is not
  bound); first a probe `bwrap ... -- /bin/sh -c :` so a sandbox that cannot start gives the
  refusal (exit 3) and never bwrap's own exit 1 (= WARN for scripts). Refusals (stderr `cmr:
  refusing to run: <reason>. Protected read-only roots are configured (...)`, exit 3): not
  Linux (`uname -s`), no `bwrap` on PATH, a relative root, the probe fails. Sets
  `CMR_SANDBOX=bwrap`. Environment, HOME, cwd, /tmp, /dev (GPU) are the host's (dev-bind of /).
  bwrap options used: `--dev-bind SRC DEST`, `--ro-bind SRC DEST` (`bwrap --help`, bubblewrap
  0.9.0 on the dev machine; the main thread verified the same two on 0.6.3 on the Rocky
  workstation).
- **Python side** (`cli.main`, before `log.setup`): `protect.configured_roots()`; the log file
  path inside a root = exit 3. After log setup `protect.status()`: every EXISTING root must be
  read-only (`os.statvfs(real).f_flag & os.ST_RDONLY`) and every mount point at or below it in
  `/proc/self/mountinfo` must be read-only judged by `os.statvfs(mountpoint)` (mountinfo also
  lists the hidden rw copies that `--dev-bind / /` leaves UNDER the ro bind at the same path,
  verified in an `unshare -rm` simulation, so the line's own `ro`/`rw` field is not used).
  Problems = refuse (exit 3, all commands except `doctor`, which shows `sandbox: REFUSED` and
  exits 3). `CMR_DEV_ALLOW_UNSANDBOXED=1` turns the refusal into a stderr WARNING + log
  WARNING: tests only. Missing roots: log INFO only.
- **Output guard** `protect.guard_output(path, what, roots)` (abspath AND realpath of the
  target against given AND resolved root): `cmr check` report folder (only with `--report
  json`; default `.` = cwd), every enabled check's `matte_out` param (after profile
  resolution, before any media is opened), `cmr waive` `-o` / job waiver file, `cmr logs
  collect -o`, the log file. `ProtectError` subclasses `ConfigError` (message `<what> <path> is
  inside the protected (read-only) root <root>: cmr never writes there; choose a folder outside it`).
- **Doctor** lines: `protected roots: none configured; sandbox: not configured`, or per root
  `protected root: GIVEN[ (-> REAL)] [install|$CMR_PROTECT]: read-only | missing (offline?):
  nothing to protect there now | WRITABLE | WRITABLE mounts below: ...`, then `sandbox: active
  (bwrap; N of M root(s) present)` / `sandbox: REFUSED - ...`.
- **Known limit (measured, `unshare -rm` + `mount --make-rshared`):** a mount that appears below
  a protected root AFTER the sandbox started propagates into it WRITABLE (bwrap makes the tree a
  slave; new host mounts are copied in with their own flags). cmr detects it only at start
  (status check); a remount during a long run is not caught. Options not built: re-check
  after each file, or a private mount namespace (needs util-linux unshare >= 2.38
  `--map-current-user`; Rocky 9 has 2.37). Stated in the USERGUIDE.
- Tests: `tests/unit/test_protect.py` (conf/env parsing, mountinfo + statvfs, refusal and
  override, guard incl. symlinks, every cli guard, doctor, real bwrap: EROFS inside, doctor
  `active`, REFUSED outside); launcher in `tests/installer/test_installer.py` (fake `bwrap`
  in tests/installer/fakes records argv; real bwrap test with local temp folders only).

## Packaging, report files, `--quality` (report schema 1.3)
- pyproject has an explicit `[build-system]` (setuptools>=61, `setuptools.build_meta`); the
  offline wheel build (`installer/build_bundle.sh --python /usr/bin/python3`, setuptools 78.1)
  still works.
- Install: `pip install .` ships the stock profiles as package data: pyproject maps the repo's
  top-level `profiles/` to package `cmr.profiles` (`package-dir`, `*.yaml`; explicit package
  list, guarded by tests/unit/test_cli_config.py). `config.stock_profiles_dir()`:
  `importlib.resources.files("cmr")/profiles` when it exists (installed), else `<repo>/profiles`
  (source tree, `PYTHONPATH=src`, and `pip install -e .`, which keeps editing the repo's files).
  `--profile PATH.yaml` and `extends` next to the extending file work unchanged. Templates,
  examples and slate templates are not packaged (no code path loads them by default).
  Verified: `pip install --target` (dev machine, Python 3.12.3) and a venv on the Rocky machine (Python
  3.12.15): `cmr profiles list` from /tmp lists all stock profiles from site-packages; editable
  install resolves to the repo's profiles/. Version single source: `cmr.__version__`
  (pyproject `dynamic = ["version"]`, `attr`). A non-editable `pip install .` leaves `build/` in
  the source folder (not in .gitignore).
- `cmr check --report json [-o DIR]`: DIR defaults to the current directory. Each run writes
  `DIR/cmr_report_<YYYYmmdd-HHMMSS>_<run id>.json` (run id = the log's `run=`, `log.run_id()`)
  and replaces `DIR/cmr_report_latest.json` (a copy, written to a temp file + `os.replace`; a
  copy rather than a symlink so it works on any file share). Scripts read the latest copy;
  `cmr waive` takes any report path. A failed write exits 3.
- `cmr check --quality fast|high` (`cli.apply_quality`, after substitution and param checks):
  sets `quality` on every ENABLED check whose class implements that mode; checks without it
  keep the profile's (i.e. high). Precedence: `--quality` > profile `quality` > `high`. Logged
  (`quality fast (--quality ...): set on [...]; ... kept as profiled: [...]`). Report 1.3
  (additive): `summary.mode` (foreground|background, D26) and `summary.quality` (fast|high,
  or `profile` without the flag); per-finding `quality` stays the mode actually used.
  `cmr waive` accepts reports 1.0-1.4.

## Waivers (D17) - `src/cmr/waivers.py`, report schema 1.1 (1.2: category waivers, cap; spatial waivers: file version 3)
- CLI: `cmr check ... --waivers W.yaml`; `cmr waive REPORT.json` (lists waivable findings with
  their number N = 1-based position over all findings of all files in the report),
  `cmr waive REPORT.json --finding N ... | --all-check ID --reason TEXT [--expires YYYY-MM-DD]
  [-o W.yaml]` (default `./waivers.yaml`, in a job the job's waiver file, D31; appends, ids W0001...). The media path is the report's
  `files[].path` (relative to the cwd of `cmr check`); its identity (size + head/tail sha) must
  equal the report's, else error. Waivable: `video.*`/`audio.*` findings with a frame range and
  stream, severity INFO/WARN/FAIL. Metadata/file-level findings are not waivable in v1.
- File: `waiver_version: 1`, `waivers: [{id, check_id, stream, [edge, kind, channel],
  frame_start, frame_end, timecode_start, timecode_end, message, fingerprint: {type, algorithm,
  version, frames, values}, reason, created, [expires]}]`. No reviewer identity (v1).
- Fingerprint: up to 8 (video) / 16 (audio) evenly spaced frames of the range incl. first and
  last, one ffmpeg seek per frame AFTER the main pass, only for findings that location-match a
  waiver (cmr check) or are being waived (cmr waive). Video `video_dhash` v2 (algorithm
  `dhash64-luma9x8-box`, written since 2026-10-26; ffmpeg is NOT in the reduction): `-ss
  (f-0.5)/fps -i F -map 0:S -frames:v 1 -vf extractplanes=y -f rawvideo -` = the decoder's luma
  plane at native size and bit depth (gray / gray10le / gray12le / gray16le; no scale, no
  format conversion: verified byte-identical to the Y part of a native rawvideo decode, and
  `ffmpeg -h filter=extractplanes`: planes y,u,v,r,g,b,a). RGB sources (pix_fmt rgb*/bgr*/gbr*/
  argb/abgr/0rgb/x2rgb...): `extractplanes=r+g+b[r][g][b];[r][g][b]vstack=inputs=3` (`ffmpeg -h
  filter=vstack`: inputs), luma = BT.709 integer weights 2126/7152/722 applied to the CELL SUMS
  (a box mean is linear: no per-pixel work). Bit depth = first component of the stream pix_fmt
  in `ffmpeg -pix_fmts` (BIT_DEPTHS column; same layout on 6.1.1/7.1.1/9.0.2), byte order from
  the pix_fmt suffix (`be` -> swapped). Reduction in pure Python (`waivers.luma_cells`, stdlib
  `memoryview`/`array`, per-row `sum()` over slices): cells = column edges `c*W//9` (c=0..9) x row
  edges `r*H//8` (r=0..8), integer floor, every cell non-empty (W >= 9, H >= 8); cell value =
  round-half-up(sum / (count * 2^(depth-8))) in integers = an 8-bit code, so 8/10/12/16-bit
  encodes of one picture give the same codes, and the 8-bit step keeps the v1 dead zone (grain
  on flat areas does not flip bits; the 10-bit tolerance stays calibrated). Range: values are
  NOT range-converted (no swscale); a full-range (yuvj/pc) and a limited-range encode of the
  same picture are an order-preserving linear map apart, which dHash ignores (measured 0-1 bit).
  Fingerprint keys: `plane` (y | rgb) and `ffmpeg` (`ffmpeg -version` first line) are
  INFORMATIONAL (not compared). A pix_fmt without an 8..16-bit integer plane (float EXR-style,
  bayer, unknown) gets a v1 fingerprint (WARN logged); a v2 waiver cannot be matched on such a
  file (fingerprint failure = content changed).
  v1 (`dhash64-gray9x8-area`, waivers written before): `-vf
  scale=9:8:flags=area+accurate_rnd,format=gray` -> 72 bytes, swscale does the averaging, so it
  DEPENDS ON THE FFMPEG BUILD (Y-23 dim stripes read 0/8 on 6.1.1 but all 0 on 7.1.1/9.0.2).
  Kept, unchanged, only to match v1 waiver files: `cmr check` recomputes a v1 waiver with the v1
  chain (`Fingerprinter.fingerprint(..., version=1)`); the finding's `waiver` then carries
  `fingerprint_version: 1` and `fingerprint_note` ("fingerprint v1 (depends on the ffmpeg
  build); re-create the waiver to upgrade it to v2"), printed on the console under the finding.
  Re-creating the waiver (`cmr waive` again) writes v2. A `format=yuv444p` variant of the v1
  chain (tried by the ffmpeg 7.1 agent) reproduced 6.1.1 on 10-bit dim stripes under 7.1/9.0
  but read 8-bit dim stripes as black on EVERY build and moved dark pictures by 3-4 bits, so the
  original chain is kept. Audio `audio_envelope`: `-ss f/fps -i F -map 0:S
  -t 1/fps -f f32le -c:a pcm_f32le -` -> per channel [peak, RMS] dBFS, 0.1 dB, floor -90.
  Distance: max Hamming (video) / max |dB| (audio) over the sampled frames; other
  type/algorithm/version/frames = not comparable = content changed.
- Cross-build (picture set made once with 6.1.1, byte-identical inputs; 8 frames each; Linux
  6.1.1 dev machine vs conda-forge 7.1.1 and 9.0.2 on the Rocky machine): v2 hash bits AND all 72
  cell codes identical on all 19 files (ProRes 422 10-bit, 4444 12-bit + alpha, H.264 8-bit crf
  18/28, H.264 10-bit, yuvj420p full range, ffv1 1001x563 12-bit, gray16le, PNG rgb24/rgb48be,
  dark low-contrast ProRes + H.264, Y-23 stripes 10-bit ProRes + 8-bit H.264, black, testsrc2,
  the waiver test files). Same picture across encodes (v2): ProRes 10 -> H.264 crf 18/28 1 bit,
  -> 10-bit H.264 / 4444 / yuvj 0, -> rgb24/rgb48 4, dark ProRes -> H.264 1; stripes vs black 32.
  Audio envelope: PCM identical on all three builds; AAC differs (6.1.1 = 7.1.1, 9.0.2 up to 1.6
  dB: the seek decodes AAC without pre-roll, 9.0 differs in how it handles that; all within the
  2 dB tolerance). Not fixed (would need audio v2; PCM, the delivery format, is unaffected).
- Cost v2 (dev machine, 1080p, one sampled frame incl. ffmpeg start): 8-bit H.264 ~90 ms, ProRes 10-bit
  ~115 ms, 4444 12-bit ~160 ms, RGB 3 planes ~90-145 ms; of that the Python reduction is 8.5 ms
  (8-bit) / 15-21 ms (10-16 bit). ~0.8-1.3 s per video finding (8 frames; v1 was ~0.7 s).
  UHD/6K planes scale with the pixel count (UNVERIFIED, estimated 4-10x).
- Matching (`waivers.apply`, pure, unit-tested with fake fingerprints): same check_id, stream and
  edge/kind/channel; finding range inside [frame_start - m, frame_end + m], m =
  max(profile `waivers.margin_frames` (5), evidence `boundary_uncertainty_frames`); the CURRENT
  file is fingerprinted at the WAIVER's frames. Distance <= tolerance (profile `waivers:`
  video_max_bits 10, audio_max_db 2.0) -> WAIVED: `lower_to(PASS)`, raw_severity unchanged,
  `waiver_ref` = id, `waiver` = {id, status: waived, reason, distance, tolerance}. Else the finding
  keeps its severity with `waiver` = {status: content_changed, ..., note "previously waived (id),
  content changed - re-review"}. Expired waivers (expires < today) are ignored. Applied in
  cli.cmd_check after engine.run_file (engine unchanged), file `worst` recomputed.
- Report 1.1 (additive): `finding.waiver`, `summary.counts.WAIVED` (waived findings are counted
  there, not as PASS), top-level `waivers: {file, applied, content_changed, stale, expired}`
  (only with --waivers). Console: `WAIVED` line + "was FAIL; waiver W0001: reason" (shown
  without -v), content-changed note line, `WAIVERS ...` counts, stale/expired listed.
- Measured (ffmpeg 6.1.1, the dev machine): seek fingerprints equal full-decode fingerprints on
  every frame of a 96-frame clip with 73 distinct dHashes (ProRes HQ and H.264 with B-frames,
  start_time 0) and on audio (per-frame peak/RMS, 0 dB difference); same result on Rocky 9
  (ffmpeg 5.1.10, full suite 123 passed under Python 3.12). dHash distance, same frames:
  ProRes HQ -> H.264 crf 18/28 max 7/8 bits; ProRes HQ -> Proxy 0; regrained noise 0; brightness
  +0.06 (eq) 0 (dHash ignores level shifts); dark low-contrast picture -> 8-bit H.264 max 12
  (would read as content changed: safe direction); white box over the central quarter max 16;
  different picture max 42. Cost ~70-85 ms per sampled frame (1080p ProRes, includes ffmpeg
  start), i.e. ~0.7 s per video finding. (These figures are v1; v2 see above.)
- Category waivers (blanket decision for a check class; NO fingerprint, so a changed picture
  is not noticed - that is the point of a blanket waiver): `cmr waive --category CHECK_ID
  [--class KIND] [--edge top|bottom|left|right | --channel C] [--frames A-B] --max-severity
  info|warn|fail --reason TEXT [--expires YYYY-MM-DD] [-o W.yaml]`. No REPORT argument and no
  media; `--category` excludes REPORT/--finding/--all-check, the scope flags are rejected
  without `--category`. CHECK_ID must be a registered `video.*`/`audio.*` check; `--edge` only
  for video, `--channel` (1-based) only for audio. Ids share the W sequence.
  Entry: `{id, type: category, check_id, [kind], [edge | channel], [frame_start, frame_end],
  max_severity, reason, created, [expires]}`. Matching (`waivers.category_match`): same
  check_id; finding has a frame range (metadata findings are never waived, as D17);
  INFO <= RAW severity <= max_severity (raw, so a verifier-lowered FAIL is still a FAIL, and a
  sharp blanking `edge` FAIL passes a dark_edge WARN ceiling); evidence[0] `kind`/`edge` equal
  when set; `channel` equals evidence `channel` or is in evidence `channels` (audio.clipping);
  with frames, the finding range inside [A-m, B+m] (same margin rule as per-finding). Order:
  per-finding waivers first, then category waivers on findings not WAIVED (a per-finding
  `content_changed` finding can be waived by a category; the per-finding waiver is still
  listed as content_changed). Waived finding: `lower_to(PASS)`, `waiver_ref`, `waiver` =
  {id, status: waived, type: category, reason, max_severity}. Counted under WAIVED, excluded
  from the exit code; matched nothing = stale; past expires = ignored + listed expired.
- Waiver file: `waiver_version: 2` adds `type: category` entries; `load` reads 1 and 2
  (category entries require 2); `save` writes 1 while the file has no category waiver, so older
  builds keep reading per-finding files. `waivers` summary entries (1.2) gain `type`
  (finding|category) and `count` (findings waived in the run); category entries also carry
  `kind`/`edge`/`channel`/`max_severity`. Console: one `WAIVED ... N finding(s) by category
  waiver Wnnnn (worst was X)` line per check and waiver, and one `category Wnnnn <scope>: N
  finding(s) waived: reason` line under WAIVERS; stale/expired category waivers print their scope.
- Slate findings (D27): `media_kind` `slate` for `slate.*`; fingerprint `slate_text` =
  [evidence kind, exact OCR text] (frames [], tolerance 0), computed from the finding itself (no
  decode) in `cmr waive` and in `apply`; see checks/slate/CLAUDE.md.
- Limits: a whole-frame dHash does not see a change of the defect itself (e.g. a 1 px blanking
  line becoming 4 px) when the picture stays the same; black/silent evidence fingerprints are
  constant (black is black). Audio envelope does not see timbre changes at equal level. Files
  with non-zero start_time, long-GOP real files and 5.1 seek accuracy: UNVERIFIED. Roadmap:
  moved content, reviewer identity, exact-hash mode, metadata waivers.
- Spatial waivers (bbox locator; for the D37 `comp.*` checks; built 2026-11-30, waiver file
  version 3, report schema unchanged 1.5: only optional keys added).
  **Finding contract** (what a detector must emit to be region-waivable): `evidence[0].bbox` =
  `[x, y, w, h]` ints, x, y >= 0, w, h >= 1, pixels of the video stream's NATIVE decoded raster
  (origin top-left, x right, y down; storage size, no SAR/display correction), the union box of
  the defect over the finding's frame range (a defect that moves far = several findings);
  `evidence[0].raster` = `[W, H]` the stream's width/height (`ctx.media.video[i]`), strongly
  recommended (without it no scaling to other rasters). Malformed bbox = treated as no bbox.
  `media_kind("comp.*") == "video"`, so comp findings are waivable like video.* findings.
  Coordinates: PIXELS + raster, not normalised: findings and the user's `--region` are read in
  pixels off the report, exact at the native raster; a box from another raster is scaled
  proportionally (`scale_box`, outward to whole pixels) only when both sides carry a raster.
  **Matching** (`region_match`): containment, not IoU: area(finding box inside the waiver box
  grown by `region_pad_px`) / area(finding box) >= `region_min_overlap`. Defaults 0.5 and 8 px
  (profile `waivers:`): IoU punishes small/thin boxes (a 40x3 fringe box moved 2 px has IoU
  ~0.3) and a box that shrinks; containment + pad accepts a jittering or shrinking box and
  rejects a box that moved away or GREW beyond the waived region (a 400x200 box around a 40x4
  waiver is a new finding). A per-finding waiver has `bbox` (+ `raster`) when it was made with a
  region fingerprint; it then needs a finding with a bbox (no bbox = no match). Waivers without
  `bbox` behave as before (finding bbox ignored).
  **Region fingerprint** (`video_region_cells`, algorithm `luma9x8-box-crop-zmrms`, version 1):
  crop = bbox + `REGION_FP_PAD` 16 px per side, grown centred to >= `REGION_MIN` 64x64,
  shifted/clamped into the raster (smaller raster: whole axis) (`region_crop`); ffmpeg
  `extractplanes=y,crop=w=..:h=..:x=..:y=..:exact=1` (RGB: `crop=...:exact=1,extractplanes=
  r+g+b[r][g][b];[r][g][b]vstack=inputs=3`) (`ffmpeg -h filter=crop`: w, h, x, y, exact; 6.1.1)
  -> the same `luma_cells` 9x8 box means (8-bit codes, pure Python). Values = the 72 cells per
  sampled frame (8 frames, as v2) + `crop`, `raster`, `plane`, `ffmpeg`. Distance
  (`region_distance`) = per frame RMS of the cell differences after removing each side's mean
  (level shift ignored, like dHash), max over frames, 2 decimals; tolerance `region_max_rms`
  3.0. Why not dHash on the crop: measured (1080p testsrc2 + temporal grain `noise=alls=10:allf
  =t`, other grain seed = "re-render"): dHash bits re-grain 64x64 24-38 of 64 (32x32 35-38,
  128x128 13-28), crf 18 12-14, i.e. no usable tolerance; zero-mean RMS re-grain 1.0-1.2 (32x32
  1.7-2.0, 128 0.6-0.8), crf 18 0.6-0.7, crf 28 0.8-1.2, a 40x2 black line added inside 8.6
  (128x128: 3.3), a 32x64 white object 20.3; so 64x64 minimum and 3.0 tolerance. Test media
  (no grain): change elsewhere 0.0, white 30x12 box inside 5.45 (whole-frame dHash: 0 bits for
  BOTH, i.e. blind to the in-region change), UHD bicubic upscale with scaled crop 0.0. Crop
  equivalence: the ffmpeg crop is byte-identical to slicing the full native plane in Python (4:2:2
  10-bit at odd x/y and rgb24; test), so the values stay build-independent (cross-build run
  UNVERIFIED: only 6.1.1 here). No v1 fallback: an unsupported pix_fmt raises FingerprintError
  (`cmr waive` errors; in `cmr check` = content changed). Another raster at check time: the
  waiver's (already padded) crop is scaled and clamped, not re-padded. Cost (dev machine, 8
  frames incl. ffmpeg start): 1080p ProRes ~1.07 s per finding (whole frame 1.23 s), UHD ~3.3 s
  (3.9 s); decode dominates.
  **Category `region`**: `cmr waive --category ID --region x,y,w,h [--raster WxH]` (picture
  checks only; `--raster` only with `--region`); entry keys `region`, optional `raster`; matching
  = `region_match` with the same overlap/pad; no fingerprint. Console scope `... region
  x,y,w,h on WxH <= WARN`. `waivers` summary entries carry `bbox`/`region`/`raster` when set.
  **File version 3** (`REGION_VERSION`): `save` writes 3 when any entry has `bbox` or `region`
  (else 2/1 as before); `load` reads 1-3 and refuses bbox/region entries in a file below 3, so an
  older build refuses the file instead of ignoring a region (a category waiver without its region
  would waive the whole check). `cmr waive REPORT` listing shows `region x,y,w,h` for bbox findings.
  Limits: a moved box = new finding (stale waiver); one box per finding; float/bayer formats
  unsupported; the region fingerprint ignores a uniform level change inside the crop.

## Findings cap (report schema 1.2) - `report.cap_findings`, `cmr check --max-findings N`
- Per check id: after waivers, the problem findings (INFO..ERROR, not WAIVED) are ranked by
  severity (worst first), then frame; the first N are listed (in the usual report order: check,
  frame); the rest become ONE entry in `files[].suppressed`: `{check_id, count, limit,
  worst_severity, by_severity {SEV: n}, frame_start/frame_end/timecode_start/timecode_end}`
  (span of the suppressed findings). Console: `(75 additional video.blanking findings
  suppressed; worst: WARN)` after that check's lines; RESULT line adds "(N not listed but
  counted; --max-findings 0 lists all)".
- NOT ignored: `summary.counts`, `summary.worst`, file `worst` and the exit code are computed
  from ALL findings before the cap. `summary.suppressed` = total suppressed, `summary.max_findings`
  = cap in force (0 = unlimited), `summary.check_limits` = per-check profile overrides used.
- Always listed: PASS/SKIPPED results and per-finding WAIVED findings (each is a reviewed
  item). Findings WAIVED by a category waiver are never listed one by one (unless the check is
  unlimited): `files[].waived_by_category: [{check_id, waiver_id, count, worst_raw_severity,
  span}]`. Waived findings never count against the cap.
- Limit: CLI `--max-findings N` (explicit value wins for every check, 0 = all, the way to get the
  full list in JSON); otherwise profile per-check `max_findings`, else 10 (`cli.DEFAULT_MAX_FINDINGS`).
  `build_report(..., max_findings=0)` (library default) lists everything.
- `cmr waive REPORT.json` numbers only listed findings; suppressed findings cannot be waived
  per finding from a capped report (it prints a note: re-run with `--max-findings 0`, or use
  `--category`). Reports 1.0-1.4 are accepted.

## Verified ffmpeg/ffprobe facts (ffmpeg 6.1.1; other builds, e.g. Rocky, UNVERIFIED - run `cmr doctor`)
- `-filter_complex` with all branches ending in `nullsink` is rejected ("A filtergraph has
  zero outputs") -> engine labels and maps every branch to `-f null -`.
- `metadata=mode=print:file=F` format, `metadata=mode=add` (frame counter), signalstats in
  native bit depth (10-bit), split/asplit/ametadata options: `ffmpeg -h filter=...`.
- prores profile names (Proxy/LT/Standard/HQ/4444/XQ), `field_order=progressive`, missing
  `color_range` for ProRes-in-MOV, tmcd `timecode` tag, `eia_608` subtitle stream from SCC
  stream-copied into MOV: generated media + ffprobe JSON.
- Decode errors (corrupted ProRes) print on stderr at `-v error` with exit code 0 and no frame
  number.
- ProRes-in-MOV: no stream-level `color_range`, but `-show_frames -read_intervals %+#10` in the
  same ffprobe call reports `tv` on the first decoded frame (H.264 untagged reports nothing).
- SCC timestamps are taken as file time when stream-copied: a caption at 00:59:59:xx is beyond
  the file end and gets dropped (generator uses 00:00:00:01).
- libx264 `-flags +ildct+ilme -x264opts tff=1` -> ffprobe field_order interlaced (tt).
- MXF (also on 5.1.10; ffmpeg mxf muxer output + two real masters): timecode only as FORMAT tag
  `timecode` (media falls back to it, `MediaInfo.timecode_source`); `operational_pattern_ul`
  format tag (-> `MediaInfo.mxf_op`); no video `nb_frames` (frames from duration); PCM
  `channel_layout` absent; DNxHD `profile` 'DNXHD', no `bit_rate` -> the first-frames ffprobe
  call also reads `frame=pkt_size` (DNxHD class, see checks/CLAUDE.md). `-timecode` and
  `-c:v dnxhd -b:v 175M` / `mpeg2video -flags +ilme+ildct -top 1` write OP1a MXF test media.
- 436M VANC data stream: tag `data_type: vbi_vanc_smpte_436M`; `-select_streams N -show_packets
  -show_data -read_intervals %+#K` returns exactly K packets as a hexdump (`cmr/vanc.py`); real
  26 GB master 0.3 s (6.1.1) / 0.5 s (5.1.10), identical counts. A real master's first video
  frame also carried an MPEG-2 GOP timecode that differed from the format tag (not used).
- Pixel formats `yuvj*` -> base format + range pc in media.py (`pixel_format_raw` keeps the name).

## ffmpeg 5.1.10 (Rocky 9.7) vs 6.1.1 - measured differences
- Full test suite passes on both (97) after the test-media fixes below; engine command and
  metadata print format identical (full/edge/audio taps give the same records).
- ProRes colour: ffprobe 5.1 reports stream AND frame colour from the ProRes frame header,
  even when the header says unspecified (2/2/2) and the MOV `colr` atom says bt709; ffprobe
  6.1 falls back to the `colr` atom in that case (same file: 5.1 unknown, 6.1 bt709).
  So a render with tagged `colr` but untagged ProRes header gives video.color WARNs on 5.1
  only (whether Flame renders ever look like that: UNVERIFIED). Header bytes: `icpf` + 18.
- prores_ks on 5.1 writes header colour 2/2/2 despite `-color_primaries/-color_trc/-colorspace`
  (the `colr` atom does get them); `-bsf:v prores_metadata=color_primaries=..:color_trc=..:colorspace=..`
  sets the header on both versions (`ffmpeg -h bsf=prores_metadata` on both).
- Encoding with `-frames:v N` plus audio: 5.1 finalises the output when N is reached and drops
  queued audio (nondeterministic: 3072/7168/... of 19200 samples); 6.1 keeps it. Use `-t` or
  `trim=end_frame=N` instead (`ffmpeg -h filter=trim` on both). The engine never limits frames,
  so checks are not affected.

## Logging (D29) - `src/cmr/log.py`
- One file, LTX_OFX conventions: `$CMR_LOG_DIR/cmr.log`, else `$XDG_CACHE_HOME/cmr/logs/cmr.log`,
  else `~/.cache/cmr/logs/cmr.log`; `--log-file F` overrides. Rotated only at start (`log.setup`)
  when >= 10 MB, 5 old files (`cmr.log.1..5`, flock on `.rotate.lock`); never mid-run. Every line
  is one `os.write` on an O_APPEND fd, so concurrent `cmr` processes interleave whole lines.
- Line: `YYYY-MM-DD HH:MM:SS.mmm LEVEL comp[pid/tid] run=<6 hex> file=<8 hex|-> | msg` (local
  time, LEVEL padded to 5: `DEBUG INFO  WARN  ERROR`; comp = module (`cli`, `engine`, `media`,
  `waivers`, `report`, `deliverables`, `runmode`, `slate`) or the check id; run = random per
  invocation; file = salted hash of the resolved path of the file being checked). Tracebacks
  follow on the next lines.
- Levels `--log-level debug|info|warn|error|off`, env `CMR_LOG_LEVEL`; default from ONE constant
  `log.LOG_DEFAULT_ENABLED` (True = INFO now; planned flip to OFF by default). The options are
  accepted before or after the subcommand. `cmr logs path|tail` do not write to the log.
- Never breaks a run: an unwritable log dir prints ONE stderr line and logs WARN+ to stderr;
  handler/formatting errors are swallowed; without `setup()` (library use, tests) the `cmr`
  logger is silent (NullHandler, no propagation). Tests set `CMR_LOG_DIR` to a temp dir (conftest).
- Privacy, two modes. Default: `log.redact(kind, value)` (THE helper; use it for every private
  value) returns a token = salted sha256 prefix + non-private facts: `<path#1a2b3c4d.mov>`,
  `<text#.. len=14>`, `<row#..>`, tool paths `<dir#..>/ffmpeg` (system bin dirs verbatim). The
  salt is per installation (`<logdir>/salt`, 0600, never bundled), so tokens are stable across
  runs on one machine and differ between machines. Every redacted path/name/text/arg/user/host
  value (and a path's base name; >= 4 chars, not digits only; `log.SCRUB_KINDS`) is registered
  and scrubbed from the message part of every later line (stderr, tracebacks); `value`/`row`
  tokens are not (ordinary words, numbers); `$HOME` becomes `~`. `log.redact_quoted(msg)` redacts quoted values in finding/config-error
  messages and exception lines. Commands: `log.redact_cmd` (inputs, `-i`, `file=` in graphs).
  Private mode (`--log-private`, env `CMR_LOG_PRIVATE=1`): everything verbatim. The mode is the
  `env privacy:` line of every snapshot. Image/audio data is never logged. Limit: a value that
  was never redacted and is not quoted (e.g. an unquoted CSV value inside some exception text)
  would pass through; profile string params are therefore redacted wholesale at DEBUG.
- What is logged: `start` (redacted argv) and `end` (exit code, time, memory); environment
  snapshot (`env ...` lines: cmr version + git, privacy, log path/level, host, user, OS/kernel/
  glibc, Python, ffmpeg/ffprobe path + version, filter count + sha256 digest + missing required
  filters + plugin import errors, tesseract, CPUs, RAM, GPU via nvidia-smi, nice/ionice/
  RLIMIT_AS) for `check` and `doctor`; `check:` inputs line, `inputs:` profile/spec/job/waiver
  sha256, resolved profile per check at DEBUG, run mode/threads/limits; per file: identity/probe,
  media summary (extension, size, codecs, fps, streams, TC), timeline, timeline problems (WARN),
  checks enabled, tap layout (DEBUG: every tap chain), main pass short form (INFO) and full command
  incl. filtergraph (DEBUG), records parsed, decoded frames, memory (RSS/peak of cmr, peak of
  children via `/proc` + getrusage); per check `done in X s (records, detect, evaluate)`, candidates,
  findings by severity, finding detail (DEBUG, messages redacted), Skip, ConfigError, crashes with
  full traceback (ERROR; the report keeps the short "check crashed" finding); every external
  command via `log.run` (exit code, duration, first/last 5 stderr lines; WARN on failure or stderr
  output; full command at DEBUG): ffprobe x2, ffmpeg main pass, slate/bars seeks, waiver
  fingerprint seeks (DEBUG), tesseract, ionice, `-filters`/`-version` (DEBUG); slate OCR per
  frame (words, mean/min confidence, labels found/missing), per field text/length/confidence
  (DEBUG), uncertain reads (WARN); deliverables row selection (how, row number, filename groups,
  row values at DEBUG); waivers (loaded, per waiver at DEBUG, content changed INFO, fingerprint
  failures WARN, summary counts); cap decisions per check; report build/write; summary; an
  unhandled exception in any command (traceback, exit 3).
- Support bundle: `cmr logs collect [-o FILE] [--reports DIR [--last N]]` -> tar.gz (default
  `./cmr-support-YYYYmmdd-HHMMSS.tar.gz`): `logs/cmr.log*`, `environment.txt` (snapshot now,
  same privacy mode), `reports/NN_<name>.json` (newest N `*.json` under DIR, verbatim: reports
  hold paths and slate text). `cmr logs path`, `cmr logs tail [-n N]`.
- Debugging a slate problem: ask for `cmr check ... --log-level debug --log-private` then
  `cmr logs collect`; the log then shows the OCR text per field and frame, confidences, the
  selected CSV row and the compared values. In default mode the same lines show tokens and
  lengths only (equal tokens = equal text on that machine).
- Measured overhead (dev machine, 5 runs each, median): 96-frame test file 1.255 s off / 1.329 s
  info / 1.339 s debug; slate spot (short, OCR skipped) 2.984 / 3.063 / 3.077 s. INFO costs a
  fixed ~75 ms per invocation (snapshot subprocesses: ffmpeg/ffprobe -version, nvidia-smi, git,
  ionice), independent of file length; per-file logging is a few ms.

## macOS (D32) - Apple silicon; first real session 2026-10-26
Machine: Mac Studio M1 Ultra (16 performance + 4 efficiency cores, 128 GB), macOS 26.7.1, arm64,
/bin/bash 3.2.57. Everything in ONE folder (`~/cmr-mac`: Miniforge, env, repo copy, media), no
sudo, no shell rc changes; uninstall = delete the folder.
- Setup used for development (conda-forge only): Miniforge 26.9.4-0 `Miniforge3-MacOSX-arm64.sh`
  (sha256 85512f54...c760 = the versioned `Miniforge3-26.9.4-0-MacOSX-arm64.sh.sha256`; the
  unversioned `releases/latest/download/...sh.sha256` is a 404), `bash Miniforge3-...sh -b -p DIR`
  (`-h` lists -b -f -p -s -u -t -c; batch mode changes no shell files), then `conda create -p ENV
  --override-channels -c conda-forge python=3.12 pip pyyaml jsonschema pytest numpy pillow ffmpeg
  tesseract=5.5.2` -> python 3.12.16, ffmpeg 9.0.2 (gpl, x264), tesseract 5.5.2 / leptonica
  1.87.0, numpy 2.5.4, pillow 13.0.0. `CONDA_REGISTER_ENVS=false` keeps the env out of
  `~/.conda/environments.txt` (conda still rewrote that file's mtime once). ffmpeg 6.1 + tesseract
  5.5.2 cannot share one env (unsolvable on osx-arm64 and linux-64; 7.1 and 8.0 solve); the
  installer's separate ffmpeg-env gave conda-forge ffmpeg 6.1.2 on the Mac.
- Installer (bash 3.2 port, real run): see installer/CLAUDE.md.
- ffmpeg 9.0.2 osx-arm64: encoders prores_ks, prores_videotoolbox, libx264, h264_videotoolbox,
  dnxhd, mpeg2video, pcm_s24le; hwaccels videotoolbox, vulkan; 506 filters (Linux conda-forge
  9.0.2: 533), none of the 15 required ones missing. VideoToolbox is not used (D32 scout: decode
  is a small part of the pass).
- Platform branches (all guarded, Linux unchanged; tests fake `sys.platform`):
  `runmode.apply` background = nice 15 + 2 filter threads, NO RLIMIT_AS, no ionice, log
  `background mode applied: nice 15, 2 filter threads; no memory cap on macOS (RLIMIT_AS is not
  enforced there), I/O priority unchanged`; `log.log_dir()` = `$CMR_LOG_DIR`, else
  `$XDG_CACHE_HOME/cmr/logs`, else `~/Library/Logs/cmr` (Linux `~/.cache/cmr/logs`);
  `log.memory()` without /proc = `peak N MB` from `getrusage` (ru_maxrss in BYTES on macOS);
  snapshot line `env macos: 26.7.1 arm64, chip Apple M1 Ultra, 16 performance + 4 efficiency
  cores, Rosetta no` (`sysctl -n hw.memsize | machdep.cpu.brand_string |
  hw.perflevel0.physicalcpu | hw.perflevel1.physicalcpu | sysctl.proc_translated`,
  `platform.mac_ver()`; all verified on the Mac, `log.sysctl()` falls back to /usr/sbin/sysctl),
  `env limits: ... no memory cap on macOS (RLIMIT_AS not enforced)`. Engine thread default on
  macOS = min(8, `hw.perflevel0.physicalcpu`) (no SMT, so P cores take the place of "half the
  logical CPUs"); 8 on the M1 Ultra.
- Thread timing (`cmr check`, best of 2, 1440-frame 1080p ProRes HQ testsrc2, s; same clip and
  script on both machines; Linux = the 16-CPU dev machine):

  | profile | threads | Mac 9.0.2 | Mac 6.1.2 | Linux 6.1.1 | Linux 9.0.2 |
  |---|---|---|---|---|---|
  | blanking only | 1 / 2 / 4 / 8 / 16 | 4.1 / 4.2 / 4.6 / 5.7 / 7.3 | 4.5 / 4.6 / 5.2 / 6.3 / 8.4 | 4.5 / 3.5 / 3.3 / 3.6 / 6.1 | 3.3 / 3.5 / 3.8 / 3.2 / 5.6 |
  | blanking + black_runs | 1 / 2 / 4 / 8 / 16 | 22.3 / 18.0 / 15.8 / 15.7 / 17.1 | 24.7 / 19.4 / 16.8 / 16.6 / 18.7 | 29.8 / 22.5 / 14.6 / 13.3 / 14.1 | 27.7 / 20.8 / 18.2 / 14.7 / 14.8 |

  The default (8 on both) is within 1% of the best for the heavy case; small-strip taps prefer
  fewer threads on the Mac too. The Mac is ~15-20% slower than the dev machine at 8 threads.
- Cross-platform parity (`tests/suite/compare.py --strict`, 29 report cases: make_media cases,
  quality fast/high, MXF/Avid probe cases, slated spots clean/errors x review/delivery, inputs
  byte-identical, copied from Linux): Linux conda-forge 9.0.2 vs Mac 9.0.2 (both tesseract
  5.5.2) = ALL equivalent, slate OCR included; Linux 6.1.1 vs Mac 6.1.2 = equivalent except the
  ProRes decoder's corrupt-file messages (`ac tex damaged 2048, 2048` vs `3818, 1024`) and the
  slate cases (no tesseract on the dev machine); Mac 6.1.2 vs Mac 9.0.2 = equivalent except the
  slate TITLE on the errors spot (uncertain-read WARN vs FAIL: the OCR frame is converted to
  8-bit gray by ffmpeg, so OCR confidences depend on the ffmpeg build as well as on tesseract).
  Share meta tier (4 real files, background mode): Linux 6.1.1 vs Mac 9.0.2 all equivalent.
  Decoded video is bit-identical across all four builds (md5 of the decoded stream).
- ffmpeg >= 7 differences found (fixed): `ffmpeg -filters` has 2 flag columns from 8.0 (parser
  accepts both; before the fix every filter read as missing -> all content checks ERROR);
  ffmpeg 9 removed `-top` (test generator uses `setfield=tff`); ffmpeg >= 7 converts untagged
  frames to the output's `-colorspace` (test generators now tag frames with `setparams`; decoded
  media identical to 6.1 output). The waiver dHash v1 chain
  (`scale=9:8:flags=area+accurate_rnd,format=gray`) gives different gray values per build: dim
  stripes at Y 23 read 0/8 on Linux 6.1.1 and Mac 9.0.2 but all 0 on Linux 7.1.1/8.0.1/9.0.2.
  FIXED by the v2 video fingerprint (luma plane via `extractplanes`, reduction in Python; see
  Waivers): identical bits on 6.1.1 / 7.1.1 / 9.0.2; v1 is kept only to match old waiver files.
- File names: APFS keeps names as created (an NFD name lists as NFD) and opens NFC and NFD
  spellings alike; case-insensitive by default. `MediaInfo.name`/`.stem` = the stored folder
  entry (`media.disk_name`: exact, else the single entry equal ignoring case and normalisation)
  in NFC: `cmr check showname_101...mov` on a file stored as `SHOWNAME_101...` gave a false
  filename FAIL before. NFC (`cmr.textnorm.nfc`) at ingestion: spec/job YAML, slate templates,
  deliverables CSV headers/cells, OCR words, waiver text fingerprints. Paths used to open files
  are never changed.
- TMPDIR: macOS temp is `/var/folders/../T/` (safe). A temp folder whose path is unsafe for a
  filtergraph `file=` (e.g. a space) now falls back to /tmp (was: every content check ERROR).
- Log: rotation at start + flock and two concurrent processes verified on APFS; default log
  `~/Library/Logs/cmr/cmr.log`; `cmr doctor` OK. The `gpu:` line says "none found
  (nvidia-smi absent)" on a Mac (cosmetic).
- The media share (SMB, mounted by the user): readable over ssh without a TCC prompt;
  `cmr probe` 1 s. Whether a LaunchAgent/Terminal run needs a Network Volumes permission: UNVERIFIED.
- Run tests on the Mac: `PATH=<env>/bin:/usr/bin:/bin:/usr/sbin:/sbin CMR_TESSERACT=<env>/bin/tesseract
  CMR_TEST_MEDIA=<dir> PYTHONPATH=src <env>/bin/python -m pytest -q tests`; installer tests with
  the real bash 3.2: add `CMR_TEST_BASH=/bin/bash`. Results 2026-10-26: 479 passed, 6 skipped
  (shellcheck, 5 bundle builds that need /usr/bin/python3 with setuptools) on ffmpeg 9.0.2 with
  Mac-made and with Linux-made media, and on ffmpeg 6.1.2; ~5.6 min.
