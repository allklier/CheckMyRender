"""Spatial waivers (D17 + bbox locator): region matching, region fingerprint distance, category
regions, file versions. No media: fingerprints are faked."""
import datetime

import jsonschema
import pytest

from cmr import waivers
from cmr.config import ConfigError
from cmr.model import Finding, Severity
from cmr.schemas import PROFILE_SCHEMA

TODAY = datetime.date(2026, 11, 30)
S = dict(waivers.DEFAULTS)
HD, UHD = [1920, 1080], [3840, 2160]
CELLS = [list(range(72))] * 2


def rfp(values=CELLS, frames=(30, 40), crop=(888, 469, 64, 64), raster=HD):
    t, a, v = waivers.REGION
    return {"type": t, "algorithm": a, "version": v, "frames": list(frames), "crop": list(crop),
            "raster": list(raster), "values": [list(x) for x in values]}


def waiver(wid="W0001", bbox=(900, 500, 40, 4), raster=HD, **kw):
    w = {"id": wid, "check_id": "comp.dark_fringe", "stream": 0, "frame_start": 30,
         "frame_end": 40, "bbox": list(bbox), "fingerprint": rfp(), "reason": "ok", **kw}
    if raster:
        w["raster"] = list(raster)
    return w


def finding(bbox=(900, 500, 40, 4), raster=HD, a=30, b=40, sev=Severity.WARN,
            check="comp.dark_fringe"):
    ev = {"bbox": list(bbox or ()), "score": 0.8, **({"raster": list(raster)} if raster else {})}
    return Finding(check, sev, "dark fringe", stream=0, frame_start=a, frame_end=b,
                   evidence=[ev] if bbox else [])


def run(findings, ws, current=CELLS, s=S):
    state = {}
    waivers.apply(findings, ws, lambda w: rfp(current, w["fingerprint"]["frames"]), s, TODAY,
                  state)
    return waivers.summary("w.yaml", ws, state, TODAY)


@pytest.mark.smoke
def test_same_region_same_content_is_waived_and_listed_with_bbox():
    f = finding()
    summ = run([f], [waiver()])
    assert f.severity == Severity.PASS and f.waiver_ref == "W0001" and f.waiver["distance"] == 0
    assert f.waiver["tolerance"] == S["region_max_rms"]
    (e,) = summ["applied"]
    assert e["bbox"] == [900, 500, 40, 4] and e["raster"] == HD


def test_bbox_helpers():
    assert waivers.bbox_of([{"bbox": [1, 2, 3, 4], "raster": [10, 20]}]) == ([1, 2, 3, 4], [10, 20])
    assert waivers.bbox_of([{"bbox": [1, 2, 3, 4]}]) == ([1, 2, 3, 4], None)
    for bad in ([1, 2, 0, 4], [-1, 2, 3, 4], [1, 2, 3], [1.0, 2, 3, 4], "1,2,3,4", [True, 2, 3, 4]):
        assert waivers.bbox_of([{"bbox": bad}]) == (None, None), bad
    assert waivers.bbox_of([]) == (None, None) and waivers.bbox_of(None) == (None, None)
    assert waivers.scale_box([900, 500, 40, 4], HD, UHD) == [1800, 1000, 80, 8]
    assert waivers.scale_box([1, 1, 1, 1], UHD, HD) == [0, 0, 1, 1]     # outward, never empty
    assert waivers.scale_box([5, 5, 5, 5], None, HD) == [5, 5, 5, 5]
    assert waivers.overlap([0, 0, 10, 10], [0, 0, 10, 10]) == 1.0
    assert waivers.overlap([5, 0, 10, 10], [0, 0, 10, 10]) == 0.5        # containment of inner
    assert waivers.overlap([0, 0, 4, 4], [0, 0, 100, 100]) == 1.0        # small inside big
    assert waivers.overlap([0, 0, 100, 100], [0, 0, 10, 10]) == 0.01     # big around small
    assert waivers.overlap([20, 0, 10, 10], [0, 0, 10, 10]) == 0.0
    assert waivers.overlap([12, 0, 4, 4], [0, 0, 10, 10], pad=8) == 1.0


