#!/usr/bin/env python3
"""Convert every file in a directory with allotropy, and anonymize the ones that fail.

See README.md in this directory.
"""

import codecs
from collections import Counter
from collections.abc import Sequence
from concurrent.futures import (
    as_completed,
    Future,
    ProcessPoolExecutor,
    ThreadPoolExecutor,
)
from concurrent.futures.process import BrokenProcessPool
import csv
from dataclasses import dataclass
import hashlib
import json
import math
import multiprocessing
import os
from pathlib import Path
import re
import secrets
import signal
import sys
import tempfile
import threading
import time
from typing import Any

import click

sys.path.insert(0, str(Path(__file__).parent))

from batch_anonymize import (  # noqa: E402
    CONSERVATIVE,
    FULL,
    leaked_terms,
    scrub_bytes,
    Scrubber,
)
from batch_perturb import (  # noqa: E402
    DECIMAL,
    Document,
    INT,
    KINDS,
    Token,
    WORD,
)

TEXT_EXTENSIONS = {"txt", "csv", "tsv", "log", "xml", "json", "wsp"}
SKIP_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini"}
MAX_MESSAGE = 1000


@dataclass
class Outcome:
    ok: bool
    vendor: str = ""
    error_type: str = ""
    error: str = ""
    seconds: float = 0.0
    fingerprint: str = ""  # structure and every number of the ASM, for converted files
    shape: str = ""  # structure and the type of every number

    def same_as(self, other: "Outcome", *, exact: bool = True) -> bool:
        """The same vendor, and the same result: the same ASM structure and numbers
        (or number types, when exact is False) if it converts, the same kind of
        failure when it does not."""
        if (self.ok, self.vendor) != (other.ok, other.vendor):
            return False
        if self.ok:
            if exact:
                return self.fingerprint == other.fingerprint
            return self.shape == other.shape
        return reason_key(self) == reason_key(other)


@dataclass
class Row:
    path: str
    size: int
    outcome: Outcome
    alias: str = ""
    anonymized: str = ""  # "", "full", "conservative" or "no"
    note: str = ""
    shareable_outcome: Outcome | None = None


def fingerprint(asm: Any, *, exact: bool = True) -> str:
    """A hash of the ASM's shape and numbers. Strings are left out on purpose:
    they are what anonymization is allowed to change. With exact=False numbers
    are reduced to their type (int, float, nan), for copies whose values were
    deliberately perturbed."""
    h = hashlib.blake2b(digest_size=16)

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            h.update(b"{")
            for key in sorted(node):
                h.update(key.encode() + b":")
                walk(node[key])
            h.update(b"}")
        elif isinstance(node, list):
            h.update(b"[%d" % len(node))
            for item in node:
                walk(item)
            h.update(b"]")
        elif isinstance(node, bool) or node is None:
            h.update(repr(node).encode())
        elif isinstance(node, int | float):
            if exact:
                h.update(
                    b"n" + ("nan" if math.isnan(node) else repr(float(node))).encode()
                )
            elif isinstance(node, float):
                h.update(b"nan" if math.isnan(node) else b"float")
            else:
                h.update(b"int")
        else:
            h.update(b"s")
        h.update(b",")

    walk(asm)
    return h.hexdigest()


def _clip(text: str, limit: int = MAX_MESSAGE) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


class _TimeoutError(Exception):
    pass


def _on_alarm(_signum: int, _frame: Any) -> None:
    raise _TimeoutError


