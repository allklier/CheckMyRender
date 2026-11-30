"""Protected read-only roots (D40).

Some inputs live on synced storage (e.g. a LucidLink mount) where a write or delete propagates
to another company. Such folders are configured per INSTALL as protected roots; the launcher
(installer/install.sh) then runs cmr inside bubblewrap with every root bind-mounted read-only,
so the kernel refuses any write there (EROFS), from cmr and from every child (ffmpeg, ...).

This module is the Python half (defence in depth):
- `configured_roots()`: the install's `protect.conf` (one absolute path per line, `#`
  comments; next to the env, found from `sys.prefix`, so a direct `env/bin/python -m cmr`
  sees it too) plus `CMR_PROTECT` (colon-separated, ADDS roots, never removes configured ones).
- `status()` / `refusal()`: every configured root that exists must be read-only here
  (`os.statvfs` ST_RDONLY, and on Linux every mount at or below it in /proc/self/mountinfo
  must be `ro`), else cmr refuses to run (exit 3). A root that does not exist (mount offline)
  is no error: it is logged and shown by `cmr doctor`.
- `guard_output()`: a path cmr would write (report folder, waiver file, red-matte folder, log
  file, support bundle) inside a protected root is a config error before any work.
`CMR_DEV_ALLOW_UNSANDBOXED=1` turns the refusal into a warning: for tests only, never set it on
a production machine.
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

from .config import ConfigError

CONF_NAME = "protect.conf"            # in the install prefix (= launcher folder), next to env/
PREFIX_MARK = ".cmr-install-prefix"   # the installer's marker of its prefix
ENV_ADD = "CMR_PROTECT"               # extra roots, colon-separated (tests, ad-hoc)
ENV_SANDBOX = "CMR_SANDBOX"           # set by the launcher: "bwrap" when it started cmr inside
ENV_DEV_OVERRIDE = "CMR_DEV_ALLOW_UNSANDBOXED"   # tests only: warn instead of refusing


class ProtectError(ConfigError):
    """A protected root is writable here, or a write target lies inside one (exit 3)."""


@dataclass
class Root:
    given: str      # as configured (absolute, normalised)
    real: str       # realpath of it (a symlink such as /Volumes/x -> /media/x points into the mount)
    source: str     # "install" | "env"

    @property
    def exists(self) -> bool:
        return os.path.isdir(self.real)

    def paths(self) -> tuple[str, ...]:
        return (self.given,) if self.given == self.real else (self.given, self.real)


def conf_path(prefix: str | None = None) -> Path | None:
    """protect.conf of the install this Python belongs to (<prefix>/env is sys.prefix), or None
    when this is not an installed cmr (development checkout)."""
    base = Path(prefix or sys.prefix).parent
    return base / CONF_NAME if (base / PREFIX_MARK).is_file() else None


def read_conf(path: Path) -> list[str]:
    """Absolute paths, one per line; blank lines and `#` comments ignored. A relative path is a
    ProtectError (fail closed: never guess what was meant)."""
    out = []
    for n, line in enumerate(path.read_text().splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if not s.startswith("/"):
            raise ProtectError(f"{path} line {n}: protected root {s!r} is not an absolute path")
        out.append(s)
    return out


def configured_roots(conf: Path | None = None, env: dict | None = None) -> list[Root]:
    """Roots from protect.conf (default: this install's, see conf_path) plus $CMR_PROTECT."""
    env = os.environ if env is None else env
    conf = conf if conf is not None else conf_path()
    given = [(p, "install") for p in (read_conf(conf) if conf and conf.is_file() else [])]
    for p in (env.get(ENV_ADD) or "").split(":"):
        if p.strip():
            if not p.startswith("/"):
                raise ProtectError(f"{ENV_ADD}: protected root {p!r} is not an absolute path")
            given.append((p, "env"))
    out, seen = [], set()
    for p, src in given:
        g = os.path.normpath(p)
        if g not in seen:
            seen.add(g)
            out.append(Root(g, os.path.realpath(g), src))
    return out


def _unescape(s: str) -> str:
    """mountinfo escapes space, tab, newline and backslash as \\ooo."""
    out, i = [], 0
    while i < len(s):
        oct3 = s[i + 1:i + 4]
        if s[i] == "\\" and len(oct3) == 3 and oct3.isdigit():
            out.append(chr(int(oct3, 8)))
            i += 4
        else:
            out.append(s[i])
            i += 1
    return "".join(out)


def mounts(mountinfo: str | None = None) -> list[tuple[str, bool]]:
    """(mount point, read-only) of every mount this process sees (Linux /proc/self/mountinfo:
    field 5 = mount point, field 6 = per-mount options). [] where there is no mountinfo."""
    if mountinfo is None:
        try:
            mountinfo = Path("/proc/self/mountinfo").read_text()
        except OSError:
            return []
    out = []
    for line in mountinfo.splitlines():
        f = line.split(" ")
        if len(f) > 5:
            out.append((_unescape(f[4]), "ro" in f[5].split(",")))
    return out


def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def writable_mounts(root: Root, mountinfo: str | None = None) -> list[str]:
    """Mount points at or below the root that are NOT read-only (e.g. a FUSE mount that
    appeared after the sandbox started: such mounts propagate into it writable). mountinfo
    also lists mounts that are hidden under another one at the same path (bubblewrap's
    `--dev-bind / /` copy of a mount under the read-only bind on top of it), so each mount
    point is judged by os.statvfs of its PATH, which sees the mount on top."""
    out = []
    for mp in dict.fromkeys(mp for mp, ro in mounts(mountinfo) if not ro and _inside(mp, root.real)):
        try:
            if not os.statvfs(mp).f_flag & os.ST_RDONLY:
                out.append(mp)
        except OSError:      # gone, or only under a hidden mount: nothing visible to write
            pass
    return out


def status(roots: list[Root], mountinfo: str | None = None) -> dict:
    """{roots: [{given, real, source, exists, read_only, writable_mounts}], sandbox (launcher's
    $CMR_SANDBOX or None), problems: [messages]}. A problem = an existing root that is writable."""
    rows, problems = [], []
    for r in roots:
        row = {"given": r.given, "real": r.real, "source": r.source, "exists": r.exists,
               "read_only": None, "writable_mounts": []}
        if r.exists:
            try:
                row["read_only"] = bool(os.statvfs(r.real).f_flag & os.ST_RDONLY)
            except OSError as e:
                row["read_only"] = False
                problems.append(f"protected root {r.given}: cannot stat ({e})")
            row["writable_mounts"] = writable_mounts(r, mountinfo)
            if not row["read_only"]:
                problems.append(f"protected root {r.given} is WRITABLE in this process")
            elif row["writable_mounts"]:
                problems.append(f"protected root {r.given}: writable mount(s) below it: "
                                + ", ".join(row["writable_mounts"]))
        rows.append(row)
    return {"roots": rows, "sandbox": os.environ.get(ENV_SANDBOX) or None, "problems": problems}


def refusal(st: dict) -> str | None:
    """The message cmr refuses with, or None (no problem, or the developer override is set)."""
    if not st["problems"]:
        return None
    msg = ("refusing to run: protected (read-only) roots are configured but are not read-only "
           "here (" + "; ".join(st["problems"]) + "). Start cmr with its launcher (bin/cmr), which "
           "runs it inside the bubblewrap sandbox; never with the environment's python directly.")
    if os.environ.get(ENV_DEV_OVERRIDE) == "1":
        return None
    return msg


def guard_output(path, what: str, roots: list[Root]) -> None:
    """ProtectError when `path` (as given, absolute, or resolved: a symlink into a root counts)
    lies inside a protected root."""
    if path is None or not roots:
        return
    cands = {os.path.abspath(os.path.expanduser(str(path))), os.path.realpath(os.path.expanduser(str(path)))}
    for r in roots:
        for c in cands:
            for rp in r.paths():
                if _inside(c, rp):
                    raise ProtectError(
                        f"{what} {path} is inside the protected (read-only) root {r.given}: cmr "
                        f"never writes there; choose a folder outside it")
