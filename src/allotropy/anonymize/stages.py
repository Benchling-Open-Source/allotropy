"""The stages after conversion: anonymized copies, nudged values, reports."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import csv
from dataclasses import dataclass
from pathlib import Path
import tempfile
from typing import Any

from allotropy.anonymize.convert import Outcome, reason_key, Runner
from allotropy.anonymize.nudge import DECIMAL, Document, INT, KINDS, Token, WORD
from allotropy.anonymize.scrub import (
    CONSERVATIVE,
    FULL,
    leaked_terms,
    scrub_bytes,
    Scrubber,
)


@dataclass
class Row:
    path: str
    size: int
    outcome: Outcome
    alias: str = ""
    anonymized: str = ""  # "", "full", "conservative" or "no"
    note: str = ""
    shareable_outcome: Outcome | None = None


def _scrub_message(scrubber: Scrubber, message: str) -> str:
    return scrubber.scrub_text(message, CONSERVATIVE)[0]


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
    the parser still accepts (see nudge.py)."""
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
