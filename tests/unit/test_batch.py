"""cmr.batch (cmr check --jobs N): thread budget per worker, thread env, option validation,
worker log setup (same file and run id, no rotation)."""
import logging

import pytest

from cmr import batch, log
from cmr.cli import main

pytestmark = pytest.mark.smoke


def test_worker_threads_split_cpus(monkeypatch):
    monkeypatch.setattr(batch, "cpus", lambda: 64)
    assert [batch.worker_threads(n) for n in (1, 2, 4, 8, 100)] == [64, 32, 16, 8, 1]


def test_thread_env_keeps_user_values(monkeypatch):
    for k in batch.THREAD_ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("OMP_NUM_THREADS", "3")
    env = batch.thread_env(5)
    assert "OMP_NUM_THREADS" not in env
    assert env == {k: "5" for k in batch.THREAD_ENV if k != "OMP_NUM_THREADS"}


@pytest.mark.parametrize("v", ["0", "-1", "x"])
def test_jobs_must_be_positive(v, capsys):
    with pytest.raises(SystemExit) as e:
        main(["check", "--jobs", v])
    assert e.value.code == 3 and "--jobs" in capsys.readouterr().err


def test_setup_worker_same_file_run_no_rotation(tmp_path, monkeypatch):
    f = tmp_path / "cmr.log"
    log.setup("info", str(f))
    run = log.run_id()
    log.redact("path", "/some/private/place.mov")
    ws = log.worker_state()
    monkeypatch.setattr(log, "MAX_BYTES", 1)            # a rotating setup() would move it now
    log.get("x").info("parent line")
    log.setup_worker(ws)
    log.get("x").info("worker line /some/private/place.mov")
    assert log.run_id() == run
    text = f.read_text()
    assert "parent line" in text and "worker line" in text and f"run={run}" in text
    assert "/some/private/place.mov" not in text          # parent's redaction registry kept
    assert not list(tmp_path.glob("cmr.log.*"))
    log.setup("off")
    assert logging.getLogger("cmr").level == 100
