import numpy as np
import pandas as pd

from allotropy.exceptions import AllotropeConversionError
from allotropy.named_file_contents import NamedFileContents
from allotropy.parsers.biorad_quantasoft import constants
from allotropy.parsers.utils.pandas import read_csv


class BioradQuantasoftReader:
    SUPPORTED_EXTENSIONS = "csv"
    data: pd.DataFrame

    def __init__(self, named_file_contents: NamedFileContents) -> None:
        data = read_csv(
            named_file_contents.contents,
            encoding=named_file_contents.encoding,
            # Rows may end with a trailing delimiter, do not let pandas use the first column as index.
            index_col=False,
            # Read every value as text, so that identifiers like sample "007" or well "A01" are kept
            # as written. Numeric values are converted when they are read from the row.
            dtype=str,
            # Only treat empty cells as missing, so that a sample named "NA" or "None" is kept.
            keep_default_na=False,
            na_values=[""],
            skipinitialspace=True,
        ).replace(np.nan, None)
        data.columns = data.columns.astype(str).str.strip()

        missing = [
            " or ".join(f"'{name}'" for name in names)
            for names in constants.REQUIRED_COLUMNS
            if not any(name in data.columns for name in names)
        ]
        if missing:
            msg = f"Unable to find required column(s) in QuantaSoft export: {', '.join(missing)}."
            raise AllotropeConversionError(msg)

        self.data = data
