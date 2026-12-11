"""Nudge the values in a file slightly while keeping their types.

Decimals stay decimals (same sign, decimal places, exponent), whole numbers stay whole
numbers, and words stay words of the same length and letter case. Which values a parser
tolerates having changed is not knowable from the text (a format version, a wavelength
axis, a column header), so the caller proposes a set of values, converts the result, and
keeps only the sets the parser accepts. This module finds the values and writes them out.
"""

import bisect
from dataclasses import dataclass
import io
import re
import zipfile

from allotropy.anonymize.scrub import decode, EMAIL, is_zip, Scrubber

DECIMAL = "decimal"
INT = "int"
WORD = "word"
KINDS = (DECIMAL, INT, WORD)

# 12.5, -0.004, 1.5e-3 | 630, -5 | Sample, BNCH654563. Not a time (9:00:04), a date
# (10/10/2022, 2022-10-10), a version (3.12.08), a path piece, a file extension, an
# email address, or a word fragment. Words on a line with no number in it (a title, a
# column header, an Operator row) are structure, and are left alone.
TOKEN = re.compile(
    r"(?P<decimal>(?<![\w.:/\\-])[-+]?\d+\.\d+(?:[eE][-+]?\d+)?(?![\w.:/\\]))"
    r"|(?P<int>(?<![\w.:/\\-])[-+]?\d+(?![\w.:/\\]|\.\d|-\d))"
    r"|(?P<word>(?<![\w\\.])[A-Za-z][A-Za-z0-9_]{2,}(?!\w))"
)
VERSION_BEFORE = re.compile(r"version[^\n\d]{0,3}$", re.IGNORECASE)
KEEP_WORDS = {"nan", "null", "none", "true", "false", "inf", "infinity", "xml", "utf"}
TAG = re.compile(r"<[^>]*>")
JSON_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')
JSON_KEY = re.compile(r'"(?:[^"\\]|\\.)*"(?=\s*:)')


@dataclass(frozen=True)
class Token:
    part: int
    start: int
    end: int
    kind: str
    text: str


@dataclass
class Part:
    name: str  # zip member name, or "" for a plain file
    text: str
    codec: str
    mode: str  # "text", "xml" or "json"
    kinds: frozenset[str]


def _mode(name: str, text: str) -> str:
    if name.lower().endswith(".json") or text.lstrip()[:1] in ("{", "["):
        return "json"
    if text.lstrip().startswith("<"):
        return "xml"
    return "text"


def _spans(pattern: re.Pattern[str], text: str) -> list[tuple[int, int]]:
    return [m.span() for m in pattern.finditer(text)]


