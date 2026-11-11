from io import BytesIO

from allotropy.parsers.chemometec_nucleoview.nucleoview_reader import NucleoviewReader

TAB_EXPORT = (
    b"Source ID:\t99999999-00009\r\n"
    b"Sample ID:\tsample 1\r\n"
    b"Viability (%):\t83.0\r\n"
    b"Dilution Factor:\t10\r\n"
    b"Status:\tWarning: Foreign object detected\r\n"
)

SEMICOLON_EXPORT = (
    b"Viability and Cell Count Assay - example; ;\r\n"
    b"Image;20231120-0012-c-cellsABCD;\r\n"
    b"Viability (%);68.2;\r\n"
    b"Login ID;admin\r\n"
    b"\r\n"
    b"//[ECEC5A41]\r\n"
)


def test_read_tab_export_keeps_last_line() -> None:
    df = NucleoviewReader.read(BytesIO(TAB_EXPORT))

    assert list(df.columns) == [
        "Sample ID",
        "Viability (%)",
        "Dilution Factor",
        "Status",
    ]
    assert df.iloc[0]["Status"] == "Warning: Foreign object detected"


def test_read_semicolon_export_drops_checksum_line() -> None:
    df = NucleoviewReader.read(BytesIO(SEMICOLON_EXPORT))

    assert list(df.columns) == ["Image", "Viability (%)", "Login ID"]
    assert df.iloc[0]["Login ID"] == "admin"
