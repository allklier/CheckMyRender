"""Config loader: spec sheets (job data) and profiles (rules) in YAML.

Profile rules (CLAUDE.md "Substitution rules"):
- `extends: <name>` chains are resolved first (cycle = error), then ${spec.*} refs.
- Merge: mappings deep-merge (child wins per key); lists and scalars are REPLACED
  wholesale by the child (no list concatenation).
- A string that is exactly "${spec.a.b}" is replaced by the referenced value with
  its type kept (int, list, mapping...). A ref embedded in a longer string is
  interpolated with str(); the referenced value must then be a scalar.
- Path segments that are integers index into lists (${spec.audio.tracks.0.layout}).
- Missing key = ConfigError. Only the `spec.` namespace exists; no expressions.
- Lazy: entries of checks with `enabled: false` are not substituted (refs kept verbatim).
  Params a check lists in `lazy_params` (filename: `tags`) are substituted per entry; an entry
  with a missing key becomes {"$missing": text}, an error only when the check uses it.
- Per check: reserved keys `enabled` (default true), `severity` (default fail),
  `quality` (fast|high, default high) and `max_findings` (report cap, 0 = all; default
  from `cmr check --max-findings`, 10); all other keys are check params.
"""
from __future__ import annotations

import copy
import fnmatch
import hashlib
import importlib.resources
import os
import re
from pathlib import Path

import jsonschema
import yaml

from .schemas import JOB_SCHEMA, SPEC_SCHEMA, PROFILE_SCHEMA
from .textnorm import nfc



def stock_profiles_dir() -> Path:
    """Folder of the stock profiles. Installed (`pip install .`): package data `cmr/profiles`
    (pyproject maps the repo's profiles/ to package `cmr.profiles`); source tree and editable
    install: the repo's top-level profiles/ (src/cmr has no profiles folder there)."""
    pkg = Path(str(importlib.resources.files("cmr").joinpath("profiles")))
    if pkg.is_dir():
        return pkg
    return Path(__file__).resolve().parents[2] / "profiles"


PROFILES_DIR = stock_profiles_dir()
_REF = re.compile(r"\$\{([^}]*)\}")


class ConfigError(ValueError):
    pass


class MissingSpecKey(ConfigError):
    """A `${spec.*}` reference whose key the spec does not have (D4). `field` = the dotted
    spec field (e.g. audio.loudness), `missing` = the first absent part, `where` = who
    references it (set by the caller). `explain()` gives the user-facing text (D31)."""

    def __init__(self, ref: str, field: str, missing: str):
        self.ref, self.field, self.missing, self.where = ref, field, missing, None
        super().__init__(f"missing spec key ${{{ref}}} (no '{missing}')")

    def explain(self, spec_path=None, job_path=None) -> str:
        top = self.field.split(".")[0]
        yaml_path = ": ".join(self.field.split(".")) + ":"
        sheet = "the spec sheet" + (f" {spec_path}" if spec_path else "")
        lines = [f"missing spec key ${{{self.ref}}}" + (f", used by {self.where}" if self.where else ""),
                 f"  the spec has no '{self.missing}'."]
        if top in JOB_SECTIONS:   # job-level data: normally in the job file (D27, D31)
            lines.append(f"  Fill in `{yaml_path}` in the job file " + (
                f"{job_path}" if job_path else "(none is in use: pass --job, or run `cmr check` "
                f"in the folder of {JOB_FILE})") + f" or in {sheet}")
        else:
            lines.append(f"  Fill in `{yaml_path}` in {sheet}")
        if self.where and self.where.startswith("profile check"):
            lines.append("  or switch that check off in the profile (`enabled: false`).")
        lines.append("  Spec fields are explained in USERGUIDE.md, \"Spec sheets: the job facts\".")
        return "\n".join(lines)


def _load_yaml(path: Path) -> tuple[dict, str]:
    try:
        text = Path(path).read_text()
    except OSError as e:
        raise ConfigError(f"cannot read {path}: {e}") from e
    try:
        data = nfc(yaml.safe_load(text))     # D32: spec/job strings compared in NFC
    except yaml.YAMLError as e:
        raise ConfigError(f"YAML error in {path}: {e}") from e
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: top level must be a mapping")
    return data, hashlib.sha256(text.encode()).hexdigest()


