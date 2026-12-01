"""`cmr job init SHOT_ROOT`: draft a job file with `{shot}` placeholders and a one-row shot list
from what a shot folder holds. READ ONLY on SHOT_ROOT (directory listings and EXR headers, no
pixels); writes only job.yaml + shots.csv into --job-dir, never inside a protected root (D40)
and never over existing files.

It reports, it does not decide: the render (version folders), offline, matte and source plate
candidates are found by folder structure and names; every judgement the user must make is a
comment in the draft and a line in the printed summary. In particular the picture frame count
is NOT written into the shot list (the expected count must come from the user / production,
never from the render it is meant to check): the measured counts go into the `notes` cell.
"""
from __future__ import annotations

import csv
import io
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import exr, protect
from .config import JOB_FILE, ConfigError
from .shots import SHOT_NAME
from .sequence import IMAGE_EXTS

MOVIE_EXTS = (".mov", ".mp4", ".mxf", ".m4v")
SHOTS_FILE = "shots.csv"
_NUMBERED = re.compile(r"^(.*?)(\d+)(\.[A-Za-z0-9]+)$")      # as sequence._NUMBERED
_VERSION_DIR = re.compile(r"^(?P<base>.*?[_.-]?)[vV](?P<ver>\d+)$")
OFFLINE_WORDS = ("ref", "offline", "editorial", "edit", "cut")
MATTE_WORDS = ("matte",)
SOURCE_WORDS = ("plate", "source", "src", "scan")
COLOUR_WORDS = ("chroma", "colo", "aces", "gamut", "space", "transfer")


@dataclass
class Seq:
    folder: Path
    prefix: str
    suffix: str
    numbers: list[int] = field(default_factory=list)
    names: dict = field(default_factory=dict)     # number -> file name
    header: dict | None = None

    @property
    def display(self) -> str:
        first = self.names[self.numbers[0]]
        return f"{self.prefix}{'#' * (len(first) - len(self.prefix) - len(self.suffix))}{self.suffix}"

    @property
    def path(self) -> Path:
        return self.folder / self.display

    def span(self) -> str:
        n = self.numbers
        gaps = (n[-1] - n[0] + 1) - len(n)
        return f"{len(n)} frames {n[0]}-{n[-1]}" + (f", {gaps} missing" if gaps else "")


def scan(root: Path, depth: int) -> tuple[list[Seq], list[Path]]:
    """Image sequences and movies below root (no symlinked folders, no dot entries)."""
    seqs: dict[tuple, Seq] = {}
    movies: list[Path] = []
    root_depth = len(root.parts)
    for d, dirs, files in os.walk(root):
        dp = Path(d)
        dirs[:] = sorted(x for x in dirs if not x.startswith(".")) if len(dp.parts) - root_depth < depth else []
        for f in sorted(files):
            if f.startswith("."):
                continue
            ext = Path(f).suffix.lower()
            if ext in MOVIE_EXTS:
                movies.append(dp / f)
                continue
            m = _NUMBERED.match(f)
            if m and m.group(3).lower() in IMAGE_EXTS:
                q = seqs.setdefault((dp, m.group(1), m.group(3)), Seq(dp, m.group(1), m.group(3)))
                q.names.setdefault(int(m.group(2)), f)
    out = []
    for s in seqs.values():
        s.numbers = sorted(s.names)
        if s.suffix.lower() == ".exr":
            try:
                s.header = exr.read_header(s.folder / s.names[s.numbers[0]])
            except (OSError, exr.EXRError):
                s.header = None
        out.append(s)
    return sorted(out, key=lambda s: str(s.path)), sorted(movies)


def _hdr(s: Seq) -> str:
    h = s.header
    if not h:
        return "header unreadable" if s.suffix.lower() == ".exr" else ""
    ch = ",".join(c["name"] for c in h["channels"])
    out = f"{h['width']}x{h['height']} {'/'.join(h['pixel_types'])} channels {ch}"
    if h.get("fps"):
        out += f", {h['fps']} fps"
    if h.get("timecode"):
        out += f", TC {h['timecode']}"
    return out


