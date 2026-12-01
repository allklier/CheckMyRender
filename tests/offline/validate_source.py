"""Run cmr on the source/offline surrogate (make_source_surrogate.py) and summarise the findings
of source.colour, inputs.source_offset, offline.content, offline.matte and offline.colour per
case (numbers for the folder CLAUDE.md files).

    PYTHONPATH=src python tests/offline/validate_source.py SURROGATE_DIR [--cases ...]
        [--quality high|fast] [--json OUT]
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from cmr.cli import main as cmr  # noqa: E402

ALL = ("inputs.coverage", "inputs.source_offset", "source.colour", "offline.matte",
       "offline.content", "offline.colour")
SPLIT = ["A", "B"]
# case -> (final, offline, sources, matte declaration, shot_type, checks); matte "-" = not declared
CASES = {
    "split_clean": ("split_clean", "split_239", SPLIT, {"aspect": 2.39}, None, ALL),
    "split_b_acescg": ("split_b_acescg", "split_239", SPLIT, {"aspect": 2.39}, None, ALL),
    "split_b_ap0": ("split_b_ap0", "split_239", SPLIT, {"aspect": 2.39}, None, ALL),
    "split_b_logaslin": ("split_b_logaslin", "split_239", SPLIT, {"aspect": 2.39}, None, ALL),
    "split_b_grade": ("split_b_grade", "split_239", SPLIT, {"aspect": 2.39}, None, ALL),
    "split_b_bigshift": ("split_b_bigshift", "split_239", SPLIT, {"aspect": 2.39}, None, ALL),
    "split_b_shifted": ("split_b_shifted", "split_239", SPLIT, {"aspect": 2.39}, None, ALL),
    "split_clean_grain": ("split_clean_grain", "split_239", SPLIT, {"aspect": 2.39}, None, ALL),
    "split_b_acescg_grain": ("split_b_acescg_grain", "split_239", SPLIT, {"aspect": 2.39}, None, ALL),
    "split_othertime": ("split_othertime", "split_239", SPLIT, {"aspect": 2.39}, None, ALL),
    "split_wrongtake": ("split_wrongtake", "split_239", SPLIT, {"aspect": 2.39}, None, ALL),
    "split_missing": ("split_missing", "split_239", SPLIT, {"aspect": 2.39}, None, ALL),
    "split_vs_takeA_offline": ("split_clean", "split_takeA", SPLIT, {"aspect": 2.39}, None,
                               ("offline.content",)),
    "plain_clean": ("plain_clean", "plain_239", ["A"], {"aspect": 2.39}, None, ALL),
    "plain_missing_small": ("plain_missing_small", "plain_239", ["A"], {"aspect": 2.39}, None,
                            ("offline.content",)),
    "plain_missing": ("plain_missing", "plain_239", ["A"], {"aspect": 2.39}, None, ("offline.content",)),
    "plain_missing_big": ("plain_missing_big", "plain_239", ["A"], {"aspect": 2.39}, None,
                          ("offline.content",)),
    "plain_othertime": ("plain_othertime", "plain_239", ["A"], {"aspect": 2.39}, None,
                        ("offline.content", "source.colour")),
    "plain_wrongtake": ("plain_wrongtake", "plain_239", ["A"], {"aspect": 2.39}, None,
                        ("offline.content", "source.colour")),
    "split_missing_as_comp": ("split_missing", "split_239", SPLIT, {"aspect": 2.39}, "comp",
                              ("offline.content",)),
    "plain_missing_set_plain": ("plain_missing", "plain_239", ["A"], {"aspect": 2.39}, "plain",
                                ("offline.content",)),
    "matte_185_declared_239": ("split_clean", "split_185", SPLIT, {"aspect": 2.39}, None, ("offline.matte",)),
    "matte_none_declared_239": ("split_clean", "split_none", SPLIT, {"aspect": 2.39}, None, ("offline.matte",)),
    "matte_239_declared_none": ("split_clean", "split_239", SPLIT, "none", None, ("offline.matte",)),
    "matte_239_undeclared": ("split_clean", "split_239", SPLIT, "-", None, ("offline.matte",)),
    "matte_239_declared_239": ("split_clean", "split_239", SPLIT, {"aspect": 2.39}, None, ("offline.matte",)),
    "matte_185_declared_185": ("split_clean", "split_185", SPLIT, {"aspect": 1.85}, None, ("offline.matte",)),
}


def run_case(root: Path, name: str, quality: str) -> dict:
    final, offline, sources, matte, stype, checks = CASES[name]
    d = root / "jobs" / name
    d.mkdir(parents=True, exist_ok=True)
    n = yaml.safe_load((root / "manifest.yaml").read_text())["frames"]
    (d / "spec.yaml").write_text(yaml.safe_dump({
        "spec_version": 1, "video": {"fps": "24", "working_space": "lin_sgamut3cine"},
        "timing": {"head_layout": [{"type": "slate", "frames": 1}, {"type": "program"}],
                   "program_duration_frames": n}}))
    (d / "profile.yaml").write_text(yaml.safe_dump({
        "profile_version": 1, "name": "v", "checks": {c: {"quality": quality} if c != "inputs.coverage"
                                                      else {} for c in checks}}))
    off = {"file": str(root / "ref" / offline / "SH_ref####.jpg"), "colour": "rec709", "offset": 8}
    if matte != "-":
        off["matte"] = matte
    job = {"job_version": 1, "inputs": {
        "offline": off, "sources": [{"file": str(root / "plates" / s / f"plate{s}.####.exr"),
                                     "offset": 0} for s in sources]}}
    if stype:
        job["job"] = {"shot_type": stype}
    (d / "job.yaml").write_text(yaml.safe_dump(job, sort_keys=False))
    t0 = time.time()
    rc = cmr(["check", "--spec", str(d / "spec.yaml"), "--profile", str(d / "profile.yaml"),
              "--job", str(d / "job.yaml"), "--report", "json", "-o", str(d / "rep"),
              "--max-findings", "0", str(root / f"final_{final}" / "SH.####.exr")])
    dt = time.time() - t0
    rep = json.loads((d / "rep" / "cmr_report_latest.json").read_text())
    out = {"case": name, "exit": rc, "seconds": round(dt, 1), "findings": []}
    for f in rep["files"][0]["findings"]:
        if f["check_id"] in checks:
            out["findings"].append({"check": f["check_id"], "severity": f["severity"],
                                    "message": f["message"], "evidence": f.get("evidence")})
    return out


def brief(res: dict) -> list[str]:
    lines = [f"== {res['case']} (exit {res['exit']}, {res['seconds']} s)"]
    for f in res["findings"]:
        lines.append(f"  {f['severity']:7s} {f['check']}: {f['message'][:300]}")
    return lines


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("root")
    ap.add_argument("--cases", nargs="*", default=list(CASES))
    ap.add_argument("--quality", default="high")
    ap.add_argument("--json")
    a = ap.parse_args(argv)
    root = Path(a.root).resolve()
    allres = []
    for c in a.cases:
        r = run_case(root, c, a.quality)
        allres.append(r)
        print("\n".join(brief(r)), flush=True)
    if a.json:
        Path(a.json).write_text(json.dumps(allres, indent=1, default=str))


if __name__ == "__main__":
    main()