def _validate(data: dict, schema: dict, what: str) -> None:
    v = jsonschema.Draft202012Validator(schema)
    errs = sorted(v.iter_errors(data), key=lambda e: list(e.path))
    if errs:
        msgs = [f"{'/'.join(map(str, e.path)) or '<root>'}: {e.message}" for e in errs]
        raise ConfigError(f"{what} invalid:\n  " + "\n  ".join(msgs))


def load_spec(path: Path) -> tuple[dict, str]:
    spec, sha = _load_yaml(path)
    _validate(spec, SPEC_SCHEMA, f"spec {path}")
    _check_layout_shape(spec.get("timing") or {})
    return resolve_paths(spec, Path(path).resolve().parent), sha


JOB_SECTIONS = ("job", "deliverables", "slate")
_PATH_KEYS = (("deliverables", "csv"), ("slate", "template"))   # relative to the file that sets them
JOB_FILE = "job.yaml"            # D31: found in the current folder (or --job / --job-dir)
JOB_WAIVERS = "waivers.yaml"     # D31: default waiver file next to job.yaml
_RUN_KEYS = ("spec", "waivers", "output")   # job.yaml top-level paths (D31); `profile` see below


def resolve_paths(data: dict, base: Path) -> dict:
    """deliverables.csv / slate.template given relative to `base` (the file's folder)."""
    for sec, key in _PATH_KEYS:
        v = (data.get(sec) or {}).get(key)
        if isinstance(v, str) and v and not Path(v).is_absolute():
            data[sec][key] = str((Path(base) / v).resolve())
    return data


def load_job(path: Path, shot: str | None = None) -> tuple[dict, str]:
    """Job file (D27): job constants, deliverables CSV settings, slate template + expectations.
    With a shot list (`shots:`) the shot's row is applied (`load_job_full`)."""
    job, sha, _ = load_job_full(path, shot)
    return job, sha


def shots_path(data: dict, path: Path) -> Path | None:
    """The shot list named by a job file's `shots:` (relative to the job file), or None."""
    v = data.get("shots")
    return (Path(path).resolve().parent / Path(v).expanduser()).resolve() if v else None


def job_shots(path: Path) -> tuple[Path, list, dict] | None:
    """(shot list path, [shots.Shot], the job file's data as written) of a job file with
    `shots:`, else None. Validates the job file and the whole shot list (ConfigError)."""
    from . import shots as S
    data, _ = _load_yaml(path)
    _validate(data, JOB_SCHEMA, f"job file {path}")
    csvp = shots_path(data, path)
    return (csvp, S.load(csvp), data) if csvp else None


def load_job_full(path: Path, shot: str | None = None) -> tuple[dict, str, object]:
    """(job dict, sha256, shots.Shot or None). A job file with `shots:` needs the shot name
    (else shots.ShotRequired): `{shot}` / `{shot.COLUMN}` are substituted in every string and
    the row's cells applied (shots.apply), then the result is validated again. A job file
    without `shots:` must not use placeholders and takes no shot."""
    from . import shots as S
    job, sha = _load_yaml(path)
    _validate(job, JOB_SCHEMA, f"job file {path}")
    csvp = shots_path(job, path)
    row = None
    if csvp is None:
        if shot is not None:
            raise ConfigError(f"--shot {shot}: the job file {path} has no shot list (`shots:`)")
        toks = S.tokens_in(job)
        if toks:
            raise ConfigError(f"job file {path} uses {sorted(set(toks))} but has no shot list: "
                              "add `shots: shots.csv` (one row per shot)")
    else:
        lst = S.load(csvp)
        if shot is None:
            raise S.ShotRequired(
                f"the job file {path} has a shot list ({csvp}, {len(lst)} shot(s)): give "
                "--shot NAME, --shots A,B or --all-shots (`cmr shots list` shows them)")
        row = S.find(lst, shot, csvp)
        job = S.apply(S.substitute({k: v for k, v in job.items() if k != "shots"}, row), row)
        _validate(job, JOB_SCHEMA, f"job file {path} for {row.where}")
    return resolve_paths(job, Path(path).resolve().parent), sha, row


