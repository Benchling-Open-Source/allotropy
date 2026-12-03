"""python -m allotropy.anonymize DIRECTORY"""

import argparse
import codecs
from collections.abc import Sequence
import os
from pathlib import Path
import secrets
import sys
import time

from allotropy.anonymize.convert import collect_files, Outcome, Runner
from allotropy.anonymize.scrub import CONSERVATIVE, FULL, Scrubber
from allotropy.anonymize.stages import (
    anonymize_failures,
    nudge_copies,
    Row,
    write_reports,
)
from allotropy.parser_factory import Vendor

DESCRIPTION = """\
Convert every file under DIRECTORY, then write an anonymized copy of each one that
fails, so the failures can be shared. Nothing is uploaded anywhere.

Output (in --out):
  shareable/   the anonymized copies and a report that uses only their new names
  private/     the full report, with real file names, and the name mapping: keep it
"""


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m allotropy.anonymize",
        description=DESCRIPTION,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("directory", type=Path)
    p.add_argument("--out", type=Path, help="output folder (must be new or empty)")
    p.add_argument(
        "--redact",
        action="append",
        default=[],
        metavar="TEXT",
        help="also replace this text everywhere, e.g. a company name (repeatable)",
    )
    p.add_argument(
        "--nudge",
        type=float,
        default=5,
        metavar="PERCENT",
        help="nudge numbers and words by about this much, keeping their type and shape "
        "(default 5, 0 to turn off)",
    )
    p.add_argument(
        "--include-converted",
        action="store_true",
        help="also write anonymized copies of files that convert",
    )
    p.add_argument(
        "--vendor", help="use one parser, e.g. AGILENT_GEN5, instead of detecting it"
    )
    p.add_argument(
        "--encoding", help="force an encoding (default: UTF-8, then chardet)"
    )
    p.add_argument(
        "-j", "--jobs", type=int, default=max(1, min(4, os.cpu_count() or 1))
    )
    p.add_argument(
        "--timeout", type=int, default=120, help="seconds per file (0 for none)"
    )
    p.add_argument("--max-size-mb", type=int, default=500, help="skip larger files")
    p.add_argument(
        "--max-checks",
        type=int,
        default=16,
        help="conversions per file spent finding the nudges the parser accepts",
    )
    p.add_argument(
        "--write-asm", action="store_true", help="keep the ASM of converted files"
    )
    p.add_argument(
        "--seed", help="make the replacements reproducible (default: random)"
    )
    return p


def main(argv: Sequence[str] | None = None) -> None:
    parser = _parser()
    args = parser.parse_args(argv)
    if not args.directory.is_dir():
        parser.error(f"{args.directory} is not a directory.")
    if args.vendor and args.vendor not in [v.value for v in Vendor]:
        parser.error(
            f"Unrecognized --vendor: '{args.vendor}'. "
            f"Only {sorted(v.value for v in Vendor)} are supported."
        )
    if args.encoding and args.encoding != "chardet":
        try:
            codecs.lookup(args.encoding)
        except LookupError:
            parser.error(
                f"Unrecognized --encoding: '{args.encoding}'. Use a Python codec name or 'chardet'."
            )
    if not 0 <= args.nudge <= 50:
        parser.error("--nudge must be between 0 and 50.")

    root = args.directory.resolve()
    out = (
        args.out or Path(f"allotropy-anonymize-{time.strftime('%Y%m%d-%H%M%S')}")
    ).resolve()
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        parser.error(f"{out} exists and is not empty. Pick a new --out.")
    out.mkdir(parents=True, exist_ok=True)

    def say(message: str) -> None:
        sys.stderr.write(message + "\n")
        sys.stderr.flush()

    files, skipped = collect_files(root, out, args.max_size_mb * 1_000_000)
    say(f"{len(files)} files under {root}")
    runner = Runner(args.jobs, args.vendor, args.encoding, args.timeout)

    asm_dir = out / "private" / "asm"
    jobs = [
        (
            str(p),
            str(asm_dir / (p.relative_to(root).as_posix() + ".asm.json"))
            if args.write_asm
            else None,
        )
        for p in files
    ]
    done = {"n": 0}

    def progress(path: str, outcome: Outcome) -> None:
        done["n"] += 1
        rel = (
            Path(path).relative_to(root).as_posix()
            if Path(path).is_relative_to(root)
            else path
        )
        say(f"[{done['n']}/{len(files)}] {'ok  ' if outcome.ok else 'FAIL'} {rel}")

    results = runner.run(jobs, progress)
    rows = [
        Row(p.relative_to(root).as_posix(), p.stat().st_size, results[str(p)])
        for p in files
    ]

    share = out / "shareable"
    scrubber = Scrubber(
        args.seed or secrets.token_hex(16), args.redact, args.nudge / 100
    )
    say("Anonymizing...")
    anonymize_failures(
        rows,
        root,
        share,
        scrubber,
        runner,
        "all" if args.include_converted else "failed",
    )
    if args.nudge:
        say("Nudging values...")
        nudge_copies(rows, share, scrubber, runner, args.max_checks)
    write_reports(out, rows, skipped, share)

    ok = sum(r.outcome.ok for r in rows)
    kept = sum(r.anonymized in (FULL, CONSERVATIVE) for r in rows)
    say(f"{ok} converted, {len(rows) - ok} failed, {kept} anonymized copies.")
    say(f"Share: {share} (read every file first). Keep private: {out / 'private'}")
