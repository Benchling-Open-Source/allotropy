"""Tests for allotropy.anonymize."""

import io
import json
from pathlib import Path
import re
import zipfile

import pytest

from allotropy.anonymize import convert
from allotropy.anonymize.cli import main
from allotropy.anonymize.nudge import DECIMAL, Document, INT, WORD
from allotropy.anonymize.scrub import (
    CONSERVATIVE,
    decode,
    is_zip,
    leaked_terms,
    scrub_bytes,
    Scrubber,
)

GEN5 = (
    Path(__file__).parent
    / "parsers/agilent_gen5/testdata/absorbance/010307_114129_BNCH654563_stdcurve_singleplate01.txt"
)


def _run(argv: list[str]) -> int:
    try:
        main(argv)
    except SystemExit as e:
        return int(e.code or 0)
    return 0


@pytest.fixture
def scrubber() -> Scrubber:
    return Scrubber("seed")


def test_token_keeps_shape_and_is_stable(scrubber: Scrubber) -> None:
    for value in ["jsmith", "J.Smith-2", "ABC 123", "0", "a", "x_y z"]:
        token = scrubber.token(value)
        assert len(token) == len(value)
        assert token != value
        assert token == scrubber.token(value)
        for a, b in zip(value, token, strict=True):
            assert a.isdigit() == b.isdigit()
            assert a.isupper() == b.isupper()
            if not a.isalnum():
                assert a == b


def test_token_differs_by_seed() -> None:
    assert Scrubber("a").token("jsmith") != Scrubber("b").token("jsmith")


def test_hex_token_is_a_guid(scrubber: Scrubber) -> None:
    guid = "6F9619FF-8B86-D011-B42D-00C04FC964FF"
    token = scrubber.hex_token(guid)
    assert re.fullmatch(r"[0-9A-F]{8}-([0-9A-F]{4}-){3}[0-9A-F]{12}", token)
    assert token != guid
    assert token == scrubber.hex_token(guid)


@pytest.mark.parametrize(
    ("text", "gone"),
    [
        ("Path C:\\Users\\jsmith\\Documents\\x.xpt", "jsmith"),
        ("Path c:/users/jsmith/Documents/x.xpt", "jsmith"),
        ("Path /Users/jsmith/Documents/x.xpt", "jsmith"),
        ("Path /home/jsmith/x", "jsmith"),
        ("Share \\\\acme.corp.net\\lab\\x", "acme"),
        ("Share \\\\LABSERVER01\\lab\\x", "LABSERVER01"),
        ("Contact jane.doe@acme.com now", "acme"),
        ("Operator\tjsmith\n", "jsmith"),
        ("Serial Number: SN-48213\n", "48213"),
        ('"User Name","jsmith"\n', "jsmith"),
        ("<Operator>jsmith</Operator>", "jsmith"),
        ('<Run OperatorName="jsmith" />', "jsmith"),
        ("Id 6F9619FF-8B86-D011-B42D-00C04FC964FF", "6F9619FF"),
        ("host 10.20.30.40 up", "10.20.30.40"),
    ],
)
def test_text_rules(scrubber: Scrubber, text: str, gone: str) -> None:
    out, counts = scrubber.scrub_text(text)
    assert gone not in out
    assert sum(counts.values()) >= 1
    assert len(out.splitlines()) == len(text.splitlines())


def test_public_profile_and_plain_text_untouched(scrubber: Scrubber) -> None:
    text = "C:\\Users\\Public\\Documents\\x\nAbsorbance 0.123 at 630 nm\nPlate 1\n"
    assert scrubber.scrub_text(text)[0] == text


def test_conservative_level_leaves_labelled_fields(scrubber: Scrubber) -> None:
    text = "Operator\tjsmith\nPath /Users/jsmith/x\n"
    out, _ = scrubber.scrub_text(text, CONSERVATIVE)
    assert "Operator\tjsmith" in out
    assert "/Users/jsmith" not in out


def test_label_in_a_later_column_is_scrubbed(scrubber: Scrubber) -> None:
    text = "Instrument,PR-9000,Serial Number,SN-48213907,\nOperator,jsmith,Computer,LAB-PC-07\n"
    out, _ = scrubber.scrub_text(text)
    for secret in ("SN-48213907", "jsmith", "LAB-PC-07"):
        assert secret not in out
    assert "PR-9000" in out
    assert len(out.splitlines()) == 2