def find_job(job: str | None = None, job_dir: str | None = None, no_job: bool = False,
             cwd: Path | None = None) -> Path | None:
    """The job file of a run (D31): `--job PATH`, else `--job-dir DIR` (DIR/job.yaml), else
    ./job.yaml when it exists (not with `--no-job`). An explicit one must exist."""
    if job:
        p = Path(job)
    elif job_dir:
        p = Path(job_dir) / JOB_FILE
    else:
        p = Path(cwd or Path.cwd()) / JOB_FILE
        return None if no_job or not p.is_file() else p
    if not p.is_file():
        raise ConfigError(f"job file {p} not found")
    return p


def job_settings(path: Path, shot: str | None = None) -> dict:
    """What a job file says about the run (D31): {path (as given), dir, id, spec, profile,
    waivers, waivers_named, output, input ({folder, pattern, pick} or None), inputs (D38:
    job_inputs() or None), shot (shot list: {name, row, csv, skip, frames} or None)}. Other
    paths are absolute (relative ones resolve from the job file's folder). `profile` stays a
    stock profile name unless it looks like a path (has `/` or ends in .yaml/.yml). `waivers`
    defaults to waivers.yaml next to the job file (it may not exist yet: no waivers);
    `waivers_named` says whether the job file set it. With a shot list `shot` is required and
    every path is the shot's (`{shot}` substituted, cmr.shots)."""
    data, _, row = load_job_full(path, shot)
    base = Path(path).resolve().parent
    out = {"path": str(path), "dir": str(base),
           "id": (data.get("job") or {}).get("id"),
           "shot": None if row is None else {"name": row.name, "row": row.row, "csv": row.csv,
                                             "skip": row.skip, "frames": row.frames}}
    for k in _RUN_KEYS:   # `~` allowed; an absolute path stays as it is
        out[k] = str((base / Path(data[k]).expanduser()).resolve()) if data.get(k) else None
    prof = data.get("profile")
    if prof and ("/" in prof or Path(prof).suffix in (".yaml", ".yml")):
        prof = str((base / Path(prof).expanduser()).resolve())
    out["profile"] = prof
    inp = data.get("input")
    out["input"] = None if not inp else {
        "folder": str((base / Path(inp["folder"]).expanduser()).resolve()),
        "pattern": inp.get("pattern", "*"), "pick": inp.get("pick", "latest")}
    if inp and inp.get("kind"):     # version folders (D31 addendum): `kind: sequence`
        out["input"]["kind"] = inp["kind"]
    try:
        out["inputs"] = job_inputs(data.get("inputs"), base)
    except ConfigError as e:
        if row is None:
            raise
        raise ConfigError(f"{row.where}: {e}") from None
    out["waivers_named"] = out["waivers"] is not None
    if out["waivers"] is None:
        out["waivers"] = str(base / JOB_WAIVERS)
    return out


