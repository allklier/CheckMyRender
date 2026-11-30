"""Protected read-only roots (D40): cmr.protect and the cli guards. Only local temp folders are
used as "protected roots"; the real-bwrap tests skip when bubblewrap or user namespaces are
missing. The launcher side is in tests/installer/test_installer.py."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from cmr import cli, protect

ROOT = Path(__file__).resolve().parents[2]
SPEC = ROOT / "tests/media/spec_test.yaml"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    for k in (protect.ENV_ADD, protect.ENV_SANDBOX, protect.ENV_DEV_OVERRIDE):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CMR_LOG_DIR", str(tmp_path / "logs"))


def test_read_conf_and_configured_roots(tmp_path):
    share = tmp_path / "share"
    (share / "jobs").mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(share / "jobs")
    conf = tmp_path / "protect.conf"
    conf.write_text(f"# comment\n\n{share}/\n{alias}\n")
    roots = protect.configured_roots(conf, env={protect.ENV_ADD: f"{tmp_path}/extra::{share}"})
    assert [(r.given, r.real, r.source) for r in roots] == [
        (str(share), str(share), "install"), (str(alias), str(share / "jobs"), "install"),
        (str(tmp_path / "extra"), str(tmp_path / "extra"), "env")]      # duplicate dropped
    assert not roots[2].exists and roots[1].paths() == (str(alias), str(share / "jobs"))
    conf.write_text("relative/dir\n")
    with pytest.raises(protect.ProtectError, match="not an absolute path"):
        protect.configured_roots(conf, env={})
    with pytest.raises(protect.ProtectError, match="CMR_PROTECT"):
        protect.configured_roots(None, env={protect.ENV_ADD: "rel"})


def test_conf_path_needs_the_install_marker(tmp_path):
    env = tmp_path / "bin/env"
    env.mkdir(parents=True)
    assert protect.conf_path(str(env)) is None                  # a development checkout
    (tmp_path / "bin/.cmr-install-prefix").write_text("")
    assert protect.conf_path(str(env)) == tmp_path / "bin/protect.conf"


MOUNTINFO = """\
22 1 8:2 / / rw,relatime shared:1 - ext4 /dev/sda2 rw
30 22 0:40 / /mnt/share ro,nosuid,relatime master:5 - fuse x rw
31 30 0:41 / /mnt/share/sub\\040dir ro,relatime master:6 - fuse y rw
32 30 0:42 / /mnt/share/later rw,relatime master:7 - fuse z rw
33 22 0:43 / /mnt/shareother rw,relatime - tmpfs none rw
"""


def test_mountinfo_writable_mounts_below_a_root(monkeypatch):
    assert ("/mnt/share/sub dir", True) in protect.mounts(MOUNTINFO)
    r = protect.Root("/mnt/share", "/mnt/share", "install")
    seen = []

    class V:
        f_flag = 0

    def statvfs(p):     # the PATH decides (the mount on top), not the mountinfo line
        seen.append(p)
        return V()
    monkeypatch.setattr(protect.os, "statvfs", statvfs)
    assert protect.writable_mounts(r, MOUNTINFO) == ["/mnt/share/later"]   # not /mnt/shareother
    assert seen == ["/mnt/share/later"]
    V.f_flag = os.ST_RDONLY     # a hidden rw copy under a read-only bind: not writable
    assert protect.writable_mounts(r, MOUNTINFO) == []


@pytest.mark.smoke
def test_status_refusal_and_override(tmp_path, monkeypatch):
    share = tmp_path / "share"
    share.mkdir()
    roots = [protect.Root(str(share), str(share), "env"),
             protect.Root(str(tmp_path / "gone"), str(tmp_path / "gone"), "install")]
    st = protect.status(roots, mountinfo="")
    assert st["roots"][0]["read_only"] is False and st["roots"][1]["exists"] is False
    assert st["problems"] == [f"protected root {share} is WRITABLE in this process"]
    assert "refusing to run" in protect.refusal(st)
    monkeypatch.setenv(protect.ENV_DEV_OVERRIDE, "1")
    assert protect.refusal(st) is None
    # read-only per statvfs but a writable mount below it: still refused (without override)
    monkeypatch.delenv(protect.ENV_DEV_OVERRIDE)

    class V:
        f_flag = os.ST_RDONLY

    class W:
        f_flag = 0
    monkeypatch.setattr(protect.os, "statvfs", lambda p: W() if p.endswith("later") else V())
    mi = f"30 22 0:40 / {share} ro - fuse x rw\n31 30 0:41 / {share}/later rw - fuse y rw\n"
    st = protect.status(roots[:1], mountinfo=mi)
    assert st["problems"] == [f"protected root {share}: writable mount(s) below it: {share}/later"]
    assert protect.status(roots[:1], mountinfo=mi.splitlines()[0])["problems"] == []


@pytest.mark.smoke
def test_guard_output(tmp_path):
    share = tmp_path / "share"
    (share / "a").mkdir(parents=True)
    link = tmp_path / "into"
    link.symlink_to(share / "a")
    alias = tmp_path / "alias"                     # the root is configured through a symlink
    alias.symlink_to(share)
    roots = [protect.Root(str(alias), str(share), "install")]
    for bad in (share, share / "a/reports", link / "x.yaml", alias / "new/dir"):
        with pytest.raises(protect.ProtectError, match="inside the protected"):
            protect.guard_output(bad, "the report folder", roots)
    for ok in (tmp_path / "shareX", tmp_path / "reports", None):
        protect.guard_output(ok, "the report folder", roots)
    protect.guard_output(share, "x", [])           # no roots: nothing to guard


# --- cli -----------------------------------------------------------------------------------
@pytest.fixture
def share(tmp_path, monkeypatch):
    """A writable local folder configured as protected through $CMR_PROTECT."""
    s = tmp_path / "share"
    s.mkdir()
    monkeypatch.setenv(protect.ENV_ADD, str(s))
    return s


def test_cli_refuses_when_roots_are_writable(share, capsys, tmp_path):
    rc = cli.main(["check", str(tmp_path / "x.mov"), "--spec", str(SPEC), "--profile", "final"])
    assert rc == 3 and "refusing to run: protected (read-only) roots" in capsys.readouterr().err
    rc = cli.main(["doctor"])                       # doctor still runs and shows why
    o = capsys.readouterr().out
    assert rc == 3 and f"protected root: {share} [$CMR_PROTECT]: WRITABLE" in o
    assert "sandbox: REFUSED" in o


def test_cli_doctor_without_roots(capsys):
    cli.main(["doctor"])
    assert "protected roots: none configured; sandbox: not configured" in capsys.readouterr().out


def test_cli_output_guards(share, capsys, tmp_path, monkeypatch):
    """With the developer override (roots writable here), every output inside a root is still a
    config error before any work: report folder, waiver file, matte_out, log file, bundle."""
    monkeypatch.setenv(protect.ENV_DEV_OVERRIDE, "1")
    monkeypatch.chdir(tmp_path)
    clip = str(tmp_path / "never_read.mov")
    base = ["check", clip, "--spec", str(SPEC), "--profile", "final"]
    cases = [
        (base + ["--report", "json", "-o", str(share / "rep")], "the report folder"),
        (["waive", "--category", "video.blanking", "--max-severity", "warn", "--reason", "r",
          "-o", str(share / "w.yaml")], "the waiver file"),
        (["logs", "collect", "-o", str(share / "b.tar.gz")], "the support bundle"),
        (["--log-file", str(share / "cmr.log"), "doctor"], "the log file"),
    ]
    prof = tmp_path / "p.yaml"
    prof.write_text(yaml.safe_dump({"profile_version": 1, "name": "p", "extends": "final", "checks": {
        "comp.dark_fringe": {"enabled": True, "matte_out": str(share / "mattes")}}}))
    cases.append((["check", clip, "--spec", str(SPEC), "--profile", str(prof)],
                  "comp.dark_fringe matte_out folder"))
    for argv, what in cases:
        rc = cli.main(argv)
        err = capsys.readouterr().err
        assert rc == 3 and f"{what} " in err and "inside the protected (read-only) root" in err, (argv, err)
    assert list(share.iterdir()) == []
    monkeypatch.chdir(share)                        # the default report folder is the cwd
    assert cli.main(base + ["--report", "json"]) == 3
    assert "the report folder . is inside" in capsys.readouterr().err


def _bwrap_ok() -> bool:
    bw = shutil.which("bwrap")
    return bool(bw) and subprocess.run([bw, "--dev-bind", "/", "/", "--", "/bin/true"],
                                       capture_output=True).returncode == 0


@pytest.mark.skipif(not _bwrap_ok(), reason="bubblewrap missing or no user namespaces here")
def test_real_bwrap_status_and_doctor(tmp_path):
    """Real bubblewrap with a LOCAL temp folder ro-bound: cmr sees it read-only (statvfs and
    mountinfo), doctor says active, writes fail with EROFS; outside it is writable."""
    share = tmp_path / "share"
    (share / "sub").mkdir(parents=True)
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), protect.ENV_ADD: str(share),
           protect.ENV_SANDBOX: "bwrap", "CMR_LOG_DIR": str(tmp_path / "logs")}
    env.pop(protect.ENV_DEV_OVERRIDE, None)
    bw = [shutil.which("bwrap"), "--dev-bind", "/", "/", "--ro-bind", str(share), str(share), "--"]
    r = subprocess.run(bw + [sys.executable, "-m", "cmr", "doctor"], env=env, capture_output=True,
                       text=True, cwd=tmp_path)
    assert f"protected root: {share} [$CMR_PROTECT]: read-only" in r.stdout, r.stdout + r.stderr
    assert "sandbox: active (bwrap; 1 of 1 root(s) present)" in r.stdout
    code = (f"import errno\ntry:\n open({str(share / 'sub/x')!r}, 'w')\nexcept OSError as e:\n"
            f" print('EROFS' if e.errno == errno.EROFS else e)")
    r = subprocess.run(bw + [sys.executable, "-c", code], capture_output=True, text=True)
    assert r.stdout.strip() == "EROFS"
    assert not (share / "sub/x").exists()
    r = subprocess.run([sys.executable, "-m", "cmr", "doctor"], env=env, capture_output=True,
                       text=True, cwd=tmp_path)                  # same, without the sandbox
    assert r.returncode == 3 and "sandbox: REFUSED" in r.stdout
