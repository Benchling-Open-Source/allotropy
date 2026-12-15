# allotropy.anonymize

Convert a folder of instrument exports, and get anonymized copies of the files that fail, so you can share them.

```sh
pip install allotropy
python -m allotropy.anonymize path/to/exports --out anonymized
```

From a checkout of this repo, `hatch run anonymize path/to/exports --out anonymized` does the same.

Everything runs locally. The output folder has:

- `shareable/`: the anonymized copies (`f0001.txt`, ...) and a report that uses only those names
- `private/`: the full report with the real file names, and the name mapping. Keep it.

Useful options (`--help` lists them all):

| option | |
|---|---|
| `--redact "Acme Bio"` | also replace this text everywhere (repeatable) |
| `--nudge 5` | how much to nudge numbers and words, in percent. 0 turns it off |
| `--include-converted` | also anonymize files that convert |
| `--vendor AGILENT_GEN5` | use one parser instead of detecting it |

## What it does

1. Converts every file, in worker processes with a timeout. A file that raises, hangs or crashes a parser is reported, not fatal.
2. For each failure, replaces identifiers: user names in paths, hosts, emails, IP addresses, GUIDs, and the values of fields labelled serial, operator, user, owner, computer, barcode and similar. Replacements keep the original's length and shape, and a value is replaced the same way everywhere.
3. Nudges numbers and words slightly, keeping their type and shape: `0.557` becomes `0.581`, `630` becomes `611`, `Sample01` becomes `Sampqe03`. Times, dates, versions and XML/JSON markup are left alone.
4. Checks each copy: it is kept only if it still fails (or converts) the same way as the original. Anything the parser rejects is backed off. A file where nothing could be nudged is marked `NO VALUES WERE NUDGED`.

## Limits

- Free text (sample names, comments) is not changed unless you pass it to `--redact`. Read every file in `shareable/` before sharing it.
- Binary formats such as `.xls` can't be anonymized and are left out of `shareable/`.
- Values a parser derives from nudged inputs can move by more than the nudge.
- The timeout uses `SIGALRM`, so it works on macOS and Linux only.
