"""Read the slate once per file (shared by all slate checks): pick frames, decode them by
seeking (after the main pass, like the waiver fingerprints), OCR, pair.

Frames: the `slate` segment of head_layout (D7), the 2nd and the 2nd-to-last frame of the
segment (one frame if the segment has one frame). Profile param `split_tolerance_frames` N
(default 0 = strict): the real slate/black split may be up to N frames EARLIER than the spec's
(e.g. spec slate 120 + black 48, file 119 + 49; only the program start matters), so the last
frame read moves N frames earlier (never before the first one).
Decode for OCR: `ffmpeg -ss (f-0.5)/fps -i FILE -map 0:S -frames:v 1 -pix_fmt gray OUT.png` -
the half-frame-early accurate seek that src/cmr/CLAUDE.md verified to return frame f (waiver
fingerprints); PNG output by extension as in the spike (make_media.sh, ffmpeg 5.1.10). 8-bit
gray, not ffmpeg's default for 10-bit sources (rgb48be, 16-bit PNG): on real DNxHD 10-bit
slates tesseract 5.5.2 misread the first line of a 16-bit PNG ('AB002' -> 'mereley', conf 19)
and read it right from the 8-bit gray PNG of the same frame (`ffmpeg -h encoder=png` lists
gray; 2026-10-26, 4 spots).
EXR sequences (D27 addendum): the slate frame's file is decoded and converted from the final's
working space to a display-referred 8-bit gray PNG (display.py); no seeking.
Template `ignore_regions` are painted black in the OCR image (pixel_boxes; movie: ffmpeg
`drawbox ... t=fill`), and words centred in them or in the `countdown` box are dropped.
Re-read (D27 addendum 2, reread_fields): fields the template marks (`reread`; default id,
integer and expect_regex fields) are OCR'd a second time from their value box in the same
OCR image: cropped with a margin, scaled so the text is `reread_height` px high, one line
(`--psm 7`) with the field's character whitelist. The re-read is USED whenever it read text,
unless it is below `min_confidence` while the page read is not (the other read is kept in
`FieldRead.alt` for the evidence; an empty or failed re-read keeps the page read). Picking the more confident of the two was measured and rejected: the page
read is often confidently wrong on condensed fonts (slate CLAUDE.md "Narrow zeros": 191/200
vs 199/200 exact). The page read at 4K doubles zeros in `_v00N`; the re-read at a normalised
height fixes it, while enlarging the text made reads WORSE.
"""
from __future__ import annotations

import logging
import math
import re
import statistics
import tempfile
import time
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

from cmr import log
from cmr.engine import Skip
from . import display, ocr
from .template import Template

_CACHE: dict = {}
_CACHE_MAX = 4
LOG = log.get("slate")


def slate_frames(timeline, split_tolerance: int = 0) -> list[int]:
    seg = timeline.segment("slate")
    if seg is None:
        raise Skip("head_layout has no slate segment (unslated variant?)")
    a, b = seg["start"], seg["end"]
    if timeline.file_frames is not None and b >= timeline.file_frames:
        raise Skip(f"slate segment {a}-{b} lies outside the file ({timeline.file_frames} frames)")
    if split_tolerance:
        b = max(a + min(2, b - a), b - split_tolerance)
    return [a] if a == b else sorted({a + 1, b - 1}) if b - a >= 2 else [a, b]


def pixel_boxes(regions: list[dict], width, height) -> list[tuple[int, int, int, int]]:
    """Template `ignore_regions` (fractions) as pixel boxes (x, y, w, h), rounded outward.
    These areas are painted black in the OCR image before tesseract runs (a picture thumbnail
    or a large bright graphic moves tesseract's global threshold: on the synthetic EXR slate
    the light-grey labels vanished next to a bright graphic band; reading words there is
    dropped too)."""
    if not regions or not width or not height:
        return []
    out = []
    for r in regions:
        x0, y0 = int(r.get("x0", 0) * width), int(r.get("y0", 0) * height)
        x1, y1 = math.ceil(r.get("x1", 1) * width), math.ceil(r.get("y1", 1) * height)
        if x1 > x0 and y1 > y0:
            out.append((x0, y0, min(width, x1) - x0, min(height, y1) - y0))
    return out


REREAD_PAD = 0.6            # crop margin around the value box, x the box height
REREAD_HEIGHT = 36          # default text height (px) of the re-read crop (measured: slate CLAUDE.md)