def job_inputs(inp: dict | None, base: Path) -> dict | None:
    """job.yaml `inputs:` (D38) with paths resolved from the job file's folder (`~` allowed).
    Every named file/folder must exist and a matte pattern must name an EXR sequence
    (ConfigError, exit 3). The offline may be an image sequence (D38 addendum: a pattern
    `name####.jpg` / `name.%04d.jpg`, one frame, or a folder; JPEG/PNG/TIFF/EXR), which must
    hold frames. `offset` stays None when not given (pairing uses 0; the offset measurement
    reports the measured value as INFO then, WARN when a given one disagrees). Returns {edit,
    offline {file, edit, colour, offset, sequence}, mattes [{folder, pattern, channel,
    offset}]} or None when the job file has no `inputs:` block."""
    if inp is None:
        return None
    from .inputs import DEFAULT_MATTE_CHANNEL, DEFAULT_OFFLINE_COLOUR, is_image_sequence
    from .sequence import IMAGE_EXTS, SequenceError, open_sequence, parse_arg

    def path(v, what, folder=False):
        p = (base / Path(v).expanduser()).resolve()
        if not (p.is_dir() if folder else p.is_file()):
            raise ConfigError(f"job inputs: {what} {p} not found")
        return str(p)
    out = {"edit": path(inp["edit"], "edit") if inp.get("edit") else None, "offline": None,
           "mattes": []}
    off = inp.get("offline")
    if off:
        f = str((base / Path(off["file"]).expanduser()).resolve())
        seq = is_image_sequence(f)
        if seq:
            try:
                s = open_sequence(f, read_headers=False, exts=IMAGE_EXTS)
            except SequenceError as e:
                raise ConfigError(f"job inputs: offline.file: {e}") from None
            if s.suffix.lower() not in IMAGE_EXTS:
                raise ConfigError(f"job inputs: offline.file {off['file']!r}: an image sequence "
                                  f"must be one of {', '.join(IMAGE_EXTS)}")
        else:
            f = path(off["file"], "offline.file")
        out["offline"] = {"file": f,
                          "edit": path(off["edit"], "offline.edit") if off.get("edit") else None,
                          "colour": off.get("colour") or DEFAULT_OFFLINE_COLOUR,
                          "offset": off.get("offset"), "sequence": seq}
        # D36 addendum: declared matte / extra exclusions (keys only when given)
        if "matte" in off:
            out["offline"]["matte"] = off["matte"]
        for i, r in enumerate(off.get("ignore_regions") or []):
            if not (r["x1"] > r["x0"] and r["y1"] > r["y0"]):
                raise ConfigError(f"job inputs: offline.ignore_regions[{i}]: x1 > x0 and y1 > y0 "
                                  f"needed (frame fractions), got {r}")
        if off.get("ignore_regions"):
            out["offline"]["ignore_regions"] = off["ignore_regions"]
    for i, m in enumerate(inp.get("mattes") or []):
        folder = path(m["folder"], f"mattes[{i}].folder", folder=True)
        try:
            parse_arg(Path(folder) / m["pattern"])
        except SequenceError as e:
            raise ConfigError(f"job inputs: mattes[{i}].pattern: {e}") from None
        if Path(m["pattern"]).suffix.lower() != ".exr":
            raise ConfigError(f"job inputs: mattes[{i}].pattern {m['pattern']!r}: an EXR "
                              "sequence name like name.####.exr")
        out["mattes"].append({"folder": folder, "pattern": m["pattern"],
                              "channel": m.get("channel") or DEFAULT_MATTE_CHANNEL,
                              "offset": m.get("offset")})
    if inp.get("sources"):          # D41: source plates (EXR sequences); key only when given
        out["sources"] = []
    for i, s in enumerate(inp.get("sources") or []):
        f = str((base / Path(s["file"]).expanduser()).resolve())
        try:
            sq = open_sequence(f, read_headers=False)
        except SequenceError as e:
            raise ConfigError(f"job inputs: sources[{i}].file: {e}") from None
        if sq.suffix.lower() != ".exr":
            raise ConfigError(f"job inputs: sources[{i}].file {s['file']!r}: an EXR sequence "
                              "(name.####.exr, name.%04d.exr, one frame or a folder)")
        out["sources"].append({"file": f, "colour": s.get("colour"), "offset": s.get("offset")})
        if s.get("role"):
            out["sources"][-1]["role"] = s["role"]
    if sum(1 for s in out.get("sources") or [] if s.get("role") == "base") > 1:
        raise ConfigError("job inputs: sources: only one entry may have `role: base`")
    return out


def _merge_strict(base, add, where: str):
    """Deep merge; the same key with a DIFFERENT scalar/list value in both is a ConfigError
    (a value is never typed twice: spec and job file must not contradict each other)."""
    if isinstance(base, dict) and isinstance(add, dict):
        out = dict(base)
        for k, v in add.items():
            out[k] = _merge_strict(base[k], v, f"{where}.{k}") if k in base else copy.deepcopy(v)
        return out
    if base != add:
        raise ConfigError(f"{where} is set in both the spec ({base!r}) and the job file ({add!r})")
    return copy.deepcopy(add)


def merge_job(spec: dict, job: dict) -> dict:
    """The job file is the job-level part of the spec: merged into one spec (sections job,
    deliverables, slate); contradicting values are a ConfigError."""
    out = copy.deepcopy(spec)
    for sec in JOB_SECTIONS:
        if sec in job:
            out[sec] = _merge_strict(out.get(sec) or {}, job[sec] or {}, sec)
    return out


