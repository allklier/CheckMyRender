"""Analysis tier (D39): checks that need decoded frames as numpy arrays and, optionally, the
job's extra inputs (D38). Optional: installed with `install.sh --with-analysis`; cmr's core
stays PyYAML + jsonschema + ffmpeg. Nothing here imports numpy, OpenImageIO or akcommon at
module import: they are imported when a check reads frames, and a check whose requirement is
missing is SKIPPED with a note naming what to install (never ERROR).

Contract (see src/cmr/CLAUDE.md "Analysis tier"):

    from cmr.analysis import AnalysisCheck
    from cmr.engine import register

    @register
    class Fringe(AnalysisCheck):
        id = "comp.dark_fringe"
        requires_modules = ("numpy",)      # top-level module names, checked with find_spec
        requires_inputs = ("mattes",)      # job inputs (D38): edit | offline | mattes
        qualities = ("fast", "high")

        def analyse(self, ctx, frames):    # after the ffmpeg pass, same `cmr check` run
            for i, rgb in frames.iter(step=frames.step(ctx)):   # file frame index, float32 [h, w, c]
                ...
            return [Candidate(...)]        # then evaluate(ctx, candidates) -> Findings as usual

Frame access (`FrameSource`): movie files through akcommon.editorial.decode (ffmpeg; float32
RGB 0..1, full range, the file's transfer curve: `encoding == "video_rgb"`); EXR sequences
through OpenImageIO (float32 as stored, normally scene-linear, never converted:
`encoding == "exr_float"`). Frame indices are FILE frame indices (D6: sequence frame number -
first number); a missing sequence frame is not in `available` and `read()` raises
FrameMissing.
"""
from __future__ import annotations

import contextlib
import importlib
import importlib.util
import threading
from collections import Counter, OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Iterator

from . import log
from .engine import Check, Skip
from .model import Candidate

LOG = log.get("analysis")
INSTALL_HINT = "install the analysis tier: install.sh --with-analysis"
# Python modules the tier is made of (cmr doctor lists them; module name -> what it is for)
TIER_MODULES = {"numpy": "arrays", "OpenImageIO": "EXR frames", "cv2": "OpenCV",
                "torch": "PyTorch", "akcommon": "movie frames, edit lists (akcommon)"}
FRAME_MODULES = {"file": ("numpy", "akcommon"), "sequence": ("numpy", "OpenImageIO")}
INPUT_NAMES = ("edit", "offline", "mattes", "sources")
# modules an input needs before a check can use it (edit lists: akcommon.editorial.editxml;
# matte and source sequences: OpenImageIO; the offline is a movie: akcommon.editorial.decode)
INPUT_MODULES = {"edit": ("akcommon",), "offline": ("numpy", "akcommon"),
                 "mattes": ("numpy", "OpenImageIO"), "sources": ("numpy", "OpenImageIO")}
FAST_FRAME_STEP = 5        # quality fast: every 5th frame (as blanking, D14)
STORE_BYTES = 1 << 30      # shared frame store (FrameStore): reduced-width EXR frames, LRU
READAHEAD_MAX_STEP = 8     # a read |step| <= this after the previous one = a sequential stream


class FrameMissing(LookupError):
    """read() of a frame the sequence does not have (a gap)."""


def missing_modules(names) -> list[str]:
    """Top-level module names that cannot be imported (importlib.util.find_spec: the module is
    located, not imported, so this is cheap even for torch)."""
    out = []
    for n in names:
        try:
            if importlib.util.find_spec(n) is None:
                out.append(n)
        except (ImportError, ValueError):
            out.append(n)
    return out


def tier_status() -> dict[str, str | None]:
    """{module: version or None (not installed)} for `cmr doctor` (imports each module)."""
    out = {}
    for n in TIER_MODULES:
        if missing_modules([n]):
            out[n] = None
            continue
        try:
            m = importlib.import_module(n)
            # OpenImageIO 2.5 has no __version__ (VERSION_STRING; 3.2 has both)
            out[n] = str(getattr(m, "__version__", "") or getattr(m, "VERSION_STRING", "")
                         or _dist_version(n) or "installed")
        except Exception as e:     # a broken install is "not available", with the reason
            out[n] = None
            LOG.warning("analysis module %s does not import: %s", n, e)
    return out


