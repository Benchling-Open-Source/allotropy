# batch_convert

Point it at a directory of instrument exports. It tries to convert every file, makes an
anonymized copy of each one that fails, and writes a report on all of them.

The intended use: you have a folder of real exports, some do not convert, and you want to
send the failures to someone (a colleague, legal, or an issue on this repository) without
sending usernames, serial numbers and paths with them.

```sh
hatch run scripts:batch-convert /path/to/exports --out ./batch-out
```

Useful options (see `--help`):

| option | |
|---|---|
| `--vendor AGILENT_GEN5` | force one parser instead of detecting it |
| `--anonymize failed\|all\|none` | which files get an anonymized copy (default `failed`) |
| `--redact "Acme Bio"` | also replace this string everywhere (repeatable); files that still contain it are withheld |
| `--perturb 5` | nudge numbers and words by about this many percent (default 5, 0 turns it off; see below) |
| `--max-checks 16` | conversions allowed per file while searching for the nudges the parser accepts |
| `--write-asm` | keep the ASM JSON of every converted file |
| `-j`, `--timeout` | worker processes, and seconds allowed per file |
| `--seed` | make the replacement tokens reproducible (default: random per run) |

## What you get

```
batch-out/
  private/               keep this to yourself
    report.md            counts by instrument and by failure reason, then every failed file
    report.csv           one row per file, with the real paths
    mapping.csv          anonymized name -> original path
    asm/                 with --write-asm
  shareable/             the anonymized copies, named f0001.ext, f0002.ext ...
    report.md            the same summary with only the anonymized names
```

`shareable/report.md` never contains a real path or a message that quotes one: error
messages are scrubbed with the same rules before they are written.

## The three stages

1. **Convert.** Each file is run through `allotrope_from_io` (the same path as
   `allotrope_from_file`, including schema validation), in worker processes. A parser that
   raises, hangs (`--timeout`) or kills its process is recorded as a failure for that file;
   it does not stop the batch.
2. **Anonymize the failures.** Replacements keep each value's shape (length, separators,
   token count, letter case) and a value is replaced the same way everywhere, as described
   under "Test Data" in `CLAUDE.md`. The rules cover:
   - the user name in `C:\Users\<name>`, `/Users/<name>` and `/home/<name>` paths
   - UNC hosts (`\\host.corp.net\...` becomes `\\example.net\...`)
   - email addresses, IPv4 addresses, GUIDs
   - the value of any field whose label contains the word serial, operator, user, analyst,
     owner, computer, host name, machine, author, license, barcode, asset, employee,
     client, customer, project or site (in text lines, XML elements and attributes, and JSON keys).
     Placeholder values such as `NA`, `None` or `-` are left alone because parsers read them.
   - the creator, last-modified-by, company and sensitivity-label properties inside
     `.xlsx`/`.docx` and other zip-based files
   - anything passed with `--redact`
3. **Verify, then report.** A copy is kept only if it behaves exactly like the original:
   the same parser, and either the same kind of failure or, for a file that converts, the same
   ASM structure and every number. Otherwise it is retried with gentler rules (paths, UNC hosts,
   emails and `--redact` terms only; labelled fields, GUIDs and IPs left alone), then with the original file name (some parsers read it; the report
   flags those copies, and the name itself may identify), and then withheld for you to review.

## Nudging values

After the identifiers are replaced, the values in each anonymized copy are nudged slightly so the
data is no longer the original. Types and shapes are kept (`--perturb PERCENT`, default 5, 0 to turn off):

- decimals move by up to the percent, keeping sign, decimal places and exponent (`0.557` becomes `0.581`)
- whole numbers move by up to the percent, at least 1, and stay whole (`630` becomes `611`)
- words get a few letters swapped for others of the same case, and digits for digits, so length and
  shape are unchanged (`Sample01` becomes `Sampqe03`)

The same input always gives the same output, so replicate values stay equal. Times, dates, versions,
`NaN`/`null`-style words and the markup of XML and JSON (tags, keys) are never touched.

Which values a parser tolerates having changed (a format version, a wavelength axis, a column header)
cannot be read off the text. So it is found by trying: everything is nudged and the copy is converted;
if the result differs from the original's, the values are split by type (decimals, whole numbers,
words) and halved until the parser accepts the largest set it will. A copy is kept only if it still
converts, or fails, like the original: the same parser and failure reason, or for a file that converts
the same ASM structure and number types. Numbers are no longer compared exactly, since they differ on purpose.
`--max-checks` caps the conversions spent per file.

The note for each copy says how many values were nudged, by type. A copy where the parser rejected every
change is flagged `NO VALUES WERE NUDGED`; it still has its identifiers replaced, but its values are the
originals. Values a parser derives from nudged inputs (differences, ratios) can move by more than the percent.
In a converted file much of the content is checked by the parser, so fewer values can be nudged than in a
file that fails early.

## Limits

- **Free text is not touched.** Sample, compound and method names, comments and notes survive
  unless you pass them with `--redact`. Read every file in `shareable/` before it goes anywhere.
- **Binary formats are withheld**, not scrubbed: `.xls` (OLE) and vendor binaries
  (`.blr`, `.bme`, ...) carry author and machine properties these rules cannot rewrite. They
  are listed in the report as needing manual review.
- Copies written by the "gentler rules" fallback keep the fields those rules skip. The report
  names the level used for each file.
- The timeout uses `SIGALRM`, so it applies on macOS and Linux only. On Windows a hung parser
  holds its worker until it finishes.
- It reads every file in the directory, including files that are not instrument exports.
  Those are reported as failures.