def _colour_hints(s: Seq) -> list[str]:
    attrs = (s.header or {}).get("attributes") or {}
    out = []
    for k, v in attrs.items():
        if any(w in k.lower() for w in COLOUR_WORDS) and k != "channels":
            txt = v if isinstance(v, str) else repr(v)
            out.append(f"{k} = {txt[:80]}")
    return out


def _words(p: Path, root: Path, words) -> bool:
    rel = str(p.relative_to(root)).lower()
    return any(re.search(rf"(^|[^a-z]){w}", rel) for w in words)


def classify(root: Path, seqs: list[Seq], movies: list[Path], shot: str) -> dict:
    """{renders: {parent: [(version, folder, seq)]}, render_parent, newest, offline [Seq|Path],
    mattes, sources, other}."""
    groups: dict[Path, list] = {}
    in_version = set()
    for s in seqs:
        m = _VERSION_DIR.match(s.folder.name)
        if m and s.suffix.lower() == ".exr" and sum(1 for x in seqs if x.folder == s.folder) == 1:
            groups.setdefault(s.folder.parent, []).append((int(m.group("ver")), s.folder, s))
            in_version.add(id(s))
    parent = max(groups, key=lambda p: (any(shot in str(f) for _, f, _ in groups[p]),
                                        len(groups[p]), str(p)), default=None)
    newest = max(groups[parent], key=lambda x: x[0]) if parent else None
    rest = [s for s in seqs if not (parent and id(s) in in_version and s.folder.parent == parent)]
    offline = [s for s in rest if s.suffix.lower() != ".exr"] + list(movies)
    offline.sort(key=lambda x: (not _words(x.path if isinstance(x, Seq) else x, root, OFFLINE_WORDS),
                                not isinstance(x, Seq), str(x.path if isinstance(x, Seq) else x)))
    exrs = [s for s in rest if s.suffix.lower() == ".exr"]
    mattes = [s for s in exrs if _words(s.path, root, MATTE_WORDS)]
    sources = [s for s in exrs if s not in mattes and _words(s.path, root, SOURCE_WORDS)]
    other = [s for s in exrs if s not in mattes and s not in sources]
    return {"renders": groups, "render_parent": parent, "newest": newest, "offline": offline,
            "mattes": mattes, "sources": sources, "other": other}


def _ph(p, shot: str) -> str:
    """A path for the draft: absolute, the shot name replaced by {shot}."""
    return os.path.abspath(str(p)).replace(shot, "{shot}")


def _q(v: str) -> str:
    return "'" + v.replace("'", "''") + "'"


