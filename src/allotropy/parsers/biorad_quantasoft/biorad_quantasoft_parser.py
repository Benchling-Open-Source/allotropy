from allotropy.allotrope.models.adm.pcr.benchling._2023._09.dpcr import Model
from allotropy.allotrope.schema_mappers.adm.pcr.BENCHLING._2023._09.dpcr import (
    Data,
    Mapper,
)
from allotropy.named_file_contents import NamedFileContents
from allotropy.parsers.biorad_quantasoft.biorad_quantasoft_reader import (
    BioradQuantasoftReader,
)
from allotropy.parsers.biorad_quantasoft.biorad_quantasoft_structure import (
    create_measurement_groups,
    create_metadata,
)
from allotropy.parsers.biorad_quantasoft.constants import (
    ACCEPTED_DROPLETS_COLUMNS,
    DISPLAY_NAME,
    NEGATIVES_COLUMN,
    POSITIVES_COLUMN,
    WELL_COLUMN,
)
from allotropy.parsers.release_state import ReleaseState
from allotropy.parsers.vendor_parser import VendorParser


class BioradQuantasoftParser(VendorParser[Data, Model]):
    DISPLAY_NAME = DISPLAY_NAME
    RELEASE_STATE = ReleaseState.WORKING_DRAFT
    SUPPORTED_EXTENSIONS = BioradQuantasoftReader.SUPPORTED_EXTENSIONS
    SUPPORTED_DETECTION_MODES = "Fluorescence"
    SCHEMA_MAPPER = Mapper

    @classmethod
    def sniff(cls, named_file_contents: NamedFileContents) -> bool:
        try:
            named_file_contents.contents.seek(0)
            raw = named_file_contents.contents.read(8192)
            text = (
                raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
            )
            lines = text.splitlines()
            if not lines:
                return False
            columns = {
                column.strip().strip('"')
                for column in lines[0].lstrip("\ufeff").split(",")
            }
            return {WELL_COLUMN, POSITIVES_COLUMN, NEGATIVES_COLUMN} <= columns and any(
                column in columns for column in ACCEPTED_DROPLETS_COLUMNS
            )
        except Exception:
            return False

    def create_data(self, named_file_contents: NamedFileContents) -> Data:
        reader = BioradQuantasoftReader(named_file_contents)
        return Data(
            create_metadata(named_file_contents.original_file_path),
            create_measurement_groups(reader.data),
        )
