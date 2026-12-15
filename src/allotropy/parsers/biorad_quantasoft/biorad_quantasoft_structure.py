from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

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


def _get_droplet_count(
    data: SeriesData, key: str | tuple[str, ...], well: str
) -> int | None:
    """Read a droplet count, returning None if the cell is empty and raising if it is not a number."""
    raw_value = data.get(str, key)
    if raw_value is None:
        return None
    value = data.get(float, key)
    if value is None:
        name = key if isinstance(key, str) else key[0]
        msg = f"Invalid value '{raw_value}' for '{name}' in well '{well}', expected a number."
        raise AllotropeConversionError(msg)
    return round(value)


def _get_required_droplet_count(data: SeriesData, key: str, well: str) -> int:
    value = _get_droplet_count(data, key, well)
    if value is None:
        msg = f"Unable to find '{key}' value for well '{well}'."
        raise AllotropeConversionError(msg)
    return value


def _has_experiment_name(columns: Iterable[Any]) -> bool:
    # QuantaSoft 1.x exports have the experiment type in "ExptType" and the experiment name in
    # "Experiment". Later exports only have "Experiment", which holds the experiment type.
    return (
        constants.EXPERIMENT_TYPE_COLUMN in columns
        and constants.EXPERIMENT_NAME_COLUMN in columns
    )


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
    concentration = data.get(float, constants.CONCENTRATION_COLUMNS)
    if concentration is None:
        errors.append(
            Error(
                error=data.get(str, constants.CONCENTRATION_COLUMNS, NOT_APPLICABLE),
                error_feature="number concentration",
            )
        )
        concentration = NEGATIVE_ZERO

    if _has_experiment_name(data.series.index):
        # The experiment name is reported as the experimental data identifier of the well.
        data.mark_read(constants.EXPERIMENT_NAME_COLUMN)

    sample_type = data.get(str, constants.SAMPLE_TYPE_COLUMN)
    sample_custom_info = data.get_custom_keys(constants.SAMPLE_DESCRIPTION_COLUMNS)
    sample_role_type = None
    if sample_type is not None:
        sample_role_type = constants.SAMPLE_ROLE_TYPE_MAPPING.get(sample_type)
        # Keep the value as written by QuantaSoft, since not every sample type has an ASM role.
        sample_custom_info["sample type"] = sample_type

    return Measurement(
        identifier=random_uuid_str(),
        # The export does not include the time the plate was read.
        measurement_time=DEFAULT_EPOCH_TIMESTAMP,
        sample_identifier=data.get(str, constants.SAMPLE_COLUMNS, NOT_APPLICABLE),
        sample_role_type=sample_role_type,
        location_identifier=well,
        target_identifier=data.get(str, constants.TARGET_COLUMNS, NOT_APPLICABLE),
        concentration=concentration,
        total_partition_count=total_partition_count,
        positive_partition_count=_get_required_droplet_count(
            data, constants.POSITIVES_COLUMN, well
        ),
        negative_partition_count=_get_required_droplet_count(
            data, constants.NEGATIVES_COLUMN, well
        ),
        reporter_dye_setting=data.get(str, constants.REPORTER_DYE_COLUMN),
        fluorescence_intensity_threshold_setting=data.get(
            float, constants.THRESHOLD_COLUMNS
        ),
        errors=errors or None,
        sample_custom_info=sample_custom_info,
        custom_info=data.get_unread(),
    )


def _get_experiment_name(data: pd.DataFrame, well: str) -> str | None:
    if not _has_experiment_name(data.columns):
        return None
    names = data.loc[
        data[constants.WELL_COLUMN] == well, constants.EXPERIMENT_NAME_COLUMN
    ].dropna()
    return None if names.empty else str(names.iloc[0])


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
            experimental_data_identifier=_get_experiment_name(data, well),
        )
        for well, measurements in measurements_by_well.items()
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
