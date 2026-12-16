DISPLAY_NAME = "Bio-Rad QuantaSoft"
DEVICE_TYPE = "dPCR"
SOFTWARE_NAME = "QuantaSoft"
PRODUCT_MANUFACTURER = "Bio-Rad"
# QX droplet readers read droplets from a 96-well plate.
PLATE_WELL_COUNT = 96

# Column names differ between QuantaSoft versions. Each tuple lists the known names for one value,
# and the first one that is present in the file is used. Names are compared after unicode
# normalization, so the micro sign in "Conc(copies/µL)" is read as a greek mu.
WELL_COLUMN = "Well"
POSITIVES_COLUMN = "Positives"
NEGATIVES_COLUMN = "Negatives"
ACCEPTED_DROPLETS_COLUMNS = ("AcceptedDroplets", "Accepted Droplets")
CONCENTRATION_COLUMNS = ("Concentration", "Conc(copies/μL)")
SAMPLE_COLUMNS = ("Sample", "Sample description 1")
TARGET_COLUMNS = ("Target", "Assay")
# "Threshold1" is the threshold for the dye of the row, not for channel 1.
THRESHOLD_COLUMNS = ("Threshold", "Threshold1")
REPORTER_DYE_COLUMN = "DyeName(s)"
SAMPLE_TYPE_COLUMN = "SampleType"
CHANNEL_AND_TYPE_COLUMNS = ("TargetType", "TypeAssay")
SAMPLE_DESCRIPTION_COLUMNS = {
    "Sample description 2",
    "Sample description 3",
    "Sample description 4",
}

# Columns that must be present for a file to be read as a QuantaSoft export.
REQUIRED_COLUMNS: tuple[tuple[str, ...], ...] = (
    (WELL_COLUMN,),
    (POSITIVES_COLUMN,),
    (NEGATIVES_COLUMN,),
    ACCEPTED_DROPLETS_COLUMNS,
    CONCENTRATION_COLUMNS,
)

# Only the sample types seen in real exports are mapped. Other values leave the sample role
# empty, and the value written by QuantaSoft is kept in the sample custom information.
SAMPLE_ROLE_TYPE_MAPPING = {
    "Unknown": "Sample Role",
    "NTC": "Blank Role",
    # QuantaSoft 1.x
    "Positive Control": "Control Sample Role",
    "Negative Control": "Control Sample Role",
    # Later versions
    "PosCtrl": "Control Sample Role",
    "NegCtrl": "Control Sample Role",
}