def build_spec(spec_path, job_path=None, deliverables_csv=None, row=None,
               shot: str | None = None) -> tuple[dict, dict]:
    """The one merged spec: spec sheet + job file (D27) + run-time `--deliverables`/`--row`.
    `${spec.*}` refs inside the job sections are resolved here (load time, D4); `{ns.*}`
    tokens stay for run time. `shot`: the shot of a job file with a shot list (its `frames`
    -> timing.program_duration_frames, apply_shot_frames). Returns (spec, inputs {spec:
    {path, sha256}, job: {...}})."""
    spec, sha = load_spec(Path(spec_path))
    inputs = {"spec": {"path": str(spec_path), "sha256": sha}}
    if job_path:
        job, jsha, srow = load_job_full(Path(job_path), shot)
        spec = merge_job(spec, job)
        inputs["job"] = {"path": str(job_path), "sha256": jsha}
        if srow is not None:
            apply_shot_frames(spec, srow)
    if deliverables_csv:
        spec.setdefault("deliverables", {})["csv"] = str(Path(deliverables_csv).resolve())
    if row is not None:
        spec.setdefault("deliverables", {})["row"] = str(row)
    for sec in JOB_SECTIONS:
        if sec in spec:
            try:
                spec[sec] = substitute(spec[sec], spec)
            except MissingSpecKey as e:
                e.where = f"`{sec}:` section of the spec sheet or job file"
                raise
    filename_regex(spec.get("job") or {})   # invalid regex / conflicting name keys: exit 3
    return spec, inputs


def apply_shot_frames(spec: dict, shot) -> None:
    """Shot list `frames` -> spec timing.program_duration_frames (the expected picture frame
    count is required on every shot: it catches aborted renders). A blank cell is an error
    unless the spec sets the count; the spec and the shot list must not disagree (a value is
    never typed twice, as for spec vs job file)."""
    t = spec.setdefault("timing", {})
    have = t.get("program_duration_frames")
    if shot.frames is None:
        if have is None:
            raise ConfigError(f"{shot.where}: `frames` is empty: the expected picture frame count "
                              "(without the slate) is required; fill it in the shot list")
        return
    if have is not None and have != shot.frames:
        raise ConfigError(f"timing.program_duration_frames is set in both the spec ({have}) and "
                          f"the shot list (frames {shot.frames}, {shot.where}): with a shot "
                          "list leave it out of the spec")
    t["program_duration_frames"] = shot.frames


def filename_regex(job: dict) -> re.Pattern | None:
    """The compiled spec `job.filename_regex` (matched with fullmatch against the file name),
    or None. ConfigError for an invalid regex, or when job.filename / job.naming_pattern is
    given as well (only one way to say what the name must be)."""
    rx = job.get("filename_regex")
    if not rx:
        return None
    both = [k for k in ("filename", "naming_pattern") if job.get(k)]
    if both:
        raise ConfigError(f"spec job.filename_regex and job.{both[0]} are both set: give only "
                          "one (filename_regex for a pattern, filename/naming_pattern for one "
                          "exact name)")
    try:
        return re.compile(rx)
    except re.error as e:
        raise ConfigError(f"spec job.filename_regex '{rx}' is not a valid regular expression: "
                          f"{e}") from None


VERSION_GROUP = "version"   # named group of job.filename_regex that `pick: latest` sorts by
REGEX_EXAMPLE = r"^Color_6K_v(?P<version>\d+)\.mov$"
FOLDER_REGEX_EXAMPLE = r"^SHOT_v(?P<version>\d+)$"


def _folder_regex(job: dict, pick: str) -> re.Pattern:
    """The spec's job.folder_regex compiled, with a `version` group (ConfigError otherwise)."""
    try:
        rx = re.compile(job["folder_regex"]) if job.get("folder_regex") else None
    except re.error as e:
        raise ConfigError(f"spec job.folder_regex '{job['folder_regex']}' is not a valid regular "
                          f"expression: {e}") from None
    if rx is None or VERSION_GROUP not in rx.groupindex:
        raise ConfigError(
            f"job input `kind: sequence` with `pick: {pick}` needs the spec's job.folder_regex "
            f"(matched on the version folder names) with a named group (?P<{VERSION_GROUP}>\\d+) "
            f"holding the version number, e.g. '{FOLDER_REGEX_EXAMPLE}'" +
            (f" (the spec's regex '{rx.pattern}' has none)" if rx else " (the spec has none)"))
    return rx


