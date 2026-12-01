"""Shot list (job.yaml `shots: shots.csv`): one job file per production, one CSV row per shot.

The job file is written once per production with `{shot}` placeholders in its paths; what
varies per shot lives in the shot list, a CSV the user edits in a spreadsheet:

  shot            REQUIRED: the shot name (the row key; `cmr check --shot NAME`). Letters,
                  digits, `_`, `-`, `.`; first a letter or digit (it goes into paths).
  frames          REQUIRED column: expected picture frames (no slate) ->
                  spec timing.program_duration_frames (catches aborted renders). A blank cell
                  is an error when that shot is checked (unless the spec sets the count).
  handles         `H/T` or `N` -> job.handles (slate HANDLES); its head number is also the
                  offline offset when neither the job file nor `offline_offset` gives one.
  type            plain | split_screen | comp -> job.shot_type (blank = inferred, D42).
  matte_offset    integer -> `offset` of EVERY inputs.mattes entry of that shot.
  offline_offset  integer -> inputs.offline.offset.
  base            which inputs.sources entry is this shot's BASE (background) plate: a number
                  = its 1-based position in the job file's list, else a text that must occur in
                  exactly ONE source's file name (e.g. E02). Blank = the job default (the
                  entry with `role: base`, else the first). Applied by setting `role: base` on
                  that entry and removing it from the others (the list order is kept).
                  With `sources` set, the base must be one of the selected plates.
  mattes          blank = the job file's inputs.mattes; `none` = this shot has no mattes (the
                  matte checks then run without them / skip as without `inputs.mattes`).
  sources         blank = every inputs.sources plate of the job file; else the plates this
                  shot uses, `;`-separated, each a 1-based position in the job file's list or
                  a text found in exactly ONE plate's file name (e.g. `E01` or `E01;E02`).
                  Plates not selected are dropped for the shot (they need not exist); the
                  inferred shot type counts the selected plates. When neither `base` nor the
                  job file's `role: base` names a selected plate, the first selected one is
                  the base (the default rule).
  skip            yes/x/true/1 = left out of `--all-shots` (blank/no/false/0 = checked).
  notes           free text, ignored by cmr.
  x_<anything>    user columns, ignored by cmr, usable as {shot.x_<anything>}.
Headers are normalised like the deliverables CSV (`Matte Offset` = matte_offset). Any other
column is a config error. Blank cell = not set (the job file's value applies). A cell that is
set OVERRIDES the job file's value: the job file holds the production defaults, the shot
list the per-shot values and exceptions.

Placeholders, in every string of the job file (not in the spec, profile or slate template):
`{shot}` = the shot name, `{shot.COLUMN}` = that column's cell (blank = error). In keys that
end in `_regex` the value is inserted regex-escaped. A job file without `shots:` must not use
them (config error).
"""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field
from pathlib import Path

from .config import ConfigError
from .deliverables import norm_header
from .textnorm import nfc

COLUMNS = ("shot", "frames", "handles", "type", "matte_offset", "offline_offset", "base",
           "mattes", "sources", "skip", "notes")
REQUIRED = ("shot", "frames")
USER_PREFIX = "x_"
SHOT_TYPES = ("plain", "split_screen", "comp")
SHOT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
HANDLES = re.compile(r"^(\d+)(?:/(\d+))?$")
SKIP_YES = {"yes", "y", "x", "true", "1", "skip"}
SKIP_NO = {"no", "n", "false", "0"}
TOKEN = re.compile(r"\{shot(?:\.([A-Za-z0-9_]+))?\}")


class ShotRequired(ConfigError):
    """The job file has a shot list but no shot was named (cmr check --shot / --all-shots)."""


@dataclass
class Shot:
    name: str
    row: int                        # line number in the CSV (header = line 1)
    csv: str                        # the shot list's path
    frames: int | None = None
    handles: str | None = None
    head: int | None = None         # head handle frames (first number of `handles`)
    type: str | None = None
    matte_offset: int | None = None
    offline_offset: int | None = None
    base: str | None = None
    no_mattes: bool = False         # `mattes` cell `none`
    sources: list[str] | None = None    # `sources` cell split at `;` (None = all plates)
    skip: bool = False
    cells: dict = field(default_factory=dict)   # normalised column -> stripped cell text

    @property
    def where(self) -> str:
        return f"shot {self.name} ({self.csv} row {self.row})"


def _int(v: str, what: str, minimum: int | None = None) -> int:
    try:
        n = int(v)
    except ValueError:
        raise ValueError(f"{what} {v!r} is not a whole number") from None
    if minimum is not None and n < minimum:
        raise ValueError(f"{what} {v!r} must be at least {minimum}")
    return n