def reread_fields(img: Path, fields: dict, tpl: Template, binary: str, params: dict,
                  ffmpeg_bin: str, size: tuple[int, int], frame: int) -> None:
    """Re-read the template's reread fields of one frame (module doc) in place: the re-read
    becomes the field's read, the page read its `alt` (except an uncertain re-read against a
    confident page read). A failing re-read (ffmpeg/tesseract
    error, nothing read) keeps the page read (logged)."""
    if not params.get("reread", True):
        return
    target = params.get("reread_height", REREAD_HEIGHT)
    w_img, h_img = size
    for k, (name, fr) in enumerate(fields.items()):
        cs = tpl.reread_charset(name)
        if cs is None or fr.box is None:
            continue
        x0, y0, x1, y1 = fr.box
        pad = int(REREAD_PAD * (y1 - y0))
        cx0, cy0 = max(0, x0 - pad), max(0, y0 - pad)
        cx1, cy1 = min(w_img or x1 + pad, x1 + pad), min(h_img or y1 + pad, y1 + pad)
        scale = target / max(1, y1 - y0)
        out = img.with_name(f"{img.stem}_reread{k}_{re.sub(r'[^A-Za-z0-9]', '', name)}.png")
        try:
            ffmpeg(["-y", "-i", str(img), "-vf",
                    f"crop={cx1 - cx0}:{cy1 - cy0}:{cx0}:{cy0},"
                    f"scale=trunc(iw*{scale:.4f}/2)*2:-2:flags=lanczos",
                    "-pix_fmt", "gray", str(out)], ffmpeg_bin)
            words = ocr.run(str(out), binary, 7, params.get("lang", "eng"),
                            params.get("ocr_timeout", 60), whitelist=cs)
        except (RuntimeError, OSError, ocr.OCRUnavailable) as e:
            LOG.warning("frame %d %s: re-read failed, page read kept: %s", frame, name, e)
            continue
        if not words:
            LOG.info("frame %d %s: re-read found no text, page read kept", frame, name)
            continue
        text = " ".join(w.text for w in words)
        conf = min(w.conf for w in words)
        page = {"source": "page", "text": fr.text, "conf": fr.min_conf}
        thr = params.get("min_confidence", 60)
        if conf < thr <= (fr.min_conf if fr.min_conf is not None else -1):
            fr.alt = {"source": "reread", "text": text, "conf": conf}
            LOG.info("frame %d %s: re-read uncertain (conf %.0f < %s), confident page read kept",
                     frame, name, conf, thr)
            continue
        fr.text, fr.words, fr.source, fr.alt = text, [(w.text, w.conf) for w in words], "reread", page
        LOG.info("frame %d %s: re-read x%.2f conf %.0f (page %s); %s", frame, name, scale,
                 conf, page["conf"],
                 "same text" if text == page["text"] else
                 f"differs: page {log.redact('text', page['text'])} re-read {log.redact('text', text)}")


def seek_args(frame: int, fps: Fraction) -> list[str]:
    t = max(Fraction(0), (frame - Fraction(1, 2)) / fps)
    return ["-ss", f"{float(t):.6f}"]


