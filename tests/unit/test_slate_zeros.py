"""D27 addendum 2, slate fonts with narrow zeros: zeros read as O or doubled (`DWA_0O67_O60`,
`vOO05`) are `confusable` (INFO "check by eye"), a confident other value stays a mismatch; the
re-read of id/integer/regex fields (reader.reread_fields) replaces the page read when it is
more confident and both reads go into the evidence. Canned TSV (fake reader), no media."""
import pytest

from cmr.checks.slate import template
from cmr.checks.slate.compare import compare, compare_regex, zero_variants
from cmr.model import Severity
from slate_tsv import FIELDS, words
from test_slate_ocr import PARAMS, TPL_PATH, fake_ocr, make_ctx, run_check  # noqa: F401 (fixture)


@pytest.mark.smoke
@pytest.mark.parametrize("exp, read, ftype, status", [
    ("XYZ_067_060", "XYZ_0O67_O60", "title", "confusable"),       # doubled + O for 0
    ("XYZ_002_148_v005_am", "XYZ_O002_148_vOO05_am", "title", "confusable"),
    ("XYZ_067_060", "XYZ_0O67_O60", "id", "confusable"),
    ("5", "vOO05", "integer", "match"),                            # digit groups only
    ("101", "1O1", "integer", "confusable"),
    ("XYZ_010_020", "XYZ_010_030", "title", "mismatch"),           # another shot: still a mismatch
    ("XYZ_010", "XYZ_0100", "id", "mismatch"),                     # digit zeros are exact
    ("XYZ_10_020", "XYZ_100_020", "title", "mismatch"),
    ("8", "vOO7", "integer", "mismatch"),
])
def test_narrow_zero_compare(exp, read, ftype, status):
    assert compare(exp, read, ftype).status == status


@pytest.mark.smoke
def test_zero_variants_and_regex():
    assert zero_variants("vOO05") == ["v05", "v005", "v0005"]
    assert zero_variants("XYZ_100") == [] and zero_variants("") == []
    pat = r"XYZ_002_148_v005_[a-z]{2,3}"
    assert compare_regex(pat, "XYZ_002_148_v005_am").status == "match"
    r = compare_regex(pat, "XYZ_O002_148_vOO05_am")
    assert r.status == "confusable" and r.positions == [5, 15, 16]
    # an O in the artist suffix may stay a letter while a zero run is fixed
    assert compare_regex(r"XYZ_002_v008_[a-z]{2,3}", "XYZ_002_vO08_jo").status == "confusable"
    assert compare_regex(pat.replace("v005", "v006"), "XYZ_O002_148_vOO05_am").status == "mismatch"
    assert len(zero_variants("O" * 40)) <= 64


def test_template_reread_defaults(tmp_path):
    p = tmp_path / "t.yaml"
    p.write_text("template_version: 1\nfields:\n"
                 "  SHOT: {type: title}\n  SHOT2: {type: title, reread: true}\n"
                 "  VERSION: {type: integer}\n  FILE: {expect_regex: 'x'}\n  ID: {type: id}\n"
                 "  NOTE: {}\n  OFF: {type: id, reread: false}\n  OWN: {type: id, charset: '0123456789'}\n")
    t = template.load(str(p))
    assert t.reread_charset("SHOT") is None and t.reread_charset("NOTE") is None
    assert t.reread_charset("OFF") is None
    assert t.reread_charset("VERSION") == "0123456789/vV "
    assert t.reread_charset("FILE").endswith("_- ") and "O" in t.reread_charset("FILE")
    assert t.reread_charset("SHOT2") == t.reread_charset("ID") == t.reread_charset("FILE")
    assert t.reread_charset("OWN") == "0123456789 "


def _ad(text, conf):
    """A re-read result for the AD-ID box: one word."""
    return [(text, conf, 10, 10, 11 * len(text), 18)]