def _pick_version_folder(folder: Path, pattern: str, pick: str, job: dict) -> dict:
    """`input: {kind: sequence}` (D31 addendum, version folders): candidates are SUBFOLDERS of
    `folder` matching the glob (dot-folders and files ignored); the version is the `version`
    group of job.folder_regex on the folder NAME. A candidate counts only when it holds exactly
    one EXR sequence; when job.filename_regex has a `version` group too and matches the
    sequence name (`SHOT_v003.####.exr`), both numbers must agree, else a WARN notice (the
    folder number still decides: the file names are checked by the filename check)."""
    from . import sequence as seq_mod
    rx = _folder_regex(job, pick)
    frx = filename_regex(job)
    frx = frx if frx is not None and VERSION_GROUP in frx.groupindex else None
    names = sorted(n for n in os.listdir(folder) if not n.startswith(".")
                   and fnmatch.fnmatchcase(nfc(n), pattern) and (folder / n).is_dir())
    notices, ok, seqs, bad = [], {}, {}, {}

    def notice(n, why):
        notices.append({"severity": "WARN", "file": n, "message": why})
    for n in names:
        m = rx.fullmatch(nfc(n))
        v = m and m.group(VERSION_GROUP)
        if not m:
            notice(n, f"folder name does not match job.folder_regex '{rx.pattern}': not "
                      "considered (check the name)")
            continue
        if not (v and v.isascii() and v.isdigit()):
            notice(n, f"the version group of job.folder_regex is {v!r}, not a number: not considered")
            continue
        try:
            seq = seq_mod.open_sequence(folder / n, read_headers=False)
        except seq_mod.SequenceError as e:
            notice(n, f"{e}: not considered (a version folder holds one EXR sequence)")
            bad[int(v)] = (n, str(e))
            continue
        fm = frx.fullmatch(nfc(seq.display)) if frx else None
        fv = fm and fm.group(VERSION_GROUP)
        if fv and fv.isascii() and fv.isdigit() and int(fv) != int(v):
            notice(n, f"the folder says version {int(v)} but its sequence {seq.display} says "
                      f"version {int(fv)} (job.filename_regex): picked by the folder number")
        ok.setdefault(int(v), []).append(n)
        seqs[n] = seq.display
    if not ok:
        found = ", ".join(names) if names else "nothing"
        raise ConfigError(f"job input: no folder in {folder} matching {pattern!r} matches "
                          f"job.folder_regex '{rx.pattern}' and holds one EXR sequence (the "
                          f"pattern found: {found})")
    dup = {v: ns for v, ns in ok.items() if len(ns) > 1}
    if dup:
        raise ConfigError("job input: several folders have the same version number: " + "; ".join(
            f"version {v}: {', '.join(ns)}" for v, ns in sorted(dup.items())))
    version = max(ok)
    if bad and max(bad) > version:   # user decision 2026-11-30: never fall back to an older version
        n, why = bad[max(bad)]
        raise ConfigError(f"job input: the newest version folder {n} (version {max(bad)}) holds no "
                          f"usable sequence ({why}); cmr does not fall back to an older version "
                          f"(highest usable: version {version})")
    name = ok[version][0]
    return {"folder": str(folder), "pattern": pattern, "pick": pick, "kind": "sequence",
            "picked": name, "path": str(folder / name), "sequence": seqs[name],
            "version": version, "conforming": sum(map(len, ok.values())), "notices": notices}


