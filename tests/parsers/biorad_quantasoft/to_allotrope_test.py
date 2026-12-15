import re

import pytest

from allotropy.exceptions import AllotropeConversionError
from allotropy.parser_factory import Vendor
from allotropy.testing.utils import from_file, get_testdata_dir
from tests.to_allotrope_test import ParserTest

VENDOR_TYPE = Vendor.BIORAD_QUANTASOFT
TESTDATA = get_testdata_dir(__file__)


class TestParser(ParserTest):
    VENDOR = VENDOR_TYPE


def test_no_wells_with_droplet_data() -> None:
    with pytest.raises(
        AllotropeConversionError,
        match="Unable to find any wells with droplet data in QuantaSoft export.",
    ):
        from_file(f"{TESTDATA}/errors/ddpcr_package_no_droplet_data.csv", VENDOR_TYPE)


def test_missing_required_column() -> None:
    with pytest.raises(
        AllotropeConversionError,
        match=re.escape(
            "Unable to find required column(s) in QuantaSoft export: 'AcceptedDroplets' or 'Accepted Droplets'."
        ),
    ):
        from_file(
            f"{TESTDATA}/errors/synthetic_missing_accepted_droplets_column.csv",
            VENDOR_TYPE,
        )


def test_non_numeric_droplet_count() -> None:
    with pytest.raises(
        AllotropeConversionError,
        match="Invalid value 'abc' for 'Positives' in well 'A01', expected a number.",
    ):
        from_file(f"{TESTDATA}/errors/synthetic_non_numeric_positives.csv", VENDOR_TYPE)
