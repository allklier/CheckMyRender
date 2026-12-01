"""Comparison rules for OCR'd slate values (spike: docs/slate-ocr-spike.md).

- Every type: case-folded, runs of whitespace collapsed, ends stripped.
- title: separators `_`, space and `-` are one class (tesseract turns `_` into a space on
  compressed frames), then the confusable classes.
- id: spaces removed, then the confusable classes.
- duration: leading `:` and spaces dropped (`:60` is often read `60`), then normalised to
  seconds when it parses (`:15`, `15`, `15s`, `15 sec`, `1:00` -> `60`); `760` for `:60`
  comes with a low confidence and is handled as an uncertain read by the caller.
- date: digit groups, one-digit groups zero-padded (`5/7/2020` = `05/07/2020`), then digits only.
- text / audio: case and spacing only (no confusable classes).
- integer: the integer values of the digit groups, in order (`8` = `008` = `v008`; `8/8` =
  `08 / 08`; HANDLES, VERSION, FRAME RANGE); a read equal only after the confusable classes
  (`B` for 8, `O` for 0) is `confusable`.
- regex (template `expect_regex`, `compare_regex`): the read must fullmatch the pattern after
  collapsing whitespace and turning runs of `_`, space and `-` into `_` (tesseract reads `_` as
  a space on compressed frames), case-insensitive.
Confusable classes (same glyph in slate fonts, no OCR can tell them apart): {0,O}, {1,I,l,|},
{5,S}, {2,Z}, {8,B}. A value equal only under the classes is `confusable` (reported INFO with
the positions), never a mismatch.
Narrow zeros (D27 addendum 2): a slate font whose zero is narrower than the letter O makes
tesseract read a zero as `O` and often DOUBLE it (`DWA_0O67_O60` for DWA_067_060, `vOO05` for
v005). In id/title/integer/regex comparisons a run of zeros and O's that holds at least one
LETTER O (`0O`, `OO`, `O`) may stand for 1..len(run) zeros (`zero_variants`); a match that
needs this is `confusable` too. A run of digit zeros only is exact (`100` never equals `10`),
so a confident other number stays a mismatch.
"""
from __future__ import annotations

import datetime
import re
from dataclasses import dataclass, field

TYPES = ("text", "title", "id", "duration", "date", "audio", "integer")
_CLASS = {"0": "0", "O": "0", "o": "0", "1": "1", "I": "1", "l": "1", "|": "1", "i": "1",
          "5": "5", "S": "5", "s": "5", "2": "2", "Z": "2", "z": "2", "8": "8", "B": "8"}
_CONFUSABLE_TYPES = ("title", "id")


def canon(s: str, ftype: str = "text") -> str:
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    if ftype == "title":
        s = re.sub(r"[_\s-]+", " ", s).strip(" ")
    elif ftype == "id":
        s = re.sub(r"\s+", "", s)
    elif ftype == "duration":
        s = re.sub(r"\s+", "", s).lstrip(":")
        sec = seconds(s)
        s = s if sec is None else str(sec)
    elif ftype == "date":
        s = "".join(g.zfill(2) for g in re.findall(r"\d+", s))
    elif ftype == "integer":
        s = "/".join(str(int(g)) for g in re.findall(r"\d+", s))
    return s.casefold()


def seconds(text: str) -> int | None:
    """Duration text in seconds: `:60`, `60`, `60s`, `60 sec`, `1:00`; None if not a duration."""
    s = re.sub(r"\s+", "", str(text or "")).lstrip(":").casefold()
    m = re.fullmatch(r"(?:(\d+):)?(\d{1,3})(?:s|sec|secs)?\.?", s)
    if not m:
        return None
    return int(m.group(1) or 0) * 60 + int(m.group(2))


def _classes(s: str) -> str:
    return "".join(_CLASS.get(c, c) for c in s)


# Slate date formats: name -> pattern. YYYY/YY/MM/DD = exactly that many digits, M/D = 1 or 2
# digits (M/D/YYYY: `5/7/2020` and `05/07/2020`); everything else is literal.
DATE_FORMATS = ("YYYYMMDD", "YYYY-MM-DD", "YYYY_MM_DD", "MM/DD/YYYY", "M/D/YYYY", "DD.MM.YYYY",
                "MM/DD/YY", "M/D/YY")
_DATE_TOKENS = {"YYYY": (r"(?P<y>\d{4})", 4), "YY": (r"(?P<y>\d{2})", 2), "MM": (r"(?P<m>\d{2})", 0),
                "DD": (r"(?P<d>\d{2})", 0), "M": (r"(?P<m>\d{1,2})", 0), "D": (r"(?P<d>\d{1,2})", 0)}