def pick_input(inp: dict, job: dict) -> dict:
    """job.yaml `input:` (D31 addendum): the file to check in `inp['folder']`. Candidates =
    names matching the glob `pattern` (fnmatch, case-sensitive, not recursive; dot-files such
    as macOS `._x` AppleDouble files ignored; NFC-compared). `pick: latest` = the HIGHEST
    number in the `version` group of `job.filename_regex` (numeric, not newest mtime).
    Candidates that do not match the regex are not considered and come back as WARN notices
    (never skipped silently). ConfigError: no folder, regex without a version group, no
    conforming candidate (lists what the glob found), two candidates with one version.
    Returns {folder, pattern, pick, picked (name), path, version, conforming, notices}."""
    folder, pattern, pick = Path(inp["folder"]), inp.get("pattern") or "*", inp.get("pick") or "latest"
    if not folder.is_dir():
        raise ConfigError(f"job input folder {folder} not found (job.yaml `input: folder:`)")
    if inp.get("kind") == "sequence":
        return _pick_version_folder(folder, pattern, pick, job)
    rx = filename_regex(job)
    if rx is None or VERSION_GROUP not in rx.groupindex:
        raise ConfigError(
            f"job input `pick: {pick}` needs the spec's job.filename_regex with a named group "
            f"(?P<{VERSION_GROUP}>\\d+) holding the version number, e.g. '{REGEX_EXAMPLE}'" +
            (f" (the spec's regex '{rx.pattern}' has none)" if rx else " (the spec has none)"))
    names = sorted(n for n in os.listdir(folder) if not n.startswith(".")
                   and fnmatch.fnmatchcase(nfc(n), pattern) and (folder / n).is_file())
    notices, ok = [], {}
    for n in names:
        m = rx.fullmatch(nfc(n))
        v = m and m.group(VERSION_GROUP)
        if not m:
            why = f"does not match job.filename_regex '{rx.pattern}'"
        elif not (v and v.isascii() and v.isdigit()):
            why = f"the version group of job.filename_regex is {v!r}, not a number"
        else:
            ok.setdefault(int(v), []).append(n)
            continue
        notices.append({"severity": "WARN", "file": n,
                        "message": f"{why}: not considered (check the name)"})
    if not ok:
        found = ", ".join(names) if names else "nothing"
        raise ConfigError(f"job input: no file in {folder} matching {pattern!r} matches "
                          f"job.filename_regex '{rx.pattern}' (the pattern found: {found})")
    dup = {v: ns for v, ns in ok.items() if len(ns) > 1}
    if dup:
        raise ConfigError("job input: several files have the same version number: " + "; ".join(
            f"version {v}: {', '.join(ns)}" for v, ns in sorted(dup.items())))
    version = max(ok)
    name = ok[version][0]
    return {"folder": str(folder), "pattern": pattern, "pick": pick, "picked": name,
            "path": str(folder / name), "version": version,
            "conforming": sum(map(len, ok.values())), "notices": notices}


def _check_layout_shape(timing: dict) -> None:
    head = timing.get("head_layout") or []
    progs = [i for i, s in enumerate(head) if s["type"] == "program"]
    if head and progs != [len(head) - 1]:
        raise ConfigError("spec timing.head_layout: exactly one 'program' segment, and it must be last")
    for name in ("head_layout", "tail_layout"):
        for s in timing.get(name) or []:
            if s["type"] != "program" and "frames" not in s:
                raise ConfigError(f"spec timing.{name}: segment {s['type']!r} needs 'frames'")
    if any(s["type"] == "program" for s in timing.get("tail_layout") or []):
        raise ConfigError("spec timing.tail_layout must not contain 'program'")


def deep_merge(base, child):
    if isinstance(base, dict) and isinstance(child, dict):
        out = dict(base)
        for k, v in child.items():
            out[k] = deep_merge(base[k], v) if k in base else copy.deepcopy(v)
        return out
    return copy.deepcopy(child)


def find_profile(name_or_path: str) -> Path:
    p = Path(name_or_path)
    if p.suffix in (".yaml", ".yml") and p.exists():
        return p
    cand = PROFILES_DIR / f"{name_or_path}.yaml"
    if cand.exists():
        return cand
    raise ConfigError(f"profile {name_or_path!r} not found (looked in {PROFILES_DIR})")


def list_profiles() -> list[str]:
    return sorted(p.stem for p in PROFILES_DIR.glob("*.yaml"))


def load_profile_raw(name_or_path: str) -> tuple[dict, list[str]]:
    """Resolve `extends`. Returns merged profile + list of sha256 of each file (base first)."""
    chain, shas, seen = [], [], []
    cur = name_or_path
    while cur is not None:
        path = find_profile(cur).resolve()
        if path in seen:
            raise ConfigError("profile extends cycle: " + " -> ".join(str(s.stem) for s in seen + [path]))
        seen.append(path)
        data, sha = _load_yaml(path)
        _validate(data, PROFILE_SCHEMA, f"profile {path}")
        chain.append(data)
        shas.append(sha)
        nxt = data.get("extends")
        # 'extends' resolves next to the extending file first, then via PROFILES_DIR
        if nxt is None:
            cur = None
        else:
            sib = path.parent / (nxt if Path(nxt).suffix else f"{nxt}.yaml")
            cur = str(sib) if sib.exists() else nxt
    merged: dict = {}
    for data in reversed(chain):
        merged = deep_merge(merged, data)
    merged.pop("extends", None)
    merged["name"] = chain[0]["name"]
    return merged, list(reversed(shas))