def _dist_version(module: str) -> str | None:
    from importlib import metadata
    try:
        return metadata.version(module)
    except metadata.PackageNotFoundError:
        return None


class AnalysisCheck(Check):
    """A check that reads decoded frames (and job inputs). Subclasses implement `analyse` and
    `evaluate`; `detect` and `taps` are provided. Applies to movie files and sequences."""
    media_kinds = ("file", "sequence")
    requires_modules: tuple[str, ...] = ("numpy",)
    requires_inputs: tuple[str, ...] = ()
    # engine.run_file runs analysis checks concurrently (threads); checks with the same group
    # run one after the other in profile order in one thread (checks that share module-level
    # state, e.g. offline.*: one prepared offline analysis). Default: the check's own id.
    concurrency_group: str | None = None

    @property
    def concurrency(self) -> str:
        return self.concurrency_group or self.id

    def requirements(self, ctx) -> None:
        """Skip (never ERROR) when a module or job input is missing."""
        mods = missing_modules(tuple(dict.fromkeys(
            self.requires_modules + FRAME_MODULES.get(ctx.media.kind, ()))))
        if mods:
            raise Skip(f"needs Python module(s) {', '.join(mods)} (not installed): {INSTALL_HINT}")
        inputs = ctx.inputs
        for name in self.requires_inputs:
            if inputs is None or not inputs.has(name):
                raise Skip(f"needs the job input `{name}` (job.yaml `inputs: {name}:`)")
            miss = missing_modules(INPUT_MODULES.get(name, ()))
            if miss:
                raise Skip(f"input `{name}` needs Python module(s) {', '.join(miss)} "
                           f"(not installed): {INSTALL_HINT}")

    def taps(self, ctx):
        self.requirements(ctx)    # Skip before the ffmpeg pass: no records, no analysis
        return []

    def detect(self, ctx, records):
        frames = open_frames(ctx)
        try:
            return self.analyse(ctx, frames)
        finally:
            frames.close()

    def analyse(self, ctx, frames: "FrameSource") -> list[Candidate]:
        raise NotImplementedError


def open_frames(ctx) -> "FrameSource":
    """The FrameSource of the file being checked (ctx.media)."""
    m = ctx.media
    if m.kind == "sequence":
        return ExrFrames(m.sequence)
    return MovieFrames(m.path, ctx.ffmpeg_bin, ctx.ffprobe_bin, ctx.timeline.file_frames)


# --- frame sources -----------------------------------------------------------------------
class FrameSource:
    """Decoded frames by FILE frame index. `count` = frames on the timeline (a sequence's
    first..last incl. gaps), `available` = indices that can be read, `width`/`height` =
    native size, `channels` = default channel names, `encoding` = "video_rgb" | "exr_float"."""
    kind = ""
    encoding = ""
    count = 0
    width = height = 0
    channels: tuple[str, ...] = ()
    available: list[int] = []

    def step(self, ctx) -> int:
        """Frame stride for the check's quality: fast = FAST_FRAME_STEP, high = 1."""
        return FAST_FRAME_STEP if ctx.quality == "fast" else 1

    def read(self, index: int, channels=None, width: int | None = None):
        raise NotImplementedError

    def iter(self, start: int = 0, stop: int | None = None, step: int = 1, channels=None,
             width: int | None = None) -> Iterator:
        """(index, float32 array [h, w, c]) for available indices in range(start, stop, step)."""
        raise NotImplementedError

    def close(self) -> None:
        pass