def test_iso_dates_are_not_nudged() -> None:
    doc = Document.parse("r.csv", b"Run Date,2026-04-12 09:41:07,12\n")
    assert doc is not None
    assert [t.text for t in doc.tokens() if t.kind == INT] == ["12"]


def _nudged_text(text: str) -> str:
    doc = Document.parse("r.csv", text.encode())
    assert doc is not None
    return doc.render(Scrubber("seed", amount=0.05), doc.tokens()).decode()


def test_different_names_stay_different_after_nudging() -> None:
    rows = [f"P,Patient {i:03d},{i}.5" for i in range(1, 9)]
    out = _nudged_text("\n".join(rows) + "\n")
    names = [line.split(",")[1] for line in out.splitlines()]
    assert len(set(names)) == len(names)


def test_headers_and_file_extensions_are_left_alone() -> None:
    text = (
        "Plate Reader Export,,\n"
        "Protocol,C:\\Assays\\ELISA_IL6_v3.prt,\n"
        "Well,Sample,Absorbance 450nm\n"
        "A1,Std 1,2.381\n"
    )
    out = _nudged_text(text)
    assert out.splitlines()[:3] == text.splitlines()[:3]
    assert out.splitlines()[3] != text.splitlines()[3]


def test_same_value_same_token_everywhere(scrubber: Scrubber) -> None:
    a, _ = scrubber.scrub_text("User: jsmith\n")
    b, _ = scrubber.scrub_text("C:\\Users\\jsmith\\x\n")
    token = a.split(": ")[1].strip()
    assert token in b


def test_extra_terms_replaced_case_insensitively_and_checked() -> None:
    s = Scrubber("seed", ["Acme Bio"])
    out, _ = s.scrub_text("Customer ACME BIO and acme bio and Acme Bio.")
    assert "acme bio" not in out.lower()
    assert leaked_terms(s, b"xx ACME bio xx") == ["Acme Bio"]
    assert leaked_terms(s, "acme bio".encode("utf-16-le")) == ["Acme Bio"]
    assert leaked_terms(s, out.encode()) == []


@pytest.mark.parametrize("codec", ["utf-8", "utf-8-sig", "utf-16", "latin-1"])
def test_encodings_and_line_endings_survive(scrubber: Scrubber, codec: str) -> None:
    text = (
        "Operator\tjsmith\r\nCaf\u00e9 value\r\n"
        if codec != "utf-8"
        else "Operator\tjsmith\r\nCafé\r\n"
    )
    if codec == "utf-16":
        data = b"\xff\xfe" + text.encode("utf-16-le")
    else:
        data = text.encode(codec)
    result = scrub_bytes(scrubber, "x.txt", data)
    assert result is not None
    assert b"jsmith" not in result.data.replace(b"\x00", b"")
    decoded = decode(result.data)
    assert decoded is not None
    assert decoded[0].count("\r\n") == 2
    if codec in ("utf-16", "utf-8-sig"):
        assert result.data[:2] in (b"\xff\xfe", b"\xef\xbb")
    assert len(result.data) == len(data)


def test_json_stays_valid_and_types_survive(scrubber: Scrubber) -> None:
    doc = {
        "operator": "jsmith",
        "n": 3,
        "ok": True,
        "x": None,
        "list": [{"owner name": "jd"}],
        "p": "C:\\Users\\jsmith\\a",
    }
    result = scrub_bytes(scrubber, "a.json", json.dumps(doc).encode())
    assert result is not None
    out = json.loads(result.data)
    assert out["n"] == 3 and out["ok"] is True and out["x"] is None
    assert "jsmith" not in result.data.decode()
    assert len(out["operator"]) == len("jsmith")


def test_broken_json_falls_back_to_text_rules(scrubber: Scrubber) -> None:
    result = scrub_bytes(scrubber, "a.json", b'{"p": "/Users/jsmith/a",')
    assert result is not None
    assert b"jsmith" not in result.data