def test_region_crop_min_size_padding_and_borders():
    assert waivers.region_crop([900, 500, 40, 4], HD) == [884, 470, 72, 64]   # +16 px, then >= 64
    assert waivers.region_crop([100, 100, 200, 100], HD) == [84, 84, 232, 132]  # bbox + 16 px
    assert waivers.region_crop([0, 0, 4, 4], HD) == [0, 0, 64, 64]          # clamped at a corner
    assert waivers.region_crop([1916, 1076, 4, 4], HD) == [1856, 1016, 64, 64]
    assert waivers.region_crop([0, 0, 1920, 1080], HD) == [0, 0, 1920, 1080]
    assert waivers.region_crop([2, 2, 4, 4], [40, 30]) == [0, 0, 40, 30]     # raster < minimum


def test_jitter_within_pad_matches_moved_or_grown_finding_does_not():
    f = finding(bbox=(903, 497, 40, 4))                   # a few px off: inside the 8 px pad
    run([f], [waiver()])
    assert f.waiver_ref == "W0001"
    g = finding(bbox=(1200, 500, 40, 4))                  # elsewhere in the picture
    summ = run([g], [waiver()])
    assert g.severity == Severity.WARN and g.waiver is None and summ["stale"]
    h = finding(bbox=(880, 480, 400, 200))                # grew far beyond the waived box
    run([h], [waiver()])
    assert h.waiver is None and h.severity == Severity.WARN


def test_min_overlap_setting():
    f = finding(bbox=(930, 500, 40, 4))           # 18 of 40 columns inside box + 8 px pad: 0.45
    run([f], [waiver()])
    assert f.waiver is None
    g = finding(bbox=(930, 500, 40, 4))
    run([g], [waiver()], s={**S, "region_min_overlap": 0.4})
    assert g.waiver_ref == "W0001"


def test_finding_without_bbox_never_matches_a_bbox_waiver():
    f = finding(bbox=None)
    run([f], [waiver()])
    assert f.waiver is None


def test_bbox_from_another_raster_is_scaled():
    f = finding(bbox=(1800, 1000, 80, 8), raster=UHD)     # same place on a UHD render
    run([f], [waiver()])
    assert f.waiver_ref == "W0001"
    g = finding(bbox=(900, 500, 40, 4), raster=UHD)       # HD numbers on UHD = another place
    run([g], [waiver()])
    assert g.waiver is None
    h = finding(bbox=(900, 500, 40, 4), raster=None)      # no raster on one side: as is
    run([h], [waiver()])
    assert h.waiver_ref == "W0001"


def test_region_distance_ignores_level_and_flags_change():
    base = list(range(72))
    assert waivers.region_distance([base], [[v + 7 for v in base]]) == 0      # level shift
    one = base[:]
    one[10] += 72                                       # one cell 72 codes brighter
    d = waivers.region_distance([base], [one])
    assert d == pytest.approx(8.43, abs=0.01)   # sqrt((71^2 + 71) / 72)
    assert waivers.region_distance([base], [base[:10]]) is None
    f = finding()
    run([f], [waiver()], current=[one, one])
    assert f.severity == Severity.WARN and f.waiver["status"] == "content_changed"
    assert f.waiver["distance"] == d and f.waiver["tolerance"] == 3.0
    small = base[:]
    small[10] += 20                                     # RMS 2.34: within 3.0
    g = finding()
    run([g], [waiver()], current=[small, small])
    assert g.waiver_ref == "W0001"