def parse_date(text: str, fmt: str) -> datetime.date | None:
    """Date in one of DATE_FORMATS (whitespace ignored; an `_` separator may be missing or read
    as `.`/`-`, as tesseract does: `2026 11 30` = 2026_11_30), None if it does not parse."""
    rx, ylen = "", 4
    for tok in re.findall(r"YYYY|YY|MM|DD|M|D|.", fmt):
        if tok in _DATE_TOKENS:
            rx += _DATE_TOKENS[tok][0]
            ylen = _DATE_TOKENS[tok][1] or ylen
        elif tok == "_":
            rx += "[_.-]?"      # tesseract reads `_` as a space (dropped above) or as `.`/`-`
        else:
            rx += re.escape(tok)
    m = re.fullmatch(rx, re.sub(r"\s+", "", str(text or "")))
    if not m:
        return None
    y = int(m["y"]) + (2000 if ylen == 2 else 0)
    try:
        return datetime.date(y, int(m["m"]), int(m["d"]))
    except ValueError:
        return None


@dataclass
class Result:
    status: str                      # match | confusable | mismatch
    positions: list[int] = field(default_factory=list)   # 1-based, in the read value

    @property
    def ok(self) -> bool:
        return self.status != "mismatch"


_ZRUN = re.compile(r"[0Oo]+")
MAX_ZERO_VARIANTS = 64


def zero_variants(read: str) -> list[str]:
    """The read with each run of `0`/`O`/`o` that holds a LETTER O kept as read or replaced by
    1..len(run) zeros (all combinations, capped at MAX_ZERO_VARIANTS; the read itself is not
    included). `vOO05` -> v05, v005, v0005; `XYZ_100` -> [] (digit zeros only: nothing to
    vary); `v0O8_jo` -> the `o` of the suffix may stay a letter."""
    s = str(read or "")
    runs = [m for m in _ZRUN.finditer(s) if any(c in "Oo" for c in m.group())]
    out = [""]
    pos = 0
    for m in runs:
        opts = [m.group()] + ["0" * k for k in range(1, len(m.group()) + 1)]
        out = [o + s[pos:m.start()] + z for o in out for z in opts][:MAX_ZERO_VARIANTS]
        pos = m.end()
    return [v for v in (o + s[pos:] for o in out) if v != s] if runs else []


def _positions(read: str) -> list[int]:
    """1-based positions of the letter O/o and other look-alike letters in the read."""
    return [i + 1 for i, c in enumerate(str(read or "")) if not c.isdigit()
            and _CLASS.get(c, c).isdigit()]


def compare(expected: str, read: str, ftype: str = "text") -> Result:
    a, b = canon(expected, ftype), canon(read, ftype)
    if a == b:
        return Result("match")
    res = _compare_classes(expected, read, ftype, a, b)
    if res.status == "mismatch" and ftype in _CONFUSABLE_TYPES + ("integer",):
        for v in zero_variants(read):       # narrow zeros read as O / doubled (module doc)
            if _compare_classes(expected, v, ftype, a, canon(v, ftype)).status != "mismatch":
                return Result("confusable", _positions(read))
    return res


def _compare_classes(expected: str, read: str, ftype: str, a: str, b: str) -> Result:
    if a == b:
        return Result("match")
    if ftype == "integer":
        # digits misread as look-alike letters (B for 8, O for 0, l for 1) drop out of the digit
        # groups: compare again with the classes applied to the read
        if a and a == canon(_classes(str(read or "")), ftype):
            return Result("confusable", [i + 1 for i, c in enumerate(str(read)) if not c.isdigit()
                                         and _CLASS.get(c, c).isdigit()])
        return Result("mismatch")
    if ftype in _CONFUSABLE_TYPES:
        # classes are applied before case folding, so `l` (=1) and `L` stay different
        ca = canon(_classes(re.sub(r"\s+", " ", str(expected or ""))), ftype)
        cb = canon(_classes(re.sub(r"\s+", " ", str(read or ""))), ftype)
        if ca == cb and len(a) == len(b):
            return Result("confusable", [i + 1 for i, (x, y) in enumerate(zip(a, b)) if x != y])
    return Result("mismatch")


def norm_regex_read(read: str) -> str:
    """The read as compare_regex sees it: whitespace collapsed, runs of `_`, space and `-`
    turned into one `_`."""
    return re.sub(r"[_\s-]+", "_", re.sub(r"\s+", " ", str(read or "")).strip())


def compare_regex(pattern: str, read: str) -> Result:
    """Template `expect_regex`: fullmatch of the normalised read, case-insensitive. The caller
    renders `{ns.key}` tokens into the pattern with their values escaped (re.escape) and
    normalised like the read (so `ABC_012` in a token also matches a read `ABC 012`). A read
    that matches only with letter-O runs taken as zeros (narrow zeros, `zero_variants`) is
    `confusable` (positions of the O's)."""
    if re.fullmatch(pattern, norm_regex_read(read), re.IGNORECASE):
        return Result("match")
    if any(re.fullmatch(pattern, norm_regex_read(v), re.IGNORECASE) for v in zero_variants(read)):
        return Result("confusable", [i + 1 for i, c in enumerate(str(read)) if c in "Oo"])
    return Result("mismatch")