def _shrink(arr, width: int | None):
    """Area (box) reduction to `width` (height keeps the aspect, rounded to even like
    akcommon.editorial.decode.scaled_size); integer cell edges i*W//w, so it is exact and
    deterministic. None or >= native width = unchanged.
    Bit-identical to `np.add.reduceat(np.add.reduceat(arr, ys, axis=0), xs, axis=1)` (the
    original definition, kept as `_shrink_reduceat` for the tests) but 4-8x faster on 4K
    frames: `_box_sum` repeats numpy's summation order with whole-plane vector adds."""
    import numpy as np
    H, W = arr.shape[:2]
    if not width or width >= W:
        return arr
    h = max(2, int(round(H * width / W / 2)) * 2)
    xs, ys = (np.arange(width) * W) // width, (np.arange(h) * H) // h
    a = _box_sum(_box_sum(arr, ys, 0), xs, 1)
    cnt = np.diff(np.append(ys, H))[:, None] * np.diff(np.append(xs, W))[None, :]
    return (a / cnt[..., None]).astype(np.float32)


def _shrink_reduceat(arr, width: int | None):
    """The reference definition of _shrink (numpy reduceat): tests compare the two bit for bit."""
    import numpy as np
    H, W = arr.shape[:2]
    if not width or width >= W:
        return arr
    h = max(2, int(round(H * width / W / 2)) * 2)
    xs, ys = (np.arange(width) * W) // width, (np.arange(h) * H) // h
    a = np.add.reduceat(np.add.reduceat(arr, ys, axis=0), xs, axis=1)
    cnt = np.diff(np.append(ys, H))[:, None] * np.diff(np.append(xs, W))[None, :]
    return (a / cnt[..., None]).astype(np.float32)


def _box_sum(arr, starts, axis: int):
    """np.add.reduceat(arr, starts, axis) for increasing `starts` (cells starts[k] ..
    starts[k+1]-1, the last to the end), in numpy's own summation order: reduceat gives
    a0 + pairwise(a1 .. a(n-1)), numpy's pairwise sum (numpy/_core/src/umath/
    loops_utils.h.src: n < 8 sequential from 0; n <= 128 eight accumulators combined
    ((r0+r1)+(r2+r3))+((r4+r5)+(r6+r7)) then the rest in order; larger n split at
    n/2 rounded down to a multiple of 8). Measured identical bit for bit on numpy 2.5.5 for
    cell sizes 1..300, 1-4 channels, NaN/Inf (tests/unit/test_analysis_cache.py), except the
    SIGN of a NaN made inside a cell from +Inf + -Inf (numpy's SIMD inner loop may give -NaN;
    no check reads a NaN's sign). Cells of one
    size are summed together, one vector add per term (strided views when the cells are
    uniform, else a gather); in-place adds give the same bits as `a + b`."""
    import numpy as np
    n_ax = arr.shape[axis]
    sizes = np.diff(np.append(starts, n_ax))
    if axis != 0 and len(np.unique(sizes)) > 1:   # gathers along axis 0 copy whole rows: faster
        t = _box_sum(np.ascontiguousarray(np.moveaxis(arr, axis, 0)), starts, 0)
        return np.ascontiguousarray(np.moveaxis(t, 0, axis))
    shape = list(arr.shape)
    shape[axis] = len(starts)
    out = None
    for n in np.unique(sizes):
        n = int(n)
        sel = np.flatnonzero(sizes == n)
        base = starts[sel]
        if len(sel) == len(starts) and n * len(starts) == n_ax and starts[0] == 0:
            def term(j, n=n):                       # uniform cells: a strided view
                idx = [slice(None)] * arr.ndim
                idx[axis] = slice(j, None, n)
                return arr[tuple(idx)]
        else:
            def term(j, base=base):
                return arr[base + j] if axis == 0 else np.take(arr, base + j, axis=axis)
        acc = np.array(term(0), copy=True)
        if n > 1:
            np.add(acc, _pairwise(term, 1, n - 1), out=acc)
        if len(sel) == len(starts):
            return acc
        if out is None:
            out = np.empty(shape, arr.dtype)
        idx = [slice(None)] * arr.ndim
        idx[axis] = sel
        out[tuple(idx)] = acc
    return out