def test_category_region():
    cat = waivers.make_category("W0002", "comp.dark_fringe", "warn", "window frame", TODAY,
                                region=[850, 450, 200, 100], raster=HD)
    inside, outside, nobox = finding(), finding(bbox=(100, 100, 40, 4)), finding(bbox=None)
    uhd = finding(bbox=(1800, 1000, 80, 8), raster=UHD)
    summ = run([inside, outside, nobox, uhd], [cat])
    assert inside.waiver_ref == uhd.waiver_ref == "W0002"
    assert outside.waiver is None and nobox.waiver is None
    (e,) = summ["applied"]
    assert e["region"] == [850, 450, 200, 100] and e["raster"] == HD and e["count"] == 2
    fail = finding(sev=Severity.FAIL)                   # the ceiling still applies
    run([fail], [cat])
    assert fail.waiver is None


def test_category_region_validation():
    mk = lambda **kw: waivers.make_category("W1", kw.pop("cid", "comp.dark_fringe"), "warn", "r",
                                             TODAY, **kw)
    with pytest.raises(ValueError, match="picture checks"):
        mk(cid="audio.clipping", region=[0, 0, 1, 1])
    with pytest.raises(ValueError, match="region"):
        mk(region=[0, 0, 0, 1])
    with pytest.raises(ValueError, match="raster needs a region"):
        mk(raster=HD)
    with pytest.raises(ValueError, match="raster"):
        mk(region=[0, 0, 1, 1], raster=[0, 10])
    assert mk(cid="video.blanking", region=[0, 0, 9, 9])["region"] == [0, 0, 9, 9]
    assert waivers.media_kind("comp.dark_fringe") == "video"


def test_file_versions(tmp_path):
    p = tmp_path / "w.yaml"
    old = {"id": "W0001", "check_id": "video.black_runs", "stream": 0, "frame_start": 1,
           "frame_end": 2, "fingerprint": {}, "reason": "r"}
    waivers.save(p, [old])
    assert "waiver_version: 1" in p.read_text() and waivers.load(p) == [old]
    cat = waivers.make_category("W0002", "video.blanking", "warn", "r", TODAY)
    waivers.save(p, [old, cat])
    assert "waiver_version: 2" in p.read_text()
    reg = waivers.make_category("W0003", "comp.dark_fringe", "warn", "r", TODAY, region=[1, 2, 3, 4])
    waivers.save(p, [old, cat, reg, waiver("W0004")])
    assert "waiver_version: 3" in p.read_text() and len(waivers.load(p)) == 4
    # an older build would ignore the region and waive the whole check: version 2 refuses it
    p.write_text(p.read_text().replace("waiver_version: 3", "waiver_version: 2"))
    with pytest.raises(ConfigError, match="need waiver_version: 3"):
        waivers.load(p)
    bad = tmp_path / "b.yaml"
    waivers.save(bad, [waiver(bbox=(1, 2, 3))])
    with pytest.raises(ConfigError, match="bbox"):
        waivers.load(bad)


def test_make_waiver_records_bbox_only_with_a_region_fingerprint():
    fd = {"check_id": "comp.dark_fringe", "stream": 0, "frame_start": 30, "frame_end": 40,
          "evidence": [{"bbox": [900, 500, 40, 4], "raster": HD}], "message": "m"}
    w = waivers.make_waiver("W0001", fd, rfp(), "r", TODAY)
    assert w["bbox"] == [900, 500, 40, 4] and w["raster"] == HD and waivers.is_spatial(w)
    whole = {"type": "video_dhash", "algorithm": "dhash64-luma9x8-box", "version": 2}
    assert "bbox" not in waivers.make_waiver("W0002", fd, whole, "r", TODAY)


def test_profile_schema_accepts_region_settings():
    prof = {"profile_version": 1, "name": "x", "checks": {}, "waivers": {"region_min_overlap": 0.6, "region_pad_px": 4,
                                                    "region_max_rms": 2.5}}
    jsonschema.validate(prof, PROFILE_SCHEMA)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**prof, "waivers": {"region_min_overlap": 0}}, PROFILE_SCHEMA)