@pytest.mark.smoke
def test_reread_replaces_the_page_read(fake_ocr, tmp_path):
    """The AD-ID (type id) is re-read from its box with the id whitelist; the re-read is used
    whenever it read text (also at a lower confidence: measured better), the page read is kept
    for the evidence; an empty re-read keeps the page read."""
    page = [(l, "ABCD1234S67H" if l == "AD-ID" else v) for l, v in FIELDS]
    fake_ocr[1] = fake_ocr[148] = words(page, conf={"ABCD1234S67H": 35})
    fake_ocr[("reread", 1, "ADID")] = fake_ocr[("reread", 148, "ADID")] = _ad("ABCD1234567H", 90)
    chk, ctx = make_ctx(tmp_path, "slate.present", PARAMS)
    run_check(chk, ctx)
    from cmr.checks.slate import reader
    sr = reader.read(ctx, chk.template(ctx), ctx.params)
    fr = sr.best("AD-ID")
    assert (fr.text, fr.source, fr.alt) == ("ABCD1234567H", "reread",
                                            {"source": "page", "text": "ABCD1234S67H", "conf": 35.0})
    rr = [c for c in fake_ocr["rereads"] if c[0] == "reread"]
    assert {c[1] for c in rr} >= {"slate_1_reread4_ADID", "slate_148_reread4_ADID"}
    assert all(c[2] and "O" in c[2] and c[2].endswith(" ") for c in rr)      # id whitelist
    crops = [a for a in fake_ocr["rereads"] if a[0] != "reread"]
    assert any("crop=" in x and "flags=lanczos" in x for a in crops for x in a)
    # a less confident re-read is still used
    reader._CACHE.clear()
    fake_ocr[("reread", 1, "ADID")] = fake_ocr[("reread", 148, "ADID")] = _ad("ABCD1234567H", 20)
    fr = reader.read(ctx, chk.template(ctx), ctx.params).best("AD-ID")
    assert (fr.text, fr.source, fr.alt["conf"]) == ("ABCD1234567H", "reread", 35.0)
    # an uncertain re-read does not replace a confident page read
    reader._CACHE.clear()
    page_ok = [(l, "ABCD1234567H" if l == "AD-ID" else v) for l, v in FIELDS]
    fake_ocr[1] = fake_ocr[148] = words(page_ok, conf={"ABCD1234567H": 80})
    fake_ocr[("reread", 1, "ADID")] = fake_ocr[("reread", 148, "ADID")] = _ad("ABCD1234S67H", 40)
    fr = reader.read(ctx, chk.template(ctx), ctx.params).best("AD-ID")
    assert (fr.text, fr.source, fr.alt["source"], fr.alt["conf"]) == ("ABCD1234567H", "page", "reread", 40.0)
    fake_ocr[1] = fake_ocr[148] = words(page, conf={"ABCD1234S67H": 35})
    # nothing re-read: the page read stays
    reader._CACHE.clear()
    del fake_ocr[("reread", 1, "ADID")], fake_ocr[("reread", 148, "ADID")]
    fr = reader.read(ctx, chk.template(ctx), ctx.params).best("AD-ID")
    assert (fr.text, fr.source, fr.alt) == ("ABCD1234S67H", "page", None)
    # switched off by the profile param: no re-read at all
    reader._CACHE.clear()
    fake_ocr["rereads"].clear()
    reader.read(ctx, chk.template(ctx), {**ctx.params, "reread": False})
    assert fake_ocr["rereads"] == []


def test_content_evidence_names_both_reads(fake_ocr, tmp_path):
    """A confident wrong AD-ID after the re-read still FAILs; the evidence has both reads."""
    from test_slate_content import ctx_for, kinds
    page = [(l, "ABCD1234568H" if l == "AD-ID" else v) for l, v in FIELDS]
    fake_ocr[1] = fake_ocr[148] = words(page, conf={"ABCD1234568H": 50})
    fake_ocr[("reread", 1, "ADID")] = fake_ocr[("reread", 148, "ADID")] = _ad("ABCD1234568H", 91)
    chk, ctx = ctx_for(tmp_path, "slate.content")
    f = kinds(run_check(chk, ctx))["AD-ID"]
    assert f.severity == Severity.FAIL
    assert f.evidence[0]["read"] == "reread" and f.evidence[0]["other_read"]["conf"] == 50.0


def test_consistency_zero_doubling_on_either_frame_is_confusable(fake_ocr, tmp_path):
    late = [(l, "ABCD0O1234567H" if l == "AD-ID" else v) for l, v in FIELDS]
    early = [(l, "ABCD01234567H" if l == "AD-ID" else v) for l, v in FIELDS]
    for a, b in ((early, late), (late, early)):
        fake_ocr[1], fake_ocr[148] = words(a), words(b)
        from cmr.checks.slate import reader
        reader._CACHE.clear()
        chk, ctx = make_ctx(tmp_path, "slate.consistency", PARAMS)
        (f,) = run_check(chk, ctx)
        assert f.severity == Severity.INFO and "confusable" in f.message