def _pairwise(term, lo: int, n: int):
    """numpy's pairwise sum of term(lo) .. term(lo+n-1) (see _box_sum); returns a new array."""
    import numpy as np
    if n < 8:
        t = term(lo)
        res = t.dtype.type(0) + t
        for i in range(1, n):
            np.add(res, term(lo + i), out=res)
        return res
    if n <= 128:
        r = [np.array(term(lo + j), copy=True) for j in range(8)]
        i = 8
        while i < n - (n % 8):
            for j in range(8):
                np.add(r[j], term(lo + i + j), out=r[j])
            i += 8
        for a, b in ((0, 1), (2, 3), (4, 5), (6, 7), (0, 2), (4, 6), (0, 4)):
            np.add(r[a], r[b], out=r[a])
        res = r[0]
        while i < n:
            np.add(res, term(lo + i), out=res)
            i += 1
        return res
    n2 = n // 2
    n2 -= n2 % 8
    res = _pairwise(term, lo, n2)
    np.add(res, _pairwise(term, lo + n2, n - n2), out=res)
    return res


class ExrFrames(FrameSource):
    """EXR sequence through OpenImageIO: float32, values as stored (no transfer, no gamut, no
    range change). The data window is placed into the display window (pixels outside the data
    window are 0; overscan outside the display window is cut)."""
    kind, encoding = "sequence", "exr_float"

    def __init__(self, seq):
        self.seq = seq
        h = seq.headers.get(seq.first) or {}
        self.width, self.height = h.get("width") or 0, h.get("height") or 0
        names = [c["name"] for c in h.get("channels", [])]
        self.all_channels = tuple(names)
        self.channels = tuple(c for c in ("R", "G", "B") if c in names) if \
            all(c in names for c in ("R", "G", "B")) else tuple(names)
        self.count = seq.length
        self.available = [n - seq.first for n in seq.frames]

    def path(self, index: int) -> Path:
        n = self.seq.first + index
        if n not in self.seq.names:
            raise FrameMissing(f"frame {n} is missing from the sequence")
        return self.seq.path(n)

    _last = None              # (index, channels, width) of the previous read (read-ahead)

    def read(self, index, channels=None, width=None):
        path = self.path(index)
        chans = tuple(channels or self.channels)
        st = _STORE[0]
        if st is None or not width or not self.width or width >= self.width:
            return _shrink(read_exr(path, chans), width)    # full size: not stored
        self._readahead(st, index, chans, width)
        return st.get((str(path), chans, width), lambda: _shrink(read_exr(path, chans), width))

    def _readahead(self, st, index, chans, width) -> None:
        """A read that continues the previous one by a small step (either direction) asks the
        store to decode the next st.ahead frames of that stream in the background."""
        last, self._last = self._last, (index, chans, width)
        if last is None or last[1:] != (chans, width):
            return
        step = index - last[0]
        if not step or abs(step) > READAHEAD_MAX_STEP:
            return
        for k in range(1, st.ahead + 1):
            n = self.seq.first + index + k * step
            if n not in self.seq.names:
                break
            p = self.seq.path(n)
            st.prefetch((str(p), chans, width),
                        lambda p=p: _shrink(read_exr(p, chans), width))

    def iter(self, start=0, stop=None, step=1, channels=None, width=None):
        stop = self.count if stop is None else stop
        have = set(self.available)
        for i in range(start, stop, step):
            if i in have:
                yield i, self.read(i, channels, width)


# --- shared frame store (within one engine.run_file) ----------------------------------------
_STORE: list = [None]      # the active FrameStore, set by frame_store() (engine.run_file)