def ffmpeg(args: list[str], ffmpeg_bin: str = "ffmpeg", timeout: int = 120) -> bytes:
    p = log.run(LOG, [ffmpeg_bin, "-hide_banner", "-nostdin", "-v", "error", *args],
                "ffmpeg slate seek", capture_output=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {p.stderr.decode(errors='replace').strip()[-300:]}")
    return p.stdout


@dataclass
class SlateRead:
    frames: list[int]
    reads: list[dict[str, ocr.FieldRead]] = field(default_factory=list)   # per frame
    words: list[list[ocr.Word]] = field(default_factory=list)            # per frame, all

    def best(self, name: str) -> ocr.FieldRead | None:
        """The read of a field to compare: the frame with the higher minimum confidence."""
        rs = [r[name] for r in self.reads if name in r]
        if not rs:
            return None
        return max(rs, key=lambda r: (r.min_conf if r.min_conf is not None else 101))


def _log_read(frame: int, words: list, fields: dict, tpl: Template, thr: float) -> None:
    """Per frame: word count and confidences, labels found/missing (INFO); per field the text
    (redacted in default mode), its length and confidence (DEBUG); uncertain reads (WARN)."""
    confs = [w.conf for w in words]
    LOG.info("frame %d: %d word(s), conf mean %.0f min %.0f; %d/%d label(s) found, missing %s",
             frame, len(words), statistics.mean(confs) if confs else -1, min(confs, default=-1),
             len(fields), len(tpl.fields), sorted(set(tpl.fields) - set(fields)))
    for name, r in fields.items():
        if LOG.isEnabledFor(logging.DEBUG):
            LOG.debug("frame %d %s (line %s): %s len %d, %d word(s), min conf %s", frame, name, r.line,
                      log.redact("text", r.text), len(r.text), len(r.words), r.min_conf)
        if r.uncertain(thr):
            LOG.warning("frame %d %s: uncertain read (min conf %s < %s), %s", frame, name,
                        r.min_conf, thr, log.redact("text", r.text))


def read(ctx, tpl: Template, params: dict) -> SlateRead:
    """OCR the slate frames of ctx's file (cached per file + settings). Raises Skip (no slate
    segment), ocr.OCRUnavailable (no tesseract) or RuntimeError (decode/OCR failure)."""
    frames = slate_frames(ctx.timeline, params.get("split_tolerance_frames", 0))
    binary = ocr.resolve_bin(ocr.tesseract_bin(params))
    seq = ctx.media.sequence if ctx.media.kind == "sequence" else None
    if seq is not None:     # the slate frame's own file (the media path is a pattern)
        n = seq.first + frames[0]
        if n not in seq.names:
            raise RuntimeError(f"slate frame {n} is missing from the sequence")
        path = seq.path(n)
    else:
        path = Path(ctx.media.path)
    st = path.stat()
    v = ctx.media.video[0]
    ws = display.working_space(ctx.spec)[0] if seq is not None else None
    key = (str(path.resolve()), st.st_size, st.st_mtime_ns, tuple(frames), binary,
           params.get("psm", 3), params.get("lang", "eng"), tpl.path, tpl.layout, repr(tpl.countdown),
           repr(tpl.ignore_regions), repr(sorted(tpl.alias.items())), ws,
           params.get("reread", True), params.get("reread_height", REREAD_HEIGHT),
           repr(sorted((n, tpl.reread_charset(n)) for n in tpl.fields)))
    if key in _CACHE:
        LOG.debug("slate read from cache (%s)", ctx.check_id)
        return _CACHE[key]
    out = SlateRead(frames)
    LOG.info("slate OCR: frames %s, template %s (%d fields), %s", frames, log.redact("path", tpl.path),
             len(tpl.fields), log.redact("tool", binary))
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="cmr_slate_") as tmp:
        for f in frames:
            img = Path(tmp).resolve() / f"slate_{f}.png"   # macOS: /tmp -> /private/tmp (leptonica rewrites /tmp paths)
            boxes = pixel_boxes(tpl.ignore_regions, v.get("width"), v.get("height"))
            if seq is not None:
                info = display.slate_png(ctx, f, img, lambda a: ffmpeg(a, ctx.ffmpeg_bin or "ffmpeg"),
                                         boxes)
                LOG.info("slate frame %d (number %d) converted from %s (%s) to display gray",
                         f, info["number"], info["space"], info["space_from"])
            else:
                vf = ["-vf", ",".join(f"drawbox=x={x}:y={y}:w={w}:h={h}:color=black:t=fill"
                                      for x, y, w, h in boxes)] if boxes else []
                ffmpeg([*seek_args(f, ctx.timeline.fps), "-i", str(path), "-map", f"0:{v['index']}",
                        "-frames:v", "1", *vf, "-pix_fmt", "gray", str(img)])
            words = ocr.run(str(img), binary, params.get("psm", 3), params.get("lang", "eng"),
                            params.get("ocr_timeout", 60))
            for box in [tpl.countdown, *tpl.ignore_regions]:
                words = ocr.drop_region(words, box, v.get("width"), v.get("height"))
            out.words.append(words)
            out.reads.append(ocr.pair(words, tpl))
            reread_fields(img, out.reads[-1], tpl, binary, params, ctx.ffmpeg_bin or "ffmpeg",
                          (v.get("width"), v.get("height")), f)
            _log_read(f, words, out.reads[-1], tpl, params.get("min_confidence", 60))
    LOG.info("phase slate OCR: %.3f s", time.monotonic() - t0)
    if len(_CACHE) >= _CACHE_MAX:
        _CACHE.pop(next(iter(_CACHE)))
    _CACHE[key] = out
    return out