def _shot(cells: dict, line: int, path: str) -> Shot:
    name = cells.get("shot", "")
    where = f"shot list {path} row {line}"
    if not name:
        raise ConfigError(f"{where}: the `shot` cell is empty")
    if not SHOT_NAME.fullmatch(name):
        raise ConfigError(f"{where}: shot name {name!r}: letters, digits, `_`, `-`, `.` only "
                          "(it is used in paths)")
    s = Shot(name, line, path, cells=cells)
    try:
        if cells.get("frames"):
            s.frames = _int(cells["frames"], "frames", 1)
        if cells.get("handles"):
            m = HANDLES.fullmatch(cells["handles"].replace(" ", ""))
            if not m:
                raise ValueError(f"handles {cells['handles']!r}: give head/tail like 8/8, or one number")
            s.handles, s.head = cells["handles"].replace(" ", ""), int(m.group(1))
        if cells.get("type"):
            if cells["type"] not in SHOT_TYPES:
                raise ValueError(f"type {cells['type']!r}: one of {', '.join(SHOT_TYPES)} (blank = inferred)")
            s.type = cells["type"]
        for k in ("matte_offset", "offline_offset"):
            if cells.get(k):
                setattr(s, k, _int(cells[k], k))
        if cells.get("base"):
            s.base = cells["base"]
        if cells.get("mattes"):
            if cells["mattes"].lower() != "none":
                raise ValueError(f"mattes {cells['mattes']!r}: `none` (this shot has no mattes) "
                                 "or blank (the job file's mattes)")
            s.no_mattes = True
        if cells.get("sources"):
            sel = [x.strip() for x in cells["sources"].split(";")]
            if not all(sel):
                raise ValueError(f"sources {cells['sources']!r}: plates separated by `;` "
                                 "(1-based numbers or file-name texts), no empty entries")
            s.sources = sel
        sk = cells.get("skip", "").lower()
        if sk and sk not in SKIP_YES | SKIP_NO:
            raise ValueError(f"skip {cells['skip']!r}: yes/x/true/1 to skip, blank/no/false/0 to check")
        s.skip = sk in SKIP_YES
    except ValueError as e:
        raise ConfigError(f"{where} (shot {name}): {e}") from None
    return s


def load(path) -> list[Shot]:
    """All rows of the shot list (blank lines skipped), validated. ConfigError with the CSV
    row number for unknown columns, a missing required column, bad cells, duplicate shots."""
    path = str(path)
    try:
        with open(path, newline="", encoding="utf-8-sig") as fh:
            reader = csv.reader(fh)
            header = next(reader, None)
            rows = [(reader.line_num, r) for r in reader]
    except OSError as e:
        raise ConfigError(f"cannot read the shot list {path}: {e}") from None
    except csv.Error as e:
        raise ConfigError(f"shot list {path}: {e}") from None
    if not header:
        raise ConfigError(f"shot list {path} is empty: it needs a header line ({', '.join(REQUIRED)}, ...)")
    cols = [norm_header(nfc(h)) for h in header]
    dup = sorted({c for c in cols if c and cols.count(c) > 1})
    unknown = [h for h, c in zip(header, cols)
               if c and c not in COLUMNS and not c.startswith(USER_PREFIX)]
    missing = [c for c in REQUIRED if c not in cols]
    if dup or unknown or missing or "" in cols:
        why = ([f"duplicate column(s) {dup}"] if dup else []) + \
              ([f"unknown column(s) {unknown}"] if unknown else []) + \
              ([f"missing column(s) {missing}"] if missing else []) + \
              (["a column without a header"] if "" in cols else [])
        raise ConfigError(f"shot list {path}: {'; '.join(why)}. Columns: {', '.join(COLUMNS)} "
                          f"(shot and frames required); own columns start with `{USER_PREFIX}`")
    out: list[Shot] = []
    seen: dict[str, int] = {}
    for line, r in rows:
        if not any(c.strip() for c in r):
            continue
        if len(r) > len(cols):
            raise ConfigError(f"shot list {path} row {line}: {len(r)} cells, the header has {len(cols)}")
        cells = {c: nfc(v).strip() for c, v in zip(cols, r)}
        s = _shot(cells, line, path)
        if s.name in seen:
            raise ConfigError(f"shot list {path}: shot {s.name} is listed twice (rows "
                              f"{seen[s.name]} and {line})")
        seen[s.name] = line
        out.append(s)
    return out


def find(shots: list[Shot], name: str, path) -> Shot:
    for s in shots:
        if s.name == name:
            return s
    names = ", ".join(s.name for s in shots[:12]) + (" ..." if len(shots) > 12 else "")
    raise ConfigError(f"shot {name!r} is not in the shot list {path} ({len(shots)} shot(s): "
                      f"{names or 'none'})")


