from __future__ import annotations

import math
from pathlib import Path
import re

import pandas as pd

from allotropy.allotrope.models.adm.pcr.benchling._2023._09.dpcr import ContainerType
from allotropy.allotrope.schema_mappers.adm.pcr.BENCHLING._2023._09.dpcr import (
    Error,
    Measurement,
    MeasurementGroup,
    Metadata,
)
from allotropy.exceptions import AllotropeConversionError
from allotropy.parsers.biorad_quantasoft import constants
from allotropy.parsers.constants import (
    DEFAULT_EPOCH_TIMESTAMP,
    NEGATIVE_ZERO,
    NOT_APPLICABLE,
)
from allotropy.parsers.utils.pandas import map_rows, SeriesData
from allotropy.parsers.utils.uuids import random_uuid_str


def _get_finite_float(data: SeriesData, key: str | tuple[str, ...]) -> float | None:
    """Read a number, returning None for text, empty cells, and values JSON can't hold (NaN, inf)."""
    value = data.get(float, key)
    return value if value is not None and math.isfinite(value) else None


def _get_droplet_count(
    data: SeriesData, key: str | tuple[str, ...], well: str
) -> int | None:
    """Read a droplet count, returning None if the cell is empty and raising if it is invalid."""
    raw_value = data.get(str, key)
    if raw_value is None:
        return None
    value = data.get(float, key)
    if value is None or not value.is_integer():
        name = key if isinstance(key, str) else key[0]
        msg = f"Invalid value '{raw_value}' for '{name}' in well '{well}', expected a whole number."
        raise AllotropeConversionError(msg)
    return int(value)


def _get_required_droplet_count(data: SeriesData, key: str, well: str) -> int:
    value = _get_droplet_count(data, key, well)
    if value is None:
        msg = f"Unable to find '{key}' value for well '{well}'."
        raise AllotropeConversionError(msg)
    return value


def create_measurement(data: SeriesData) -> Measurement | None:
    """Create the measurement for one row of the export (one target in one well).

    Returns None for rows of wells that have no droplet data, e.g. wells that are in the plate
    layout but have not been read.
    """
    well = data.get(str, constants.WELL_COLUMN)
    if well is None:
        if data.get(str, constants.ACCEPTED_DROPLETS_COLUMNS) is None:
            # Mark the row as read, it has no data to report.
            data.get_unread()
            return None
        msg = f"Unable to find '{constants.WELL_COLUMN}' value for a row with droplet data."
        raise AllotropeConversionError(msg)

    total_partition_count = _get_droplet_count(
        data, constants.ACCEPTED_DROPLETS_COLUMNS, well
    )
    if total_partition_count is None:
        data.get_unread()
        return None

    # QuantaSoft reports text such as "No Call" instead of a concentration when a well could not be
    # quantified. The value is required by ASM, so report it as an error on the measurement.
    errors: list[Error] = []
    concentration = _get_finite_float(data, constants.CONCENTRATION_COLUMNS)
    if concentration is None:
        errors.append(
            Error(
                error=data.get(str, constants.CONCENTRATION_COLUMNS) or NOT_APPLICABLE,
                error_feature="number concentration",
            )
        )
        concentration = NEGATIVE_ZERO

    positive_partition_count = _get_required_droplet_count(
        data, constants.POSITIVES_COLUMN, well
    )
    negative_partition_count = _get_required_droplet_count(
        data, constants.NEGATIVES_COLUMN, well
    )
    sample_identifier = data.get(str, constants.SAMPLE_COLUMNS) or NOT_APPLICABLE
    target_identifier = data.get(str, constants.TARGET_COLUMNS) or NOT_APPLICABLE
    reporter_dye_setting = data.get(str, constants.REPORTER_DYE_COLUMN)
    threshold = _get_finite_float(data, constants.THRESHOLD_COLUMNS)

    sample_type = data.get(str, constants.SAMPLE_TYPE_COLUMN)
    sample_custom_info = data.get_custom_keys(constants.SAMPLE_DESCRIPTION_COLUMNS)
    if sample_type is not None:
        # Keep the value as written by QuantaSoft, since not every sample type has an ASM role.
        sample_custom_info["sample type"] = sample_type

    custom_info = data.get_unread()
    # QuantaSoft 1.x has no sample type column, it writes the channel and type together, e.g.
    # "Ch1Unknown". The channel tells the measurements of a well apart when the target is blank.
    for column in constants.CHANNEL_AND_TYPE_COLUMNS:
        if match := re.fullmatch(r"(Ch\d+)(.*)", str(custom_info.get(column))):
            custom_info["channel"] = match.group(1)
            sample_type = sample_type or match.group(2).strip()

    return Measurement(
        identifier=random_uuid_str(),
        # The export does not include the time the plate was read.
        measurement_time=DEFAULT_EPOCH_TIMESTAMP,
        sample_identifier=sample_identifier,
        sample_role_type=constants.SAMPLE_ROLE_TYPE_MAPPING.get(sample_type or ""),
        location_identifier=well,
        target_identifier=target_identifier,
        concentration=concentration,
        total_partition_count=total_partition_count,
        positive_partition_count=positive_partition_count,
        negative_partition_count=negative_partition_count,
        reporter_dye_setting=reporter_dye_setting,
        fluorescence_intensity_threshold_setting=threshold,
        errors=errors or None,
        sample_custom_info=sample_custom_info,
        custom_info=custom_info,
    )


def create_measurement_groups(data: pd.DataFrame) -> list[MeasurementGroup]:
    """Create one measurement group per well, with one measurement per target in that well."""
    measurements_by_well: dict[str, list[Measurement]] = {}
    for measurement in map_rows(data, create_measurement):
        if measurement is not None:
            measurements_by_well.setdefault(measurement.location_identifier, []).append(
                measurement
            )

    if not measurements_by_well:
        msg = "Unable to find any wells with droplet data in QuantaSoft export."
        raise AllotropeConversionError(msg)

    return [
        MeasurementGroup(
            measurements=measurements,
            plate_well_count=constants.PLATE_WELL_COUNT,
        )
        for measurements in measurements_by_well.values()
    ]


def create_metadata(file_path: str) -> Metadata:
    return Metadata(
        # The export does not identify the instrument that read the plate.
        device_identifier=NOT_APPLICABLE,
        device_type=constants.DEVICE_TYPE,
        software_name=constants.SOFTWARE_NAME,
        product_manufacturer=constants.PRODUCT_MANUFACTURER,
        container_type=ContainerType.well_plate,
        file_name=Path(file_path).name,
        unc_path=file_path,
    )