def convert_one(
    path: str,
    vendor: str | None,
    encoding: str | None,
    timeout: int,
    asm_out: str | None,
) -> Outcome:
    """Runs in a worker process. Never raises: a failure is a result."""
    from allotropy.named_file_contents import NamedFileContents
    from allotropy.parser_factory import discover_vendor, Vendor
    from allotropy.to_allotrope import allotrope_from_io

    start = time.monotonic()
    name = os.path.basename(path)
    chosen = ""
    use_alarm = hasattr(signal, "SIGALRM") and timeout > 0
    if use_alarm:
        signal.signal(signal.SIGALRM, _on_alarm)
        signal.alarm(timeout)
    try:
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        encodings: list[str | None] = (
            [encoding]
            if encoding
            else ([None, "chardet"] if ext in TEXT_EXTENSIONS else [None])
        )
        last: BaseException | None = None
        for enc in encodings:
            try:
                with open(path, "rb") as f:
                    if vendor:
                        parser_vendor = Vendor(vendor)
                    else:
                        parser_vendor = discover_vendor(NamedFileContents(f, name, enc))
                        f.seek(0)
                    chosen = parser_vendor.display_name
                    asm = allotrope_from_io(f, name, parser_vendor, encoding=enc)
                if asm_out:
                    Path(asm_out).parent.mkdir(parents=True, exist_ok=True)
                    Path(asm_out).write_text(json.dumps(asm, indent=2, default=str))
                return Outcome(
                    ok=True,
                    vendor=chosen,
                    seconds=time.monotonic() - start,
                    fingerprint=fingerprint(asm),
                    shape=fingerprint(asm, exact=False),
                )
            except _TimeoutError:
                raise
            except Exception as e:
                last = e
        assert last is not None  # noqa: S101
        return Outcome(
            ok=False,
            vendor=chosen,
            error_type=type(last).__name__,
            error=_clip(str(last)),
            seconds=time.monotonic() - start,
        )
    except _TimeoutError:
        return Outcome(
            ok=False,
            vendor=chosen,
            error_type="Timeout",
            error=f"No result after {timeout} seconds.",
            seconds=time.monotonic() - start,
        )
    except BaseException as e:
        return Outcome(
            ok=False,
            vendor=chosen,
            error_type=type(e).__name__,
            error=_clip(str(e)),
            seconds=time.monotonic() - start,
        )
    finally:
        if use_alarm:
            signal.alarm(0)


def _crashed(seconds: float = 0.0) -> Outcome:
    return Outcome(
        ok=False,
        error_type="WorkerCrashed",
        error="The worker process died while reading this file.",
        seconds=seconds,
    )


class Runner:
    def __init__(
        self, jobs: int, vendor: str | None, encoding: str | None, timeout: int
    ) -> None:
        self.jobs, self.vendor, self.encoding, self.timeout = (
            jobs,
            vendor,
            encoding,
            timeout,
        )
        self.context = multiprocessing.get_context("spawn")
        self._shared: ProcessPoolExecutor | None = None
        self._lock = threading.Lock()

    def _pool(self, n: int) -> ProcessPoolExecutor:
        return ProcessPoolExecutor(max_workers=n, mp_context=self.context)

    def _isolated(self, path: str, asm_out: str | None) -> Outcome:
        """One file in a throwaway process, so a crash can only blame this file."""
        with self._pool(1) as pool:
            try:
                return pool.submit(
                    convert_one, path, self.vendor, self.encoding, self.timeout, asm_out
                ).result()
            except BrokenProcessPool:
                return _crashed()

    def check(self, path: str) -> Outcome:
        """One file through a pool that stays up between calls, for the many small
        conversions of the nudging search. Safe to call from several threads."""
        with self._lock:
            if self._shared is None:
                self._shared = self._pool(self.jobs)
            pool = self._shared
        try:
            return pool.submit(
                convert_one, path, self.vendor, self.encoding, self.timeout, None
            ).result()
        except BrokenProcessPool:
            with self._lock:
                if self._shared is pool:
                    self._shared = None
            return self._isolated(path, None)

    def close(self) -> None:
        with self._lock:
            if self._shared is not None:
                self._shared.shutdown()
                self._shared = None

    def run(
        self, jobs: Sequence[tuple[str, str | None]], on_done: Any = None
    ) -> dict[str, Outcome]:
        """jobs: (path, asm_out). Returns {path: Outcome}."""
        results: dict[str, Outcome] = {}
        if not jobs:
            return results
        with self._pool(min(self.jobs, len(jobs))) as pool:
            futures: dict[Future[Outcome], tuple[str, str | None]] = {
                pool.submit(
                    convert_one, p, self.vendor, self.encoding, self.timeout, a
                ): (p, a)
                for p, a in jobs
            }
            for fut in as_completed(futures):
                path, _ = futures[fut]
                try:
                    results[path] = fut.result()
                except BrokenProcessPool:
                    pass  # settled below, one file at a time
                except Exception as e:
                    results[path] = Outcome(
                        ok=False, error_type=type(e).__name__, error=_clip(str(e))
                    )
                if path in results and on_done:
                    on_done(path, results[path])
        for path, asm_out in jobs:
            if path not in results:
                results[path] = self._isolated(path, asm_out)
                if on_done:
                    on_done(path, results[path])
        return results


