# Bio-Rad QuantaSoft test data

## Real exports

These files are unmodified copies of sample data from the
[`ddpcr` R package](https://github.com/daattali/ddpcr) (`inst/sample_data/`),
which is distributed under the MIT license, Copyright (c) 2016 Dean Attali.

| File | Source in `ddpcr` | Notes |
|---|---|---|
| `testdata/ddpcr_package_small.csv` | `small/small.csv` | QuantaSoft 1.x export, two channels per well (`Assay`/`TypeAssay` columns) |
| `testdata/ddpcr_package_quant.csv` | `read_quant/quant.csv` | Later export layout (`Conc(copies/µL)`, `Accepted Droplets`, `DyeName(s)`, `SampleType` columns) |
| `testdata/errors/ddpcr_package_no_droplet_data.csv` | `read_simple/test.csv` | Plate layout only, no well has droplet data |

## Synthetic files

Files whose name starts with `synthetic_` are **not instrument output**. They were
written by hand to cover cases the real files do not. The column layout is copied from
the header of `read_v174/test.csv` in the `ddpcr` package (a QuantaSoft 1.7.4 export
with no measured wells); every value is made up.

| File | Case covered |
|---|---|
| `testdata/synthetic_v1_7_4_no_call_and_unread_wells.csv` | `Target`/`TargetType`/`Threshold` columns, `No Call` concentrations, wells without droplet data, a numeric-looking sample name (`007`) and a sample named `NA` |
| `testdata/synthetic_v1_7_4_blank_cells_controls_and_merged_wells.csv` | Blank sample, target and concentration cells, `NaN` and `Infinity` concentrations, positive and negative controls, and a merged well (`M01`) holding the pooled counts of `A01` and `D01` |
| `testdata/errors/synthetic_non_numeric_positives.csv` | Text in the `Positives` column. The test also substitutes `NaN`, `Infinity` and a fractional count |
| `testdata/errors/synthetic_missing_accepted_droplets_column.csv` | `AcceptedDroplets` column removed |
