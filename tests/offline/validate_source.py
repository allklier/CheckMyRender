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


# generic split screens (make_element_surrogate.py) and the half split (make_source_surrogate.py
# --frames 40 --variants split_clean split_b_acescg split_wrongtake split_b_grade)
GC = ("offline.content", "source.colour", "inputs.source_offset")
AB, ABC = ["A", "B"], ["A", "B", "C"]
GENERIC = {
    **{f"actor_a{a}": (f"actor_a{a}", f"slap_actor_a{a}", AB, {"aspect": 2.39}, None, GC)
       for a in (5, 12, 25, 50, 70)},
    **{f"actor_a{a}_vs_plateA": (f"actor_a{a}", "plateA_only", AB, {"aspect": 2.39}, None,
                                 ("offline.content",)) for a in (5, 25, 70)},
    "actor_refined_a25": ("actor_refined_a25", "slap_actor_a25", AB, {"aspect": 2.39}, None, GC),
    **{f"actor_acescg_a{a}": (f"actor_acescg_a{a}", "slap_actor_a5", AB, {"aspect": 2.39}, None,
                              ("source.colour",)) for a in (2, 3, 5, 10, 25)},
    **{f"refocus_a{a}": (f"refocus_a{a}", f"slap_refocus_a{a}", AB, {"aspect": 2.39}, None, GC)
       for a in (30, 60)},
    "refocus_a60_vs_plateA": ("refocus_a60", "plateA_only", AB, {"aspect": 2.39}, None, ("offline.content",)),
    "refocus_acescg_a60": ("refocus_acescg_a60", "slap_refocus_a60", AB, {"aspect": 2.39}, None, GC),
    "three": ("three", "slap_three", ABC, {"aspect": 2.39}, None, GC),
    "three_vs_plateA": ("three", "plateA_only", ABC, {"aspect": 2.39}, None, ("offline.content",)),
    "three_c_acescg": ("three_c_acescg", "slap_three", ABC, {"aspect": 2.39}, None, GC),
    "wrongshot": ("wrongshot", "slap_actor_a12", AB, {"aspect": 2.39}, None, GC),
    "wrongshot_three": ("wrongshot", "slap_three", ABC, {"aspect": 2.39}, None, GC),
}
HALF = {
    "half_clean": ("split_clean", "split_239", AB, {"aspect": 2.39}, None, GC),
    "half_clean_vs_takeA": ("split_clean", "split_takeA", AB, {"aspect": 2.39}, None, ("offline.content",)),
    "half_b_grade": ("split_b_grade", "split_239", AB, {"aspect": 2.39}, None, GC),
    "half_b_acescg": ("split_b_acescg", "split_239", AB, {"aspect": 2.39}, None, GC),
    "half_wrongplate_b": ("split_wrongtake", "split_239", AB, {"aspect": 2.39}, None, GC),
}
SETS = {"generic": GENERIC, "half": HALF}
for _d in SETS.values():
    CASES.update(_d)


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
    ap.add_argument("--cases", nargs="*")
    ap.add_argument("--set", choices=sorted(SETS), help="run a case set instead of --cases")
    ap.add_argument("--quality", default="high")
    ap.add_argument("--json")
    a = ap.parse_args(argv)
    root = Path(a.root).resolve()
    allres = []
    if a.set:
        cases = list(SETS[a.set])
    else:
        cases = a.cases or [c for c in CASES if not any(c in d for d in SETS.values())]
    for c in cases:
        r = run_case(root, c, a.quality)
        allres.append(r)
        print("\n".join(brief(r)), flush=True)
    if a.json:
        Path(a.json).write_text(json.dumps(allres, indent=1, default=str))


if __name__ == "__main__":
    main()