NUMBER_CELL = re.compile(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")
LINE = re.compile(r"[^\n]+")
CELL_SPLIT = re.compile(r"[\t,;]")


def _structure_lines(text: str) -> list[tuple[int, int]]:
    """Spans of the lines that hold no numeric cell: titles, headers, label rows."""
    return [
        m.span()
        for m in LINE.finditer(text)
        if not any(
            NUMBER_CELL.fullmatch(cell.strip().strip('"'))
            for cell in CELL_SPLIT.split(m.group(0))
        )
    ]


def _inside(spans: list[tuple[int, int]], start: int, end: int) -> bool:
    """spans are sorted and do not overlap, as finditer yields them."""
    i = bisect.bisect_right(spans, (start, float("inf"))) - 1
    return i >= 0 and spans[i][0] <= start and end <= spans[i][1]


class Document:
    """A file as a list of text parts whose values can be nudged."""

    def __init__(self, data: bytes, parts: list[Part], *, archive: bool) -> None:
        self.data = data
        self.parts = parts
        self.archive = archive
        self._tokens: list[Token] | None = None

    @classmethod
    def parse(cls, name: str, data: bytes) -> "Document | None":
        if is_zip(data):
            parts = []
            try:
                with zipfile.ZipFile(io.BytesIO(data)) as z:
                    for info in z.infolist():
                        lower = info.filename.lower()
                        if lower.endswith("sharedstrings.xml"):
                            kinds = frozenset(KINDS)
                        elif "worksheets/" in lower and lower.endswith(".xml"):
                            kinds = frozenset(
                                {DECIMAL}
                            )  # whole numbers here are string indices
                        else:
                            continue
                        decoded = decode(z.read(info))
                        if decoded is not None:
                            parts.append(
                                Part(
                                    info.filename, decoded[0], decoded[1], "xml", kinds
                                )
                            )
            except (zipfile.BadZipFile, NotImplementedError, RuntimeError):
                return None
            return cls(data, parts, archive=True)
        decoded = decode(data)
        if decoded is None:
            return None
        text, codec = decoded
        return cls(
            data,
            [Part("", text, codec, _mode(name, text), frozenset(KINDS))],
            archive=False,
        )

    def tokens(self) -> list[Token]:
        if self._tokens is None:
            self._tokens = self._find_tokens()
        return self._tokens

    def _find_tokens(self) -> list[Token]:
        out: list[Token] = []
        for index, part in enumerate(self.parts):
            skip = _spans(TAG, part.text) if part.mode == "xml" else []
            emails = _spans(EMAIL, part.text)
            structure = _structure_lines(part.text) if part.mode == "text" else []
            keys = _spans(JSON_KEY, part.text) if part.mode == "json" else []
            strings = _spans(JSON_STRING, part.text) if part.mode == "json" else []
            for m in TOKEN.finditer(part.text):
                kind = m.lastgroup or ""
                start, end = m.span()
                if (
                    kind not in part.kinds
                    or _inside(skip, start, end)
                    or _inside(keys, start, end)
                    or _inside(emails, start, end)
                ):
                    continue
                text = m.group(0)
                if kind == WORD:
                    if (
                        text.lower() in KEEP_WORDS
                        or (part.mode == "json" and not _inside(strings, start, end))
                        or _inside(structure, start, end)
                    ):
                        continue
                elif kind == DECIMAL and VERSION_BEFORE.search(
                    part.text[max(0, start - 16) : start]
                ):
                    continue
                out.append(Token(index, start, end, kind, text))
        return out

    def _distinct_nudges(
        self, scrubber: Scrubber, chosen: list[Token]
    ) -> dict[tuple[str, str], str]:
        """Whole numbers and words are often names ("Patient 001"), so two different
        ones must not come out the same, nor match one that is left as it is."""
        nudged = {(t.part, t.start) for t in chosen}
        taken = {
            (t.kind, t.text)
            for t in self.tokens()
            if t.kind != DECIMAL and (t.part, t.start) not in nudged
        }
        issued: dict[tuple[str, str], str] = {}
        for t in sorted(chosen, key=lambda t: (t.part, t.start)):
            key = (t.kind, t.text)
            if t.kind == DECIMAL or key in issued:
                continue
            out = nudge(scrubber, t)
            for salt in range(1, 40):
                if out != t.text and (t.kind, out) not in taken:
                    break
                out = nudge(scrubber, t, salt)
            taken.add((t.kind, out))
            issued[key] = out
        return issued

    def render(self, scrubber: Scrubber, tokens: list[Token]) -> bytes:
        """The file with each of these tokens nudged."""
        per_part: dict[int, list[Token]] = {}
        for t in tokens:
            per_part.setdefault(t.part, []).append(t)
        texts: dict[int, str] = {}
        issued = self._distinct_nudges(scrubber, tokens)
        for index, chosen in per_part.items():
            text = self.parts[index].text
            pieces: list[str] = []
            at = 0
            for t in sorted(chosen, key=lambda t: t.start):
                pieces.append(text[at : t.start])
                pieces.append(issued.get((t.kind, t.text)) or nudge(scrubber, t))
                at = t.end
            pieces.append(text[at:])
            texts[index] = "".join(pieces)
        if not self.archive:
            part = self.parts[0]
            return _encode(texts.get(0, part.text), part.codec)
        replace = {
            self.parts[i].name: _encode(text, self.parts[i].codec)
            for i, text in texts.items()
        }
        out = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(self.data)) as src, zipfile.ZipFile(
            out, "w"
        ) as dst:
            for info in src.infolist():
                new_info = zipfile.ZipInfo(info.filename, info.date_time)
                new_info.compress_type = info.compress_type
                new_info.external_attr = info.external_attr
                dst.writestr(new_info, replace.get(info.filename, src.read(info)))
        return out.getvalue()


def _encode(text: str, codec: str) -> bytes:
    if codec.startswith("utf-16"):
        bom = b"\xff\xfe" if codec.endswith("le") else b"\xfe\xff"
        return bom + text.encode(codec)
    return text.encode(codec)


def nudge(scrubber: Scrubber, token: Token, salt: int = 0) -> str:
    if token.kind == DECIMAL:
        return scrubber.nudge_decimal(token.text)
    if token.kind == INT:
        return scrubber.nudge_int(token.text, salt)
    return scrubber.nudge_word(token.text, salt)