def substitute(obj, shot: Shot, key: str = ""):
    """`{shot}` / `{shot.COLUMN}` in every string of obj (dict/list/str); values of keys ending
    in `_regex` are inserted regex-escaped."""
    if isinstance(obj, dict):
        return {k: substitute(v, shot, k) for k, v in obj.items()}
    if isinstance(obj, list):
        return [substitute(v, shot, key) for v in obj]
    if not isinstance(obj, str):
        return obj

    def repl(m):
        col = m.group(1)
        if col is None:
            v = shot.name
        else:
            col = norm_header(col)
            if col not in shot.cells and col not in COLUMNS:
                raise ConfigError(f"{{shot.{m.group(1)}}} in the job file: the shot list has no "
                                  f"column {col!r}")
            v = shot.cells.get(col, "")
            if not v:
                raise ConfigError(f"{shot.where}: `{col}` is empty but the job file uses "
                                  f"{{shot.{m.group(1)}}}")
        return re.escape(v) if key.endswith("_regex") else v
    return TOKEN.sub(repl, obj)


def tokens_in(obj) -> list[str]:
    """Every `{shot...}` placeholder in obj (for a job file without a shot list)."""
    if isinstance(obj, dict):
        return [t for v in obj.values() for t in tokens_in(v)]
    if isinstance(obj, list):
        return [t for v in obj for t in tokens_in(v)]
    return [m.group(0) for m in TOKEN.finditer(obj)] if isinstance(obj, str) else []


def _plate(shot: Shot, src: list, v: str, col: str) -> int:
    """Index of the inputs.sources entry a `base` / `sources` value names: a 1-based number,
    else a text found in exactly one plate's file name."""
    if v.isdigit():
        k = int(v) - 1
        if not 0 <= k < len(src):
            raise ConfigError(f"{shot.where}: {col} {v}: the job file has {len(src)} source(s) "
                              f"(1..{len(src)})")
        return k
    hits = [i for i, x in enumerate(src) if v in Path(x["file"]).name]
    if len(hits) != 1:
        raise ConfigError(f"{shot.where}: {col} {v!r} matches {len(hits)} source file names "
                          f"({', '.join(Path(x['file']).name for x in src)}); it must match "
                          "exactly one (or give its number)")
    return hits[0]


def apply(job: dict, shot: Shot) -> dict:
    """The shot's cells into the (substituted) job dict: handles -> job.handles, type ->
    job.shot_type, matte_offset -> every matte's offset, offline_offset -> offline.offset (else
    the head handle when the job file sets no offline offset), mattes `none` -> no mattes,
    sources -> the selected plates only, base -> `role: base` on that plate. A set cell
    overrides the job file. ConfigError when a column is set but the job file has no such
    input, or the base is not one of the selected plates."""
    if shot.handles:
        job.setdefault("job", {})["handles"] = shot.handles
    if shot.type:
        job.setdefault("job", {})["shot_type"] = shot.type
    inp = job.get("inputs") or {}
    if shot.no_mattes:
        if shot.matte_offset is not None:
            raise ConfigError(f"{shot.where}: matte_offset is set but mattes is `none`")
        inp.pop("mattes", None)
    if shot.matte_offset is not None:
        if not inp.get("mattes"):
            raise ConfigError(f"{shot.where}: matte_offset is set but the job file has no "
                              "inputs.mattes")
        for m in inp["mattes"]:
            m["offset"] = shot.matte_offset
    if shot.base is not None or shot.sources is not None:
        what = "base" if shot.sources is None else "sources"
        src = inp.get("sources") or []
        if not src:
            raise ConfigError(f"{shot.where}: {what} is set but the job file has no inputs.sources")
        sel = list(range(len(src))) if shot.sources is None else \
            [_plate(shot, src, v, "sources") for v in shot.sources]
        dup = sorted({i + 1 for i in sel if sel.count(i) > 1})
        if dup:
            raise ConfigError(f"{shot.where}: sources {';'.join(shot.sources)!r} selects plate(s) "
                              f"{dup} more than once")
        if shot.base is not None:
            k = _plate(shot, src, shot.base, "base")
            if k not in sel:
                raise ConfigError(f"{shot.where}: base {shot.base!r} is plate {k + 1} "
                                  f"({Path(src[k]['file']).name}), which is not one of the shot's "
                                  f"sources {';'.join(shot.sources)!r}")
        else:
            k = next((i for i in sel if src[i].get("role") == "base"), sel[0])
        sel = sorted(sel)                   # the job file's order is kept
        for i in sel:                       # the base plate (D41 addendum): role, order kept
            if i == k:
                src[i]["role"] = "base"
            else:
                src[i].pop("role", None)
        inp["sources"] = [src[i] for i in sel]
    off = inp.get("offline")
    if shot.offline_offset is not None:
        if not off:
            raise ConfigError(f"{shot.where}: offline_offset is set but the job file has no "
                              "inputs.offline")
        off["offset"] = shot.offline_offset
    elif off and shot.head is not None and off.get("offset") is None:
        off["offset"] = shot.head          # offline starts at the first picture frame after the head handle
    return job