class FrameStore:
    """Decoded EXR frames at REDUCED width shared by the analysis checks of one file: key
    (path, channels, width) -> float32 array; LRU bounded by `budget` bytes; a frame being
    decoded is decoded once (other readers wait for it); `prefetch` decodes ahead on a small
    thread pool (OpenImageIO and the numpy box shrink release the GIL). Every get() returns a
    COPY, so a check that changes its array in place cannot change another check's input.
    Values are exactly what ExrFrames.read computes without the store."""

    def __init__(self, threads: int, budget: int = STORE_BYTES):
        self.lock = threading.Lock()
        self.lru: OrderedDict = OrderedDict()
        self.bytes, self.budget = 0, budget
        self.inflight: dict = {}
        self.threads = max(1, int(threads))
        self.ahead = 2 * self.threads
        self.pool = ThreadPoolExecutor(self.threads, thread_name_prefix="cmr-frames")
        self.stats: Counter = Counter()
        self.peak = 0

    def get(self, key, load):
        while True:
            with self.lock:
                v = self.lru.get(key)
                if v is not None:
                    self.lru.move_to_end(key)
                    self.stats["hit"] += 1
                    return v.copy()
                fut = self.inflight.get(key)
                own = fut is None
                if own:
                    fut = self.inflight[key] = Future()
                    self.stats["miss"] += 1
                else:
                    self.stats["wait"] += 1
            if own:
                return self._load(key, load, fut).copy()
            try:
                return fut.result().copy()
            except Exception:     # the other reader failed (e.g. a read-ahead): read it here
                continue

    def prefetch(self, key, load) -> None:
        with self.lock:
            if key in self.lru or key in self.inflight:
                return
            fut = self.inflight[key] = Future()
            self.stats["prefetch"] += 1
        self.pool.submit(self._quiet_load, key, load, fut)

    def _quiet_load(self, key, load, fut):
        with contextlib.suppress(Exception):
            self._load(key, load, fut)

    def _load(self, key, load, fut):
        try:
            v = load()
        except BaseException as e:
            with self.lock:
                self.inflight.pop(key, None)
            fut.set_exception(e)
            raise
        with self.lock:
            self.inflight.pop(key, None)
            if v.nbytes <= self.budget // 4:
                self.lru[key] = v
                self.bytes += v.nbytes
                while self.bytes > self.budget:
                    _, old = self.lru.popitem(last=False)
                    self.bytes -= old.nbytes
                    self.stats["evicted"] += 1
                self.peak = max(self.peak, self.bytes)
        fut.set_result(v)
        return v

    def close(self) -> None:
        self.pool.shutdown(wait=True, cancel_futures=True)
        with self.lock:
            self.lru.clear()
            self.bytes = 0


def pin_threads(threads: int) -> dict:
    """Fix the process-wide library thread state BEFORE the analysis checks start, so that no
    check's numbers depend on which checks ran before it or run beside it. Found 2026-12-01:
    torch.set_num_threads(1) (offline.*, source.colour alignment) also sets numpy's MKL BLAS
    threads, and np.linalg.lstsq gives other low bits with 1 vs N MKL threads, so source.colour
    depended on whether offline.colour had run first. Now: torch 1 thread (what those checks
    set anyway; numpy BLAS follows), OpenCV `threads` (what inputs.matte_stability and comp.*
    set anyway). Modules that are not installed are left alone. OpenMP (and so MKL's and
    torch's) thread count is a PER-THREAD setting: called in every thread that runs checks."""
    out = {}
    if not missing_modules(["torch"]):
        import torch
        torch.set_num_threads(1)
        out["torch"] = torch.get_num_threads()
    if not missing_modules(["cv2"]):
        import cv2
        cv2.setNumThreads(int(threads))
        out["cv2"] = cv2.getNumThreads()
    return out


@contextlib.contextmanager
def frame_store(threads: int, budget: int = STORE_BYTES):
    """Make a FrameStore the active one for ExrFrames reads (engine.run_file, around the
    analysis checks of one file; also pins library threads, pin_threads); released (memory
    freed) at the end."""
    LOG.info("analysis threads pinned: %s", pin_threads(threads))
    st = FrameStore(threads, budget)
    _STORE[0] = st
    try:
        yield st
    finally:
        _STORE[0] = None
        st.close()
        LOG.info("frame store: %s, peak %d MB of %d MB, %d read-ahead thread(s)",
                 dict(st.stats), st.peak >> 20, budget >> 20, st.threads)


