"""Converting files in worker processes: one result per file, whatever the parser does."""

from collections.abc import Sequence
from concurrent.futures import as_completed, Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
import hashlib
import json
import math
import multiprocessing
import os
from pathlib import Path
import re
import signal
import threading
import time
from typing import Any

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


def fingerprint(asm: Any, *, exact: bool = True) -> str:
    """A hash of the ASM's shape and numbers. Strings are left out on purpose:
    they are what anonymization is allowed to change. With exact=False numbers
    are reduced to their type (int, float, nan), for copies whose values were
    deliberately nudged."""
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