def _office(creator: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr(
            "docProps/core.xml",
            f"<cp:coreProperties xmlns:cp='x'><dc:creator>{creator}</dc:creator>"
            f"<cp:lastModifiedBy>{creator}</cp:lastModifiedBy></cp:coreProperties>",
        )
        z.writestr(
            "docProps/custom.xml",
            "<p><_AuthorEmail>jane@acme.com</_AuthorEmail>MSIP_Label_abc-123_Enabled</p>",
        )
        z.writestr(
            "xl/sharedStrings.xml", "<sst><si><t>C:\\Users\\jsmith\\x</t></si></sst>"
        )
        z.writestr("xl/worksheets/sheet1.xml", "<ws><v>0.123</v></ws>")
    return buf.getvalue()


def test_office_zip_properties_and_strings_scrubbed(scrubber: Scrubber) -> None:
    original = _office("Jane Smith")
    result = scrub_bytes(scrubber, "x.xlsx", original)
    assert result is not None
    with zipfile.ZipFile(io.BytesIO(result.data)) as z:
        assert z.testzip() is None
        assert [i.filename for i in z.infolist()] == [
            i.filename for i in zipfile.ZipFile(io.BytesIO(original)).infolist()
        ]
        everything = b"".join(z.read(i) for i in z.infolist()).decode()
        assert z.read("xl/worksheets/sheet1.xml") == b"<ws><v>0.123</v></ws>"
    for leak in ("Jane", "Smith", "acme", "jsmith", "MSIP_Label_abc"):
        assert leak not in everything


def test_is_zip_rejects_trailing_zip_directory() -> None:
    ole = b"\xd0\xcf\x11\xe0" + b"\x00" * 100 + _office("x")
    assert not is_zip(ole)
    assert is_zip(_office("x"))


def test_binary_is_left_alone(scrubber: Scrubber) -> None:
    assert scrub_bytes(scrubber, "x.bin", b"\x00\x01\x02" * 100) is None
    assert scrub_bytes(scrubber, "x.xls", b"\xd0\xcf\x11\xe0" + b"\x00" * 600) is None


def test_empty_and_tiny_files(scrubber: Scrubber) -> None:
    for data in (b"", b"\n", b"a"):
        result = scrub_bytes(scrubber, "x.txt", data)
        assert result is not None
        assert len(result.data) == len(data)


def test_scrubbing_twice_is_safe(scrubber: Scrubber) -> None:
    once, _ = scrubber.scrub_text("Operator\tjsmith\nC:\\Users\\jsmith\\x\n")
    twice, _ = scrubber.scrub_text(once)
    assert "jsmith" not in twice


def test_collect_files_skips_what_it_should(tmp_path: Path) -> None:
    root = tmp_path / "in"
    (root / "a" / "b").mkdir(parents=True)
    (root / ".hidden").mkdir()
    (root / "out").mkdir()
    (root / "a" / "one.txt").write_text("1")
    (root / "a" / "b" / "one.txt").write_text("2")
    (root / ".hidden" / "x.txt").write_text("x")
    (root / ".DS_Store").write_text("x")
    (root / "out" / "mine.txt").write_text("x")
    (root / "big.txt").write_bytes(b"x" * 2_000_000)
    (root / "link.txt").symlink_to(root / "a" / "one.txt")
    (root / "loop").symlink_to(root)
    files, skipped = convert.collect_files(root, (root / "out").resolve(), 1_000_000)
    assert [p.relative_to(root).as_posix() for p in files] == [
        "a/b/one.txt",
        "a/one.txt",
    ]
    assert {p for p, _ in skipped} == {"big.txt", "link.txt", "loop"}


def test_reason_key_groups_by_shape() -> None:
    a = convert.Outcome(
        ok=False, vendor="V", error_type="E", error="Bad value 'x1' at row 12"
    )
    b = convert.Outcome(
        ok=False, vendor="V", error_type="E", error="Bad value 'zz' at row 99"
    )
    assert convert.reason_key(a) == convert.reason_key(b)


def test_timeout_is_a_result(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import time

    import allotropy.parser_factory

    monkeypatch.setattr(
        allotropy.parser_factory, "discover_vendor", lambda _: time.sleep(10)
    )
    f = tmp_path / "slow.txt"
    f.write_text("x")
    start = time.monotonic()
    outcome = convert.convert_one(str(f), None, None, 1, None)
    assert time.monotonic() - start < 5
    assert not outcome.ok and outcome.error_type == "Timeout"


@pytest.mark.parametrize(
    "data", [b"", b"\x00\xff" * 500, b"just some words\n", b"a,b\n1,2\n"]
)
def test_garbage_is_a_failure_not_a_crash(tmp_path: Path, data: bytes) -> None:
    f = tmp_path / "g.csv"
    f.write_bytes(data)
    outcome = convert.convert_one(str(f), None, None, 30, None)
    assert not outcome.ok
    assert outcome.error_type


def test_end_to_end(tmp_path: Path) -> None:
    src = tmp_path / "in"
    (src / "plates").mkdir(parents=True)
    good = GEN5.read_text(errors="replace")
    (src / "plates" / "good.txt").write_text(good)
    # A broken export that also names a person and a machine.
    broken = "Software Version\t3.12.08\nOperator\tjsmith\nExperiment File Path:\tC:\\Users\\jsmith\\Documents\\acme_run.xpt\nPlate Number\tPlate 1\n"
    (src / "plates" / "broken.txt").write_text(broken)
    (src / "plates" / "notes.pdf").write_bytes(b"%PDF-1.4\n\x00\x01\x02")
    out = tmp_path / "out"
    result = _run(
        [str(src), "--out", str(out), "-j", "2", "--redact", "acme_run", "--seed", "t"]
    )
    assert result == 0
    private = (out / "private" / "report.csv").read_text()
    assert f"plates/good.txt,{len(good.encode())}" in private.replace("\r", "")
    shared = sorted(p.name for p in (out / "shareable").iterdir())
    assert "report.md" in shared
    for p in (out / "shareable").rglob("*"):
        if p.is_file():
            body = p.read_bytes()
            assert b"jsmith" not in body
            assert b"acme_run" not in body.lower()
    # only failures are anonymized by default, and the good file is not in there
    assert not any("good" in p.name for p in (out / "shareable").rglob("*"))
    assert "notes.pdf" not in (out / "shareable" / "report.md").read_text()


def test_refuses_a_non_empty_out_dir(tmp_path: Path) -> None:
    src = tmp_path / "in"
    src.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    (out / "keep.txt").write_text("x")
    result = _run([str(src), "--out", str(out)])
    assert result != 0
    assert (out / "keep.txt").read_text() == "x"


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("InstrumentSerialNumber", True),
        ("Serial #", True),
        ("User Name", True),
        ("operator_name", True),
        ("Logged in user", True),
        ("Created by", True),
        ("AssignedQuantity", False),
        ("Absorbance", False),
        ("Sample", False),
        ("Opposite", False),
        ("Siteless", False),
    ],
)
def test_labels_match_whole_words(key: str, *, expected: bool) -> None:
    from allotropy.anonymize.scrub import is_label

    assert is_label(key) is expected