def lookup(spec: dict, ref: str):
    parts = ref.strip().split(".")
    if parts[0] != "spec" or len(parts) < 2:
        raise ConfigError(f"unsupported reference ${{{ref}}} (only ${{spec.*}})")
    cur = spec
    for i, part in enumerate(parts[1:], 1):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            raise MissingSpecKey(ref.strip(), ".".join(parts[1:]), ".".join(parts[1:i + 1]))
    return copy.deepcopy(cur)


def substitute(obj, spec: dict):
    if isinstance(obj, dict):
        return {k: substitute(v, spec) for k, v in obj.items()}
    if isinstance(obj, list):
        return [substitute(v, spec) for v in obj]
    if isinstance(obj, str):
        m = _REF.fullmatch(obj)
        if m:
            return lookup(spec, m.group(1))

        def repl(mm):
            v = lookup(spec, mm.group(1))
            if isinstance(v, (dict, list)):
                raise ConfigError(f"${{{mm.group(1)}}} is a {type(v).__name__}; "
                                  "only scalars can be embedded in a string")
            return str(v)
        return _REF.sub(repl, obj)
    return obj


def is_disabled(cfg) -> bool:
    return isinstance(cfg, dict) and cfg.get("enabled", True) is False


MISSING = "$missing"   # marker of a lazy param entry whose ${spec.*} key the spec lacks


def _lazy_params() -> dict[str, tuple[str, ...]]:
    """{check_id: Check.lazy_params} of the check plugins (imported late: engine imports
    this module)."""
    from . import engine
    engine.load_checks()
    return {cid: c.lazy_params for cid, c in engine.REGISTRY.items() if c.lazy_params}


def _substitute_check(cfg, spec: dict, lazy: tuple[str, ...]):
    """substitute() for one enabled check entry. Params named in the check's `lazy_params`
    (mappings) are substituted entry by entry: an entry whose ${spec.*} key is missing becomes
    {MISSING: "<error text>"} instead of failing the load; the check raises it only if it
    actually uses that entry (e.g. filename `tags.audio_tag` on a picture-only spec)."""
    if not lazy or not isinstance(cfg, dict):
        return substitute(cfg, spec)
    out = {}
    for k, v in cfg.items():
        if k in lazy and isinstance(v, dict):
            out[k] = {}
            for name, entry in v.items():
                try:
                    out[k][name] = substitute(entry, spec)
                except MissingSpecKey as e:
                    out[k][name] = {MISSING: str(e)}
        else:
            out[k] = substitute(v, spec)
    return out


def resolve_profile(name_or_path: str, spec: dict) -> tuple[dict, list[str]]:
    """Merged profile with ${spec.*} substituted. Lazy for checks with `enabled: false`: their
    entries keep the refs verbatim (never looked up, so a spec without e.g. an audio section
    loads a profile whose audio checks are switched off). Enabled checks: a missing key is a
    ConfigError (D4), except inside entries of a check's `lazy_params` (_substitute_check)."""
    merged, shas = load_profile_raw(name_or_path)
    lazy = _lazy_params()
    out = {}
    for k, v in merged.items():
        if k == "checks":
            out[k] = {}
            for cid, cfg in (v or {}).items():
                try:
                    out[k][cid] = (copy.deepcopy(cfg) if is_disabled(cfg) else
                                   _substitute_check(cfg, spec, lazy.get(cid, ())))
                except MissingSpecKey as e:
                    e.where = f"profile check {cid} (profile {merged.get('name')!r})"
                    raise
        else:
            try:
                out[k] = substitute(v, spec)
            except MissingSpecKey as e:
                e.where = f"profile key {k!r} (profile {merged.get('name')!r})"
                raise
    return out, shas
