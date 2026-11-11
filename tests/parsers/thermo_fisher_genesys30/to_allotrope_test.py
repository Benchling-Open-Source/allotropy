from io import BytesIO
from pathlib import Path

from allotropy.parser_factory import Vendor
from allotropy.testing.utils import get_testdata_dir
from allotropy.to_allotrope import allotrope_from_io
from tests.to_allotrope_test import ParserTest

VENDOR_TYPE = Vendor.THERMO_FISHER_GENESYS30
TESTDATA = get_testdata_dir(__file__)


class TestParser(ParserTest):
    VENDOR = VENDOR_TYPE


def test_measurement_time_keeps_day_month_order_and_seconds() -> None:
    # The scan name encodes the time as YYYYMMDD_HHMMSS. Use a day of the month that is
    # 12 or less, so that swapping day and month would still give a valid date.
    file_name = "thermo_fisher_genesys30_example_02.csv"
    contents = (Path(TESTDATA) / file_name).read_text()
    assert "Scan_20230914_160142" in contents
    contents = contents.replace("Scan_20230914_160142", "Scan_20230904_160142")
    allotrope_dict = allotrope_from_io(
        BytesIO(contents.encode()), file_name, VENDOR_TYPE
    )
    document = allotrope_dict["spectrophotometry aggregate document"][
        "spectrophotometry document"
    ][0]
    measurement_time = document["measurement aggregate document"]["measurement time"]
    assert measurement_time == "2023-09-04T16:01:42+00:00"
