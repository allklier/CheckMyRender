# Setting up QC for a comp job - playbook

For a Claude Code session (or a person) setting up `cmr` for a new production or a new shot.
It is the procedure; the reasons behind each rule are the numbered decisions in the cmr repo's
`CLAUDE.md` (D-numbers below). Per-job facts never go here: they go in the job folder's
`README.md` (see the end).

## 0. Before anything: safety and confidentiality
1. **Is the job under NDA?** If yes (D34): never view frames, stills, mattes or derived
   pictures; work from numbers that cmr prints (counts, frame numbers, timecodes, scalars,
   enums). The user may allow viewing the SLATE frame only; slates can carry a picture
   thumbnail: never describe it. No pixels leave the premises.
2. **Where do the inputs live?** If any input is on synced or shared production storage (e.g.
   a LucidLink mount) where a write or delete propagates to another company, it must be a
   protected read-only root (D40): `install.sh --root <cmr folder> --protect <mount>` (give
   the mount AND any symlink path users reach it through), then `cmr doctor` must show
   `sandbox: active` and `read-only` for every root. Only ever LIST or READ there. Reports,
   waivers, red mattes and temp files go to the cmr work area or /tmp, never the mount.
3. Explain every non-obvious remote command before running it.

## 1. Collect the facts (ask, then verify from numbers)
Start with a read-only scan of ONE shot folder: `cmr job init <shot folder> --job-dir <job
folder in the cmr work area>` lists version folders (newest, frame range, header summary),
offline, matte and source plate candidates and colour header attributes, and drafts `job.yaml`
(with `{shot}` placeholders) and `shots.csv` there. It reads names and EXR headers only (no
pixels: fine on NDA jobs) and never writes inside a protected root. Everything it marks
`CHECK:` is a question for the user, never a decision: which offline, which mattes (only the
ones the user names), channels, offsets, colour spaces, whether the first frame is a slate.
It never fills in the expected frame count. Then ask the user, and verify each answer with a
read-only probe (`cmr probe <path>` reads headers only). Answers from memory can be wrong;
numbers decide.

| Fact | Ask | Verify with |
|---|---|---|
| Render location and versioning | folder with one subfolder per published version? | listing; `cmr probe` on the newest |
| Which version to check | the latest only (D31 addendum: never fall back) | `input: kind: sequence, pick: latest` |
| Slate | first frame(s) a slate? layout? | frame count vs picture count; slate OCR dump (if allowed) |
| Picture frame count | per shot (D: expected frame count) | must come from the user / shot list, NOT from the render |
| Handles | per shot (e.g. 8/8) | slate HANDLES; offline length = picture - handles |
| Colour space of the render | e.g. scene-linear S-Gamut3.Cine, ACEScg | ask; the source check (D41) shows a mismatch |
| Source plates | where, how many (split screens have several), colour space | listing + headers; frame numbers vs the render |
| Offline (editorial reference) | where, format, colour (usually display BT.1886, may be graded) | code-value percentiles vs the render (linear/log/display); matte bars from the row profile |
| Offline matte | expected letterbox/pillarbox? | row profile (solid bars = near-zero rows with a step) |
| Comp mattes | which ones (ignore others unless named), channel (A or R/G/B) | header channel list |
| Numbering quirks | slate inserted after the comp? (shifts inputs by 1) | `inputs.matte_offset` / offline mapping report the measured offset |
| Shot type | plain, split_screen or comp (D42) | inferred from the source count if not set; confirm |
| Slate expectations | what PROJECT must say (the production company's name, not the facility's internal one), FILE NAME form, DATE format | slate OCR |

## 2. Build the job folder (in the cmr work area, never on protected storage)
ONE job folder per production. Start from `templates/comp_job/` (spec, job.yaml, shots.csv,
profile, slate template) and the `cmr job init` draft.
- **Job file, written once per production (with the user):** profile, slate template, colour
  spaces, and the path conventions with `{shot}` where the shot name goes (`input.folder`,
  `input.pattern`, `inputs.offline.file`, matte folders, source plates; `output:
  reports/{shot}`, `waivers: waivers/{shot}.yaml`: one waiver file per shot, because a waiver
  belongs to one shot's picture). The production's DEFAULT handles and offsets go here.
- **Shot list `shots.csv`, one row per shot, edited by the user in a spreadsheet:** `shot`,
  `frames` (picture frames without the slate: REQUIRED, from the production, never measured
  from the render; it catches aborted renders), `handles` (e.g. `8/8`; its head number is the
  offline offset unless set otherwise), `type` (plain | split_screen | comp; blank = inferred),
  exceptions `matte_offset` / `offline_offset` / `base` (which source plate is the base
  plate on this shot, by number or file-name text such as `E02`; the production default is
  the first `inputs.sources` entry), `mattes` (`none` = this shot has no matte), `sources`
  (the plates this shot uses, `;`-separated, by number or file-name text such as `E01;E02`;
  blank = all plates of the job file; the base must be one of them) (a filled cell overrides
  the job file), `skip`,
  `notes`, own columns `x_...`. The spec sheet does NOT set `program_duration_frames` then.
- A shot with an input the convention does not cover (an extra matte, a plate in another
  place): give it its own column (`x_matte2`) used as `{shot.x_matte2}`, or, if it is truly
  one-off, a separate job file for that shot.
- `cmr shots list` in the job folder: every shot's resolved paths, frame counts of the inputs
  found, the version `input:` would pick, and any problem (missing frames cell, missing
  folder) before the first run.
- Slate template: `layout: aligned` or `label_colon`; set `ignore_regions` (frame fractions) over
  picture thumbnails, graphics and footers. Check every label is read with the OCR dump before
  the first run.
- Offsets (D38): render frame = input frame + offset; cmr measures and warns, but configure
  the expected value (e.g. offline +handles, matte +1 when the slate was inserted later).

## 3. First run and calibration
1. `cmr check --shot <SHOT> --quality fast` in the job folder (inside the sandbox via the
   launcher); later `cmr check --all-shots` (one report per shot in `reports/<shot>/`, a BATCH
   summary, exit code = the worst shot; `skip` rows are left out).
2. Read the report as numbers. Classify each finding: real error, setup error (wrong
   expectation, offset, colour space, template region), or detector sensitivity.
3. Setup errors: fix the job files; detector questions: ask the user to look at the red matte
   (`matte_out` to a local folder; the assistant never opens it on NDA jobs).
4. A shot the production company ACCEPTED after human review is a calibration reference: a
   FAIL there needs a justification (it found something real) or a setup fix.
5. Real errors the user accepts (e.g. a pipeline quirk): waivers with a reason (D17), never a
   loosened rule.
6. Then `--quality high` for the full pass.

## 4. Record what was learned
- Job folder `README.md`: the facts of section 1 that were confirmed, numbering quirks (and
  which shot list column carries them), the
  slate template's regions, decisions (waivers and why), open questions. Real paths and names
  are fine there (it is local to the workstation), never in the cmr repo.
- Generic lessons (a new failure class, a detector that needs a new option): report them for
  the cmr repo (CLAUDE.md decisions, TODO.md), with placeholders instead of names.