def read_exr(path, channels):
    """One EXR frame as float32 [h, w, len(channels)] in its display window (OpenImageIO:
    ImageInput.open / spec() / read_image(subimage, miplevel, chbegin, chend, format), checked
    with `help()` on OpenImageIO 3.2.2)."""
    import numpy as np
    import OpenImageIO as oiio
    inp = oiio.ImageInput.open(str(path))
    if inp is None:
        raise OSError(f"cannot open {path}: {oiio.geterror()}")
    try:
        spec = inp.spec()
        names = list(spec.channelnames)
        miss = [c for c in channels if c not in names]
        if miss:
            raise KeyError(f"{Path(path).name}: no channel(s) {', '.join(miss)} "
                           f"(has {', '.join(names)})")
        idx = [names.index(c) for c in channels]
        lo, hi = min(idx), max(idx) + 1
        data = inp.read_image(0, 0, lo, hi, "float")
        if data is None:
            raise OSError(f"cannot read {path}: {inp.geterror()}")
    finally:
        inp.close()
    data = np.asarray(data, dtype=np.float32).reshape(spec.height, spec.width, hi - lo)
    data = data[..., [i - lo for i in idx]]
    if (spec.x, spec.y, spec.width, spec.height) == (spec.full_x, spec.full_y, spec.full_width,
                                                     spec.full_height):
        return data
    out = np.zeros((spec.full_height, spec.full_width, len(idx)), np.float32)
    x0, y0 = spec.x - spec.full_x, spec.y - spec.full_y          # data origin in display px
    sx0, sy0 = max(0, -x0), max(0, -y0)
    dx0, dy0 = max(0, x0), max(0, y0)
    w = min(spec.width - sx0, spec.full_width - dx0)
    h = min(spec.height - sy0, spec.full_height - dy0)
    if w > 0 and h > 0:
        out[dy0:dy0 + h, dx0:dx0 + w] = data[sy0:sy0 + h, sx0:sx0 + w]
    return out


class MovieFrames(FrameSource):
    """Movie file through akcommon.editorial.decode: float32 RGB 0..1, full range (the
    legal->full expansion done once in ffmpeg's scaler, from the stream's range tag; untagged
    YUV is assumed legal and `info.range_assumed` says so), transfer curve as encoded. Software
    decode (hwaccel none), so results do not depend on a GPU decoder. Random access seeks with
    `-ss` before `-i` (akcommon); sequential reads decode once."""
    kind, encoding = "file", "video_rgb"
    channels = ("R", "G", "B")

    def __init__(self, path, ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", count=None):
        from akcommon.editorial import decode
        self._decode = decode
        self.ffmpeg = ffmpeg_bin
        self.info = decode.probe(path, ffprobe=ffprobe_bin)
        self.width, self.height = self.info.width, self.info.height
        self.count = count if count is not None else (self.info.nb_frames or 0)
        self.available = list(range(self.count))

    def _reader(self, start, count, width):
        return self._decode.FrameReader(self.info, width=width, hwaccel="none", start=start or None,
                                        count=count, ffmpeg=self.ffmpeg)

    @staticmethod
    def _pick(arr, channels):
        if not channels or tuple(channels) == ("R", "G", "B"):
            return arr
        return arr[..., ["RGB".index(c) for c in channels]]

    def read(self, index, channels=None, width=None):
        if not 0 <= index < self.count:
            raise FrameMissing(f"frame {index} is outside the file (0..{self.count - 1})")
        batch = next(iter(self._reader(index, 1, width).batches(1)), None)
        if batch is None or not len(batch):
            raise FrameMissing(f"frame {index} did not decode")
        return self._pick(batch[0], channels)

    def iter(self, start=0, stop=None, step=1, channels=None, width=None):
        stop = self.count if stop is None else min(stop, self.count)
        if stop <= start:
            return
        i = start
        for batch in self._reader(start, stop - start, width).batches(16):
            for fr in batch:
                if (i - start) % step == 0:
                    yield i, self._pick(fr, channels)
                i += 1
