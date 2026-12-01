"""Parallel shots: `cmr check --shots A,B | --all-shots --jobs N` runs the shots in N worker
processes (default 1 = one after the other in this process, unchanged). Details:
src/cmr/CLAUDE.md "Parallel shots".

- Workers are SPAWNED (not forked): torch, OpenCV and OpenImageIO keep thread pools that do
  not survive a fork, and a spawned child imports nothing heavy before the initializer sets
  the thread environment.
- Threads: each worker gets cpus // N threads for every library pool (BLAS/OpenMP, OpenCV,
  OpenImageIO; env set before numpy/cv2/OIIO are imported) and min(engine default, cpus // N)
  ffmpeg filter threads (--filter-threads still wins). Variables the user set are kept.
- Run mode (D26) is applied by every worker itself (check_one), and by the parent first, so
  workers start niced.
- Log (D29): the parent sets up and rotates; workers append to the same file with the same
  run id (one run = one `cmr check` invocation; lines differ by pid) and never rotate.
- Output: each worker's stdout/stderr (file descriptors, so ffmpeg/C-library lines too) is
  captured and printed as one block when that shot finishes.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import multiprocessing
import os
import sys
import tempfile
import traceback

from . import log

LOG = log.get("batch")
# thread pools sized from the environment at import time. Verified on the analysis env
# (2026-12-01): OMP_NUM_THREADS sets torch.get_num_threads() (torch 2.8) and, with
# OPENCV_FOR_THREADS_NUM, cv2.getNumThreads() (OpenCV 4.12, parallel framework OpenMP);
# OPENIMAGEIO_THREADS sets OIIO `threads` and `exr_threads` (OIIO 2.5.18); numpy's BLAS is
# MKL (libblas -> libmkl_rt): MKL_NUM_THREADS.
THREAD_ENV = ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS",
              "NUMEXPR_NUM_THREADS", "OPENCV_FOR_THREADS_NUM", "OPENIMAGEIO_THREADS")


def cpus() -> int:
    """CPUs this process may run on (affinity, e.g. taskset or a cgroup), else cpu_count."""
    try:
        return len(os.sched_getaffinity(0))
    except AttributeError:          # macOS
        return os.cpu_count() or 2


def worker_threads(jobs: int) -> int:
    return max(1, cpus() // max(1, jobs))


def thread_env(per: int) -> dict[str, str]:
    """Thread variables for a worker; variables already set by the user are left alone."""
    return {k: str(per) for k in THREAD_ENV if k not in os.environ}


def _init(log_state: dict, env: dict) -> None:
    os.environ.update(env)          # before anything imports numpy / cv2 / torch / OIIO
    log.setup_worker(log_state)


def _run_shot(ns: dict) -> dict:
    """One shot in a worker: cli.check_one with stdout/stderr captured at the fd level."""
    from . import cli
    from .model import EXIT_ERROR
    b = argparse.Namespace(**ns)
    cli._LAST_ERROR[0] = None
    res = {"rc": EXIT_ERROR, "result": None, "error": None}
    with tempfile.TemporaryFile() as fo, tempfile.TemporaryFile() as fe:
        sys.stdout.flush()
        sys.stderr.flush()
        keep = os.dup(1), os.dup(2)
        os.dup2(fo.fileno(), 1)
        os.dup2(fe.fileno(), 2)
        try:
            res["rc"] = cli.check_one(b)
            res["result"] = b.result
        except Exception as e:      # one shot's crash is that shot's ERROR, the batch goes on
            LOG.exception("shot crashed")
            traceback.print_exc()
            res["error"] = f"internal error: {type(e).__name__}: {e}"
        finally:
            sys.stdout.flush()
            sys.stderr.flush()
            os.dup2(keep[0], 1)
            os.dup2(keep[1], 2)
            os.close(keep[0])
            os.close(keep[1])
        res["error"] = res["error"] or cli._LAST_ERROR[0]
        fo.seek(0)
        fe.seek(0)
        res["out"] = fo.read().decode("utf-8", "replace")
        res["err"] = fe.read().decode("utf-8", "replace")
    log.set_file(None)
    return res


def run_parallel(jobs: list[tuple[str, dict]], n_workers: int, per: int):
    """Run [(shot name, check_one namespace dict)] in n_workers processes. Yields
    (index, name, result dict) as each shot finishes."""
    ctx = multiprocessing.get_context("spawn")
    ex = cf.ProcessPoolExecutor(max_workers=n_workers, mp_context=ctx, initializer=_init,
                                initargs=(log.worker_state(), thread_env(per)))
    try:
        futs = {ex.submit(_run_shot, ns): (k, name) for k, (name, ns) in enumerate(jobs)}
        for f in cf.as_completed(futs):
            k, name = futs[f]
            try:
                r = f.result()
            except Exception as e:  # the worker process died (killed, out of memory)
                LOG.error("shot %s: worker failed: %s", log.redact("name", name), e)
                r = {"rc": None, "result": None, "error": f"worker failed: {type(e).__name__}: {e}",
                     "out": "", "err": ""}
            yield k, name, r
    except BaseException:
        ex.shutdown(wait=False, cancel_futures=True)
        raise
    ex.shutdown(wait=True)