def draft(root: Path, shot: str, c: dict) -> tuple[str, str, list[str]]:
    """(job.yaml text, shots.csv text, summary lines)."""
    L, S, notes = [], [], []
    L += ["# =====================================================================================",
          f"# DRAFT job file written by `cmr job init` from {os.path.abspath(root)}",
          "# One job file per production; per shot a row in shots.csv. CONFIRM every `CHECK:` line",
          "# with the user, then delete this header. Templates: templates/comp_job/ (spec, profile,",
          "# slate template) and its SETUP_PLAYBOOK.md.",
          "# =====================================================================================",
          "job_version: 1",
          "spec: spec_comp_exr.yaml           # CHECK: copy from templates/comp_job and edit",
          "profile: profile_comp_qc.yaml      # CHECK: copy from templates/comp_job",
          f"shots: {SHOTS_FILE}",
          "waivers: waivers/{shot}.yaml      # one waiver file per shot (findings are per picture)",
          "output: reports/{shot}",
          "",
          "job:",
          "  id: CHANGE_ME                    # CHECK: short production id (letters, digits, _ . -)",
          "  # project: ...                   # CHECK: what the slate PROJECT must say",
          "",
          "slate:",
          "  template: slates/comp_slate.yaml  # CHECK: copy from templates/comp_job/slates and fit",
          ""]
    newest = c["newest"]
    if newest:
        ver, folder, seq = newest
        m = _VERSION_DIR.match(folder.name)
        pattern = (m.group("base") + "v*").replace(shot, "{shot}")
        others = sorted(v for v, _, _ in c["renders"][c["render_parent"]])
        L += ["# The render: one version folder per published version; the newest is checked.",
              f"# Found {len(others)} version folder(s) in {os.path.abspath(c['render_parent'])}: "
              f"versions {', '.join(map(str, others))}; newest {folder.name}: {seq.display}",
              f"#   {seq.span()}; {_hdr(seq)}",
              "# CHECK: is the first frame a slate? Then picture frames = files - 1. The expected",
              "#   count goes into shots.csv `frames` (from the production, not from this render).",
              "# The spec needs job.folder_regex with a `version` group, e.g. "
              + _q(r"^.+_v(?P<version>\d+)$") + ",",
              "#   and job.filename_regex for the frame names, e.g. "
              + _q(r"^.+_v(?P<version>\d+)\.#+\.exr$") + ".",
              "input:",
              f"  folder: {_q(_ph(c['render_parent'], shot))}",
              f"  pattern: {_q(pattern)}",
              "  kind: sequence",
              "  pick: latest",
              ""]
        S.append(f"render: {os.path.abspath(c['render_parent'])}: {len(others)} version folder(s), "
                 f"newest {folder.name} ({seq.span()}; {_hdr(seq)})")
        hints = _colour_hints(seq)
        if hints:
            L += ["# Colour-related header attributes of the newest render (hints only; the colour"
                  "# space is the user's answer, spec video.working_space):"]
            L += [f"#   {h}" for h in hints]
            L.append("")
        notes.append(f"newest {folder.name}: {seq.span()}; first frame a slate? then "
                     f"{len(seq.numbers) - 1} picture frames: CONFIRM")
    else:
        L += ["# CHECK: no version folders (NAME_v001, NAME_v002, ... each holding one EXR sequence)",
              "# were found: set `input:` by hand (folder + pattern, kind: sequence, pick: latest).",
              "# input:", "#   folder: /path/to/renders", "#   pattern: '{shot}_v*'",
              "#   kind: sequence", "#   pick: latest", ""]
        S.append("render: NO version folders found: set `input:` by hand")
    L += ["inputs:"]
    head = len(L) - 1
    any_input = False
    off = c["offline"]
    if off:
        first = off[0]
        L += ["  # Offline (editorial reference) candidates, best guess first (CHECK which one):"]
        for o in off:
            desc = f"{o.span()}" if isinstance(o, Seq) else "movie"
            L.append(f"  #   {_ph(o.path if isinstance(o, Seq) else o, shot)}  ({desc})")
        p = first.path if isinstance(first, Seq) else first
        L += ["  offline:",
              f"    file: {_q(_ph(p, shot))}",
              "    colour: rec709                 # CHECK: what its values mean (rec709 = display)",
              "    # offset: 8                     # CHECK: render frame = offline frame + offset; the",
              "    #                               #   shot list's head handle is used when not set here",
              "    # matte: {aspect: 2.39}         # CHECK: letterbox of the offline, or none"]
        any_input = True
        S.append(f"offline: {len(off)} candidate(s); drafted {p}"
                 + (f" ({first.span()})" if isinstance(first, Seq) else " (movie)"))
    else:
        S.append("offline: none found")
    if c["mattes"]:
        L += ["  # Comp matte candidates (EXR). CHECK: use only the mattes the user names; the",
              "  # channel (A, or R when the matte is in RGB) and the offset (render frame = matte",
              "  # frame + offset; cmr measures it: inputs.matte_offset) must be confirmed.",
              "  # A shot without a matte: `none` in its shots.csv `mattes` cell.",
              "  # mattes:"]
        for s in c["mattes"]:
            names = [x["name"] for x in (s.header or {}).get("channels", [])]
            ch = "A" if "A" in names or not names else "R"
            L.append(f"  #   - {{folder: {_q(_ph(s.folder, shot))}, pattern: {_q(s.display.replace(shot, '{shot}'))}, "
                     f"channel: {ch}, offset: 0}}   # {s.span()}; {_hdr(s)}")
        S.append(f"mattes: {len(c['mattes'])} candidate(s) (commented out: confirm which)")
    else:
        S.append("mattes: none found")
    if c["sources"]:
        L += ["  # Source plate candidates (EXR). CHECK: which plates the comp used, their colour",
              "  # space and offset (render frame = plate frame + offset). A shot that uses only",
              "  # some plates: its shots.csv `sources` cell (e.g. E01 or E01;E02).",
              "  # sources:"]
        for s in c["sources"]:
            L.append(f"  #   - {{file: {_q(_ph(s.path, shot))}, offset: 0}}   # {s.span()}; {_hdr(s)}")
        S.append(f"sources: {len(c['sources'])} candidate(s) (commented out: confirm which)")
    if c["other"]:
        L += ["  # Other EXR sequences found (not classified):"]
        L += [f"  #   {_ph(s.path, shot)}  ({s.span()}; {_hdr(s)})" for s in c["other"]]
        S.append(f"other EXR sequences: {len(c['other'])} (listed in the draft)")
    if not any_input:      # only commented candidates: the block itself stays commented
        L[head] = "# inputs:"
    note = "; ".join(notes) or "no render found"
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    # mattes/sources per shot: blank = the job file's lists, `none` = no mattes, sources =
    # `;`-separated plate numbers or file-name texts (cmr.shots)
    w.writerow(["shot", "frames", "handles", "type", "mattes", "sources", "notes"])
    w.writerow([shot, "", "", "", "", "", f"cmr job init: {note}; frames/handles/type to confirm"
                "; mattes (none = no matte) and sources (e.g. E01;E02) only when this shot "
                "differs from the job file"])
    return "\n".join(L) + "\n", buf.getvalue(), S