def test_placeholder_values_are_not_replaced(scrubber: Scrubber) -> None:
    text = "User Name = NA\nBarcode\t-\nOperator: None\nSerial Number\t\n<Owner>n/a</Owner>\n"
    assert scrubber.scrub_text(text)[0] == text


def test_assigned_quantity_is_untouched(scrubber: Scrubber) -> None:
    text = "<AssignedQuantity>40.0</AssignedQuantity>\n"
    assert scrubber.scrub_text(text)[0] == text


def test_fingerprint_ignores_strings_but_not_numbers() -> None:
    a = {"x": [1, 2.5, {"name": "alice"}], "n": float("nan")}
    assert convert.fingerprint(a) == convert.fingerprint(
        {"x": [1, 2.5, {"name": "bob"}], "n": float("nan")}
    )
    assert convert.fingerprint(a) != convert.fingerprint(
        {"x": [1, 2.6, {"name": "alice"}], "n": float("nan")}
    )
    assert convert.fingerprint(a) != convert.fingerprint(
        {"x": [1, 2.5], "n": float("nan")}
    )
    assert convert.fingerprint(a) != convert.fingerprint(
        {"x": [1, 2.5, {"nam": "alice"}], "n": float("nan")}
    )


@pytest.mark.parametrize(
    "option", [["--vendor", "NOT_A_VENDOR"], ["--encoding", "not-a-codec"]]
)
def test_bad_options_are_rejected_before_any_work(
    tmp_path: Path, option: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    src = tmp_path / "in"
    src.mkdir()
    (src / "a.txt").write_text("x")
    out = tmp_path / "out"
    result = _run([str(src), "--out", str(out), *option])
    assert result != 0
    assert "Unrecognized" in capsys.readouterr().err
    assert not out.exists()


def test_a_stray_angle_bracket_does_not_hide_a_later_element(
    scrubber: Scrubber,
) -> None:
    text = "LOD <0.5 mg\nsome more text\n<Operator>jsmith</Operator>\n"
    assert "jsmith" not in scrubber.scrub_text(text)[0]
    text = "limit <LOQ and then\n<Operator>jsmith</Operator>\n"
    assert "jsmith" not in scrubber.scrub_text(text)[0]


@pytest.fixture
def perturber() -> Scrubber:
    return Scrubber("seed", amount=0.02)


@pytest.mark.parametrize(
    "token",
    ["0.557", "68.7", "-1.250", "+3.10", "12.00", "0.001", "1.5e-3", "007.50", "100.0"],
)
def test_nudged_decimals_keep_their_shape(perturber: Scrubber, token: str) -> None:
    new = perturber.nudge_decimal(token)
    assert new != token
    assert new == perturber.nudge_decimal(token)
    assert new[0] == token[0] if token[0] in "+-" else True
    assert len(new.split(".")[1].split("e")[0]) == len(
        token.split(".")[1].split("e")[0]
    )
    assert ("e" in new) == ("e" in token)
    assert (
        abs(float(new) - float(token))
        <= abs(float(token)) * 0.02
        + 10 ** -len(token.split(".")[1].split("e")[0]) * 1.01
    )


@pytest.mark.parametrize("token", ["0.0", "630", "3.12.08", "1.2.3.4", "abc", "1,5"])
def test_nudge_leaves_everything_else_alone(perturber: Scrubber, token: str) -> None:
    assert perturber.nudge_decimal(token) == token


def test_nudging_is_off_without_an_amount(scrubber: Scrubber) -> None:
    assert scrubber.scrub_text("Value 0.557\n")[0] == "Value 0.557\n"


def test_shape_fingerprint_ignores_values_but_not_types() -> None:
    a = {"x": [1, 2.5], "n": float("nan")}
    same_shape = {"x": [1, 2.6], "n": float("nan")}
    other_type = {"x": [1.0, 2.5], "n": float("nan")}
    assert convert.fingerprint(a, exact=False) == convert.fingerprint(
        same_shape, exact=False
    )
    assert convert.fingerprint(a, exact=False) != convert.fingerprint(
        other_type, exact=False
    )
    assert convert.fingerprint(a) != convert.fingerprint(same_shape)


@pytest.mark.parametrize("token", ["630", "5", "-12", "007", "100000", "1"])
def test_nudged_whole_numbers_stay_whole(perturber: Scrubber, token: str) -> None:
    new = perturber.nudge_int(token)
    assert new != token
    assert new == perturber.nudge_int(token)
    assert re.fullmatch(r"-?\d+", new)
    assert (new.startswith("-")) == (token.startswith("-"))
    assert len(new) == len(token) or token[0] != "0"
    assert int(new) != 0 or token.startswith("-")


def test_zero_and_non_integers_are_not_nudged(perturber: Scrubber) -> None:
    for token in ["0", "1.5", "abc", ""]:
        assert perturber.nudge_int(token) == token


@pytest.mark.parametrize("word", ["Sample", "BNCH654563", "ABS", "mockBCA", "Plate01"])
def test_nudged_words_keep_length_and_kind(perturber: Scrubber, word: str) -> None:
    new = perturber.nudge_word(word)
    assert new != word and len(new) == len(word)
    assert new == perturber.nudge_word(word)
    for a, b in zip(word, new, strict=True):
        assert a.isdigit() == b.isdigit()
        assert a.isupper() == b.isupper()


def _tokens(text: str, name: str = "x.txt") -> list[tuple[str, str]]:
    doc = Document.parse(name, text.encode())
    assert doc is not None
    return [(t.kind, t.text) for t in doc.tokens()]


def test_tokens_skip_times_dates_versions_and_keywords() -> None:
    found = _tokens(
        "Plate 1 at 9:00:04 on 10/10/2022 Software Version 3.12 v3.12.08 NaN null,0.557,630,A1\n"
    )
    assert (DECIMAL, "0.557") in found and (INT, "630") in found and (INT, "1") in found
    assert (WORD, "Plate") in found and (WORD, "Software") in found
    texts = [t for _, t in found]
    for skipped in [
        "9:00:04",
        "10",
        "2022",
        "3.12",
        "3.12.08",
        "NaN",
        "null",
        "A1",
        "v3",
    ]:
        assert skipped not in texts


def test_json_tokens_skip_keys_and_literals() -> None:
    found = _tokens(
        '{"operator name": "Alice Smith", "n": 3, "x": 1.5, "ok": true, "z": null}',
        "a.json",
    )
    assert (
        (WORD, "Alice") in found and (INT, "3") in found and (DECIMAL, "1.5") in found
    )
    texts = [t for _, t in found]
    assert "operator" not in texts and "true" not in texts and "null" not in texts


def test_xml_tokens_skip_markup() -> None:
    found = _tokens(
        '<Run id="abc"><Sample>Alpha</Sample><Value>0.25</Value></Run>', "a.xml"
    )
    assert (WORD, "Alpha") in found and (DECIMAL, "0.25") in found
    assert "Sample" not in [t for _, t in found]
    assert "Run" not in [t for _, t in found]


def test_render_changes_only_the_chosen_tokens(perturber: Scrubber) -> None:
    text = "Sample\tAlpha\t0.557\t630\n"
    doc = Document.parse("x.txt", text.encode("utf-16"))
    assert doc is not None
    tokens = doc.tokens()
    only = [t for t in tokens if t.kind == DECIMAL]
    out = doc.render(perturber, only).decode("utf-16")
    assert (
        out.startswith("Sample\tAlpha\t")
        and out.endswith("\t630\n")
        and "0.557" not in out
    )
    assert doc.render(perturber, []).decode("utf-16") == text


def test_zip_only_nudges_shared_strings_and_sheet_decimals(perturber: Scrubber) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("xl/sharedStrings.xml", "<sst><si><t>Alpha 5</t></si></sst>")
        z.writestr(
            "xl/worksheets/sheet1.xml",
            '<ws><c t="s"><v>5</v></c><c><v>0.5</v></c></ws>',
        )
        z.writestr("xl/workbook.xml", "<wb>Beta 7</wb>")
    doc = Document.parse("x.xlsx", buf.getvalue())
    assert doc is not None
    found = [(t.kind, t.text) for t in doc.tokens()]
    assert (
        (WORD, "Alpha") in found and (INT, "5") in found and (DECIMAL, "0.5") in found
    )
    assert ("int", "5") in found and len(
        [f for f in found if f[0] == INT]
    ) == 1  # not the sheet's string index
    assert not any(t == "Beta" for _, t in found)
    out = doc.render(perturber, doc.tokens())
    with zipfile.ZipFile(io.BytesIO(out)) as z:
        assert z.read("xl/workbook.xml") == b"<wb>Beta 7</wb>"
        assert b"<v>5</v>" in z.read("xl/worksheets/sheet1.xml")
        assert z.testzip() is None


def test_end_to_end_nudges_what_the_parser_accepts(tmp_path: Path) -> None:
    src = tmp_path / "in"
    src.mkdir()
    broken = (
        "Software Version\t3.12.08\nOperator\tjsmith\nPlate Number\tPlate 1\n"
        "Value\t0.557\t0.560\nSampleName\tAlphaOne\n"
    )
    (src / "broken.txt").write_text(broken)
    out = tmp_path / "out"
    result = _run([str(src), "--out", str(out), "--seed", "t"])
    assert result == 0
    copy = next(p for p in (out / "shareable").iterdir() if p.suffix == ".txt")
    body = copy.read_text()
    assert "jsmith" not in body and "3.12.08" in body
    assert "0.557" not in body or "AlphaOne" not in body
    assert "nudged" in (out / "private" / "report.csv").read_text()


def test_nudge_zero_leaves_values_alone(tmp_path: Path) -> None:
    src = tmp_path / "in"
    src.mkdir()
    (src / "broken.txt").write_text("Operator\tjsmith\nValue\t0.557\n")
    out = tmp_path / "out"
    result = _run([str(src), "--out", str(out), "--nudge", "0"])
    assert result == 0
    copy = next(p for p in (out / "shareable").iterdir() if p.suffix == ".txt")
    assert "0.557" in copy.read_text() and "jsmith" not in copy.read_text()


def test_finding_values_in_a_large_file_stays_linear() -> None:
    import time

    doc = json.dumps(
        [{f"k{i}": {"a b": f"Name {i}", "v": i / 7, "n": i}} for i in range(20000)]
    ).encode()
    xml = (
        "<r>"
        + "".join(
            f'<c id="{i}"><v>{i / 7:.3f}</v><t>Name {i}</t></c>' for i in range(20000)
        )
        + "</r>"
    )
    start = time.monotonic()
    for name, data in (("a.json", doc), ("a.xml", xml.encode())):
        document = Document.parse(name, data)
        assert document is not None
        tokens = document.tokens()
        assert len(tokens) > 50000
        document.render(Scrubber("s", amount=0.05), tokens)
    assert time.monotonic() - start < 10
