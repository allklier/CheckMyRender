"""Analysis tier speed-ups must not change results: the vectorised box shrink equals numpy
reduceat bit for bit (the original definition), apart from the sign of a NaN made from
+Inf + -Inf inside one cell."""
import warnings

import pytest

np = pytest.importorskip("numpy")

from cmr.analysis import _box_sum, _shrink, _shrink_reduceat  # noqa: E402


def same(a, b):
    """Equal bits, every NaN counted equal to every NaN (its sign is not compared)."""
    if a.shape != b.shape or a.dtype != b.dtype:
        return False
    na, nb = np.isnan(a), np.isnan(b)
    return bool((na == nb).all() and (a.view(np.uint32)[~na] == b.view(np.uint32)[~nb]).all())


@pytest.mark.smoke
def test_box_sum_matches_reduceat_all_cell_sizes():
    rng = np.random.default_rng(3)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        for n in [*range(1, 41), 63, 64, 65, 127, 128, 129, 136, 200, 257, 300]:
            for c in (1, 2, 3, 4):
                x = (rng.standard_normal((3 * n + 1, 5, c))
                     * rng.uniform(0, 1e4, (3 * n + 1, 5, c))).astype(np.float32)
                x.flat[rng.integers(0, x.size, 4)] = [np.nan, np.inf, -np.inf, -0.0]
                for st in (np.array([0, n, 2 * n]), np.array([0, n]), np.array([0]),
                           np.array([0, n, n + max(1, n // 2)])):
                    for ax, arr in ((0, x), (1, np.ascontiguousarray(x.transpose(1, 0, 2)))):
                        assert same(np.add.reduceat(arr, st, axis=ax), _box_sum(arr, st, ax)), \
                            (n, c, ax, st)


@pytest.mark.smoke
def test_shrink_matches_reduceat_definition():
    rng = np.random.default_rng(5)
    for shape in ((270, 480, 3), (288, 512, 1), (251, 777, 2), (576, 1024, 4)):
        x = (rng.standard_normal(shape) * rng.uniform(0, 1e4, shape)).astype(np.float32)
        x[5, 5, 0], x[17, 3, -1], x[100, 100, 0] = np.inf, np.nan, -np.inf
        for w in (32, 100, 128, 160, 333, 512, shape[1] - 1, shape[1], None):
            a, b = _shrink_reduceat(x, w), _shrink(x, w)
            assert same(a, b), (shape, w)
            assert b.flags.c_contiguous


# --- FrameStore ------------------------------------------------------------------------------
import threading  # noqa: E402
import time  # noqa: E402

from cmr import analysis  # noqa: E402


@pytest.mark.smoke
def test_store_returns_copies_and_decodes_once():
    calls = []

    def load():
        calls.append(1)
        time.sleep(0.05)
        return np.arange(12, dtype=np.float32).reshape(2, 2, 3)
    with analysis.frame_store(2) as st:
        got = []
        ts = [threading.Thread(target=lambda: got.append(st.get("k", load))) for _ in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        assert len(calls) == 1 and len(got) == 4
        got[0][0, 0, 0] = 99                       # a caller changing its array ...
        assert st.get("k", load)[0, 0, 0] == 0     # ... does not change the stored frame
        assert len({id(g) for g in got}) == 4
        assert st.stats["miss"] == 1 and st.stats["wait"] + st.stats["hit"] >= 3
    assert analysis._STORE[0] is None and not st.lru


@pytest.mark.smoke
def test_store_budget_evicts_oldest_and_errors_are_not_stored():
    def arr():
        return np.zeros(256, np.float32)              # 1 KiB
    with analysis.frame_store(1, budget=4096) as st:
        for k in range(6):
            st.get(k, arr)
        assert list(st.lru) == [2, 3, 4, 5] and st.bytes == 4096 and st.stats["evicted"] == 2
        n = []

        def bad():
            n.append(1)
            raise OSError("cannot read")
        for _ in range(2):
            with pytest.raises(OSError):
                st.get("bad", bad)
        assert len(n) == 2 and "bad" not in st.lru and not st.inflight
        st.prefetch("bad", bad)                        # a failing read-ahead is silent
        st.pool.shutdown(wait=True)
        assert "bad" not in st.lru and not st.inflight


def _seq(tmp_path, n=12, size=(48, 64, 3)):
    import OpenImageIO as oiio
    from cmr.sequence import open_sequence
    rng = np.random.default_rng(7)
    for k in range(n):
        a = rng.uniform(0, 4, size).astype(np.float32)
        spec = oiio.ImageSpec(size[1], size[0], size[2], oiio.HALF)
        o = oiio.ImageOutput.create(str(tmp_path / f"s.{1001 + k:04d}.exr"))
        o.open(str(tmp_path / f"s.{1001 + k:04d}.exr"), spec)
        o.write_image(a)
        o.close()
    return open_sequence(tmp_path / "s.####.exr")


@pytest.mark.smoke
def test_exr_reads_through_store_equal_direct_reads(tmp_path):
    pytest.importorskip("OpenImageIO")
    seq = _seq(tmp_path)
    direct = analysis.ExrFrames(seq)
    want = {(i, w, c): direct.read(i, channels=c, width=w)
            for i in range(12) for w in (None, 16, 37) for c in (None, ("G",))}
    with analysis.frame_store(3) as st:
        src = analysis.ExrFrames(seq)
        for w in (None, 16, 37):
            for c in (None, ("G",)):
                for i in [*range(12), *range(11, -1, -1), 0, 5, 3, 9]:   # streams, then jumps
                    assert same(src.read(i, channels=c, width=w), want[(i, w, c)])
        assert st.stats["prefetch"] > 0 and st.stats["hit"] > 0
        assert all(k[2] in (16, 37) for k in st.lru)              # full size is never stored