def collect_files(
    root: Path, skip: Path, max_bytes: int
) -> tuple[list[Path], list[tuple[str, str]]]:
    """Regular files under root, sorted. Symlinks, hidden files and the output
    directory are skipped, never followed. Returns (files, [(relative path, reason)]).
    """
    files: list[Path] = []
    skipped: list[tuple[str, str]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        here = Path(dirpath)
        keep = []
        for d in sorted(dirnames):
            p = here / d
            if p.resolve() == skip or d.startswith("."):
                continue
            if p.is_symlink():
                skipped.append((p.relative_to(root).as_posix(), "symlinked directory"))
                continue
            keep.append(d)
        dirnames[:] = keep
        for name in sorted(filenames):
            p = here / name
            rel = p.relative_to(root).as_posix()
            if name in SKIP_NAMES or name.startswith("."):
                continue
            if p.is_symlink():
                skipped.append((rel, "symlink"))
            elif not p.is_file():
                skipped.append((rel, "not a regular file"))
            elif p.stat().st_size > max_bytes:
                skipped.append((rel, f"larger than {max_bytes // 1_000_000} MB"))
            else:
                files.append(p)
    return sorted(files), sorted(skipped)


_QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")
_NUMBER = re.compile(r"\d+(?:\.\d+)?")


def reason_key(outcome: Outcome) -> str:
    """Failures that differ only in the values they quote group together."""
    message = _NUMBER.sub("N", _QUOTED.sub("'…'", outcome.error))
    return f"{outcome.error_type}: {message}"[:240]


def _scrub_message(scrubber: Scrubber, message: str) -> str:
    return scrubber.scrub_text(message, CONSERVATIVE)[0]


# (level, keep the original file name). Some parsers read the name, so the last
# two attempts keep it, inside a folder of its own.
ATTEMPTS = [(FULL, False), (CONSERVATIVE, False), (FULL, True), (CONSERVATIVE, True)]


@dataclass
class Attempt:
    row: Row
    index: int
    data: bytes
    counts: Counter[str]

    @property
    def level(self) -> str:
        return ATTEMPTS[self.index][0]

    @property
    def keep_name(self) -> bool:
        return ATTEMPTS[self.index][1]

    @property
    def relative(self) -> str:
        stem = Path(self.row.alias).stem
        if self.keep_name:
            return f"{stem}/{Path(self.row.path).name}"
        return self.row.alias


def _next_attempt(
    scrubber: Scrubber, root: Path, row: Row, start: int
) -> Attempt | None:
    try:
        original = (root / row.path).read_bytes()
    except OSError as e:
        row.anonymized = "no"
        row.note = f"Could not read the file: {e.strerror}."
        return None
    for index in range(start, len(ATTEMPTS)):
        level, keep_name = ATTEMPTS[index]
        if keep_name and leaked_terms(scrubber, Path(row.path).name.encode()):
            continue
        scrubbed = scrub_bytes(scrubber, row.path, original, level)
        if scrubbed is None:
            row.anonymized = "no"
            row.note = "Format the anonymizer cannot read: review by hand."
            return None
        if leaked_terms(scrubber, scrubbed.data):
            row.anonymized = "no"
            row.note = "A known term survives inside the file: review by hand."
            return None
        return Attempt(row, index, scrubbed.data, scrubbed.counts)
    row.anonymized = "no"
    row.note = "Scrubbing changed how the file converts: review by hand."
    return None


def anonymize_failures(
    rows: list[Row],
    root: Path,
    share: Path,
    scrubber: Scrubber,
    runner: Runner,
    which: str,
) -> None:
    """Writes a scrubbed copy for each row and keeps it only if it behaves the same.
    A copy that does not is retried with gentler rules, then with the original file
    name, then given up on and left for a person."""
    share.mkdir(parents=True, exist_ok=True)
    targets = [r for r in rows if which == "all" or not r.outcome.ok]
    queue: list[Attempt] = []
    for n, row in enumerate(targets, 1):
        row.alias = f"f{n:04d}{Path(row.path).suffix.lower()}"
        attempt = _next_attempt(scrubber, root, row, 0)
        if attempt:
            queue.append(attempt)
    while queue:
        jobs = []
        for a in queue:
            dest = share / a.relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(a.data)
            jobs.append((str(dest), None))
        results = runner.run(jobs)
        retry = []
        for a in queue:
            dest = share / a.relative
            outcome = results[str(dest)]
            row = a.row
            if outcome.same_as(row.outcome):
                row.anonymized = a.level
                row.shareable_outcome = Outcome(
                    ok=outcome.ok,
                    vendor=outcome.vendor,
                    error_type=outcome.error_type,
                    error=_scrub_message(scrubber, outcome.error),
                    seconds=outcome.seconds,
                )
                if a.keep_name:
                    row.alias = a.relative
                notes = (
                    ", ".join(f"{k} x{v}" for k, v in sorted(a.counts.items()))
                    or "nothing matched the rules: read it"
                )
                row.note = notes + (
                    "; ORIGINAL FILE NAME KEPT, the parser reads it"
                    if a.keep_name
                    else ""
                )
                continue
            dest.unlink(missing_ok=True)
            if a.keep_name:
                try:
                    dest.parent.rmdir()
                except OSError:
                    pass
            nxt = _next_attempt(scrubber, root, row, a.index + 1)
            if nxt:
                retry.append(nxt)
        queue = retry


NUDGE_MAX_BYTES = 20_000_000


def nudge_copies(
    rows: list[Row], share: Path, scrubber: Scrubber, runner: Runner, max_checks: int
) -> None:
    """Stage 2b: nudge the values in each anonymized copy, keeping only the changes
    the parser still accepts (see batch_perturb)."""
    targets = [r for r in rows if r.anonymized in (FULL, CONSERVATIVE)]
    with ThreadPoolExecutor(max_workers=max(1, runner.jobs)) as pool:
        list(
            pool.map(
                lambda r: _nudge_one(r, share, scrubber, runner, max_checks), targets
            )
        )
    runner.close()


def _nudge_one(
    row: Row, share: Path, scrubber: Scrubber, runner: Runner, max_checks: int
) -> None:
    dest = share / row.alias
    data = dest.read_bytes()
    document = Document.parse(row.path, data) if len(data) <= NUDGE_MAX_BYTES else None
    if document is None:
        row.note += "; NO VALUES WERE NUDGED: format not readable or too large"
        return
    tokens = document.tokens()
    state: dict[str, Any] = {"checks": 0, "best": [], "outcome": None}

    def attempt(chosen: list[Token]) -> bool:
        if state["checks"] >= max_checks:
            return False
        state["checks"] += 1
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / dest.name  # some parsers read the file name
            path.write_bytes(document.render(scrubber, chosen))
            outcome = runner.check(str(path))
        if outcome.same_as(row.outcome, exact=False):
            state["best"], state["outcome"] = chosen, outcome
            return True
        return False

    def bisect(chunk: list[Token]) -> None:
        if not chunk or state["checks"] >= max_checks:
            return
        if attempt(state["best"] + chunk) or len(chunk) == 1:
            return
        middle = len(chunk) // 2
        bisect(chunk[:middle])
        bisect(chunk[middle:])

    if tokens and not attempt(tokens):
        for kind in KINDS:
            bisect([t for t in tokens if t.kind == kind])
    best: list[Token] = state["best"]
    if not best:
        row.note += "; NO VALUES WERE NUDGED: the parser rejected every change"
        return
    dest.write_bytes(document.render(scrubber, best))
    outcome = state["outcome"]
    row.shareable_outcome = Outcome(
        ok=outcome.ok,
        vendor=outcome.vendor,
        error_type=outcome.error_type,
        error=_scrub_message(scrubber, outcome.error),
        seconds=outcome.seconds,
    )
    parts = ", ".join(
        f"{label} {sum(t.kind == kind for t in best)}/{sum(t.kind == kind for t in tokens)}"
        for kind, label in (
            (DECIMAL, "decimals"),
            (INT, "whole numbers"),
            (WORD, "words"),
        )
    )
    row.note += f"; nudged {len(best)} of {len(tokens)} values ({parts})"


def write_reports(
    out: Path,
    rows: list[Row],
    skipped: list[tuple[str, str]],
    scrubbed_dir: Path | None,
) -> None:
    private = out / "private"
    private.mkdir(parents=True, exist_ok=True)
    with open(private / "report.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "path",
                "size",
                "ok",
                "vendor",
                "error_type",
                "error",
                "seconds",
                "alias",
                "anonymized",
                "note",
            ]
        )
        for r in rows:
            o = r.outcome
            w.writerow(
                [
                    r.path,
                    r.size,
                    o.ok,
                    o.vendor,
                    o.error_type,
                    o.error,
                    f"{o.seconds:.2f}",
                    r.alias,
                    r.anonymized,
                    r.note,
                ]
            )
    with open(private / "mapping.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["alias", "original"])
        w.writerows((r.alias, r.path) for r in rows if r.alias)

    ok = [r for r in rows if r.outcome.ok]
    bad = [r for r in rows if not r.outcome.ok]
    by_vendor = Counter(r.outcome.vendor for r in ok)
    by_reason = Counter(
        (r.outcome.vendor or "no parser", reason_key(r.outcome)) for r in bad
    )
    lines = [
        "# allotropy batch conversion",
        "",
        f"{len(rows)} files: {len(ok)} converted, {len(bad)} failed, {len(skipped)} skipped.",
        "",
        "## Converted, by instrument software",
        "",
        *[f"- {v}: {c}" for v, c in by_vendor.most_common()],
        "",
        "## Failures, by reason",
        "",
        *[f"- {c} x {v}: {reason}" for (v, reason), c in by_reason.most_common()],
    ]
    if skipped:
        lines += ["", "## Skipped", "", *[f"- {p}: {why}" for p, why in skipped]]
    lines += [
        "",
        "## Failed files",
        "",
        "| file | vendor | reason | anonymized copy |",
        "|---|---|---|---|",
    ]
    for r in bad:
        copy = (
            f"{r.alias} ({r.anonymized})"
            if r.anonymized in (FULL, CONSERVATIVE)
            else (r.note or "-")
        )
        lines.append(
            f"| {r.path} | {r.outcome.vendor or '-'} | {reason_key(r.outcome).replace('|', '/')} | {copy} |"
        )
    (private / "report.md").write_text("\n".join(lines) + "\n")

    if scrubbed_dir is not None:
        shared = [
            r
            for r in rows
            if r.anonymized in (FULL, CONSERVATIVE) and r.shareable_outcome
        ]
        withheld = sum(1 for r in rows if r.alias and r.anonymized == "no")
        sl = [
            "# allotropy batch conversion (anonymized)",
            "",
            f"{len(shared)} anonymized files. {withheld} more could not be anonymized safely and are not included.",
            "",
            "| file | vendor | reason |",
            "|---|---|---|",
        ]
        for r in shared:
            so = r.shareable_outcome
            assert so is not None  # noqa: S101
            reason = "converts" if so.ok else f"{so.error_type}: {so.error}"
            sl.append(
                f"| {r.alias} | {so.vendor or '-'} | {reason.replace('|', '/')} |"
            )
        (scrubbed_dir / "report.md").write_text("\n".join(sl) + "\n")


@click.command()
@click.argument(
    "directory", type=click.Path(exists=True, file_okay=False, path_type=Path)
)
@click.option(
    "--out",
    type=click.Path(path_type=Path),
    help="Output directory. Must not exist or must be empty.",
)
@click.option(
    "--vendor",
    help="Force one parser instead of detecting it (an allotropy Vendor value, e.g. AGILENT_GEN5).",
)
@click.option(
    "--encoding",
    help="Force an encoding. By default UTF-8 is tried, then chardet for text files.",
)
@click.option(
    "-j",
    "--jobs",
    default=max(1, min(4, os.cpu_count() or 1)),
    show_default=True,
    help="Worker processes.",
)
@click.option(
    "--timeout",
    default=120,
    show_default=True,
    help="Seconds allowed per file (0 for none).",
)
@click.option(
    "--max-size-mb", default=500, show_default=True, help="Skip files larger than this."
)
@click.option(
    "--anonymize",
    "which",
    type=click.Choice(["failed", "all", "none"]),
    default="failed",
    show_default=True,
    help="Which files get an anonymized copy.",
)
@click.option(
    "--redact",
    multiple=True,
    help="A string to replace everywhere (company, site, person). Repeatable.",
)
@click.option(
    "--perturb",
    type=click.FloatRange(min=0, max=50),
    default=5,
    show_default=True,
    help="Also nudge numbers and words by about this many percent, keeping their type "
    "and shape. 0 turns it off.",
)
@click.option(
    "--max-checks",
    default=16,
    show_default=True,
    help="Conversions allowed per file while searching for the nudges the parser accepts.",
)
@click.option(
    "--write-asm",
    is_flag=True,
    help="Also write the ASM JSON of each converted file to OUT/private/asm.",
)
@click.option(
    "--seed", help="Make the replacement tokens reproducible. Default: random per run."
)
def main(
    directory: Path,
    out: Path | None,
    vendor: str | None,
    encoding: str | None,
    jobs: int,
    timeout: int,
    max_size_mb: int,
    which: str,
    redact: tuple[str, ...],
    perturb: float,
    max_checks: int,
    write_asm: bool,  # noqa: FBT001
    seed: str | None,
) -> None:
    """Convert every file under DIRECTORY and write a report.

    Stage 1 converts each file. Stage 2 writes an anonymized copy of each failure and
    keeps it only if it still fails the same way. Stage 3 reports on all of it.
    """
    from allotropy.parser_factory import Vendor

    if vendor and vendor not in [v.value for v in Vendor]:
        msg = f"Unrecognized --vendor: '{vendor}'. Only {sorted(v.value for v in Vendor)} are supported."
        raise click.ClickException(msg)
    if encoding and encoding != "chardet":
        try:
            codecs.lookup(encoding)
        except LookupError as e:
            msg = f"Unrecognized --encoding: '{encoding}'. Use a Python codec name or 'chardet'."
            raise click.ClickException(msg) from e
    root = directory.resolve()
    out = (out or Path(f"allotropy-batch-{time.strftime('%Y%m%d-%H%M%S')}")).resolve()
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        msg = f"{out} exists and is not empty. Pick a new --out."
        raise click.ClickException(msg)
    out.mkdir(parents=True, exist_ok=True)

    files, skipped = collect_files(root, out, max_size_mb * 1_000_000)
    click.echo(f"{len(files)} files under {root}", err=True)
    runner = Runner(jobs, vendor, encoding, timeout)

    asm_dir = out / "private" / "asm"
    job_list = [
        (
            str(p),
            str(asm_dir / (p.relative_to(root).as_posix() + ".asm.json"))
            if write_asm
            else None,
        )
        for p in files
    ]
    counter = {"n": 0}

    def progress(path: str, outcome: Outcome) -> None:
        counter["n"] += 1
        rel = (
            Path(path).relative_to(root).as_posix()
            if Path(path).is_relative_to(root)
            else path
        )
        click.echo(
            f"[{counter['n']}/{len(files)}] {'ok  ' if outcome.ok else 'FAIL'} {rel}",
            err=True,
        )

    results = runner.run(job_list, progress)
    rows = [
        Row(p.relative_to(root).as_posix(), p.stat().st_size, results[str(p)])
        for p in files
    ]

    share: Path | None = None
    if which != "none":
        share = out / "shareable"
        scrubber = Scrubber(seed or secrets.token_hex(16), redact, perturb / 100)
        click.echo("Anonymizing...", err=True)
        anonymize_failures(rows, root, share, scrubber, runner, which)
        if perturb:
            click.echo("Nudging values...", err=True)
            nudge_copies(rows, share, scrubber, runner, max_checks)
    write_reports(out, rows, skipped, share)

    ok = sum(r.outcome.ok for r in rows)
    kept = sum(r.anonymized in (FULL, CONSERVATIVE) for r in rows)
    click.echo(
        f"{ok} converted, {len(rows) - ok} failed, {kept} anonymized copies.", err=True
    )
    click.echo(f"Report: {out / 'private' / 'report.md'}", err=True)
    if share is not None:
        click.echo(f"To share: {share} (read every file first).", err=True)


if __name__ == "__main__":
    main()