def run(shot_root: str, job_dir: str, shot: str | None, depth: int, roots) -> int:
    root = Path(shot_root)
    if not root.is_dir():
        raise ConfigError(f"shot folder {shot_root} not found")
    shot = shot or Path(os.path.abspath(root)).name
    if not SHOT_NAME.fullmatch(shot):
        raise ConfigError(f"shot name {shot!r}: letters, digits, `_`, `-`, `.` only (use --shot NAME)")
    out = Path(job_dir)
    targets = [out / JOB_FILE, out / SHOTS_FILE]
    for t in targets:
        protect.guard_output(str(t), "the draft job file" if t.name == JOB_FILE else "the draft shot list", roots)
    exist = [str(t) for t in targets if t.exists()]
    if exist:
        raise ConfigError(f"{', '.join(exist)} already exist(s): not overwritten; choose another "
                          "--job-dir (or move them away)")
    seqs, movies = scan(root, depth)
    c = classify(root, seqs, movies, shot)
    job_text, csv_text, summary = draft(root, shot, c)
    out.mkdir(parents=True, exist_ok=True)
    targets[0].write_text(job_text)
    targets[1].write_text(csv_text)
    print(f"JOB INIT shot {shot} from {os.path.abspath(root)} (read only: {len(seqs)} image "
          f"sequence(s), {len(movies)} movie(s))")
    for line in summary:
        print(f"  {line}")
    print(f"wrote {targets[0]} and {targets[1]} (drafts: confirm every `CHECK:` line; fill in "
          "`frames` per shot from the production, then `cmr shots list`)")
    return 0
