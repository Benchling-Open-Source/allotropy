"""Shape-preserving anonymization for instrument export files.

The rules follow "Test Data" in CLAUDE.md: replace customer-unique identifiers,
keep each value's shape (length, separators, token count) so the parser behaves
the same, and replace a given value the same way everywhere it appears.

Nothing here is a guarantee. Free text (comments, sample and method names) is not
touched unless it is passed in as an extra term. Every scrubbed file must still be
read by a person before it is shared.
"""

from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
import hashlib
import io
import json
import math
import re
from typing import Any
import zipfile

FULL = "full"
CONSERVATIVE = "conservative"
LEVELS = (FULL, CONSERVATIVE)

# Folders that name no one.
GENERIC_PROFILE_DIRS = {"public", "shared", "default", "all users", "user", "users"}

# A label is a cell that names the field the next cell holds. Matched as whole
# words (split on punctuation and camelCase), so "AssignedQuantity" is not a
# "signed" field but "InstrumentSerialNumber" is a "serial" one.
LABEL_WORDS = {
    "serial",
    "operator",
    "user",
    "username",
    "analyst",
    "owner",
    "computer",
    "hostname",
    "machine",
    "author",
    "license",
    "licence",
    "barcode",
    "asset",
    "employee",
    "client",
    "customer",
    "project",
    "site",
    "signature",
    "signed",
}
LABEL_PHRASES = ("created by", "modified by", "host name", "signed by", "logged in")
# Values that mean "nothing here". Parsers read them, so they stay as they are.
SENTINELS = {
    "",
    "-",
    "--",
    "n/a",
    "na",
    "none",
    "null",
    "nan",
    "unknown",
    "not specified",
    "unspecified",
    "not available",
    "?",
    "0",
}
_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")


def is_label(text: str) -> bool:
    words = [w.lower() for w in _WORD.findall(text)]
    if LABEL_WORDS.intersection(words):
        return True
    joined = " ".join(words)
    return any(phrase in joined for phrase in LABEL_PHRASES)


def is_sentinel(value: str) -> bool:
    return value.strip(" \t\"'").lower() in SENTINELS


INTEGER = re.compile(r"([-+]?)(\d+)")
DECIMAL = re.compile(r"([-+]?)(\d+)\.(\d+)([eE][-+]?\d+)?")

UNC_HOST = re.compile(r"(?<![\\\w])(\\\\)([A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*)(?=\\)")
WIN_USER = re.compile(r"([A-Za-z]:[\\/]+Users[\\/]+)([^\\/\s\"',;<>|]+)", re.IGNORECASE)
POSIX_USER = re.compile(r"(/Users/|/home/)([^/\s\"',;<>|]+)")
EMAIL = re.compile(
    r"([A-Za-z0-9._%+-]+)@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})"
)
GUID = re.compile(r"\b[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\b")
IPV4 = re.compile(
    r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\d.])"
)
# "Serial Number<TAB>123", "Operator: jsmith", "\"User Name\",\"jsmith\"", and
# a label in any later column ("Instrument,PR-9000,Serial Number,SN-1").
LABEL_LINE = re.compile(
    r"(?m)(?:^|(?<=[\t,]))(?P<k>[^\t,:=\r\n]+)(?P<sep>[\t,:=]+ ?)(?P<v>[^\t,\r\n]+)"
)
# <Operator>jsmith</Operator>
LABEL_ELEMENT = re.compile(r"(<(?P<tag>[\w.:-]+)(?:\s[^<>]*)?>)(?P<v>[^<]+)(</)")
# Operator="jsmith"
LABEL_ATTRIBUTE = re.compile(r"(\b(?P<k>[\w.:-]+)\s*=\s*\")(?P<v>[^\"]*)(\")")

# Office properties that no parser reads and that name the author or the tenant.
OFFICE_PROPERTY_ELEMENTS = re.compile(
    r"(<(?:\w+:)?(?:creator|lastModifiedBy|Company|Manager|_AuthorEmail|_AuthorEmailDisplayName|"
    r"_EmailSubject|_PreviousAdHocReviewCycleID|Application_Author)[^>]*>)[^<]*(</)"
)
SENSITIVITY_LABEL = re.compile(r"MSIP_Label_[A-Za-z0-9_-]*")

TEXT_MEMBER_SUFFIXES = (
    ".xml",
    ".rels",
    ".json",
    ".txt",
    ".csv",
    ".tsv",
    ".log",
    ".acaml",
    ".mtd",
)


class Scrubber:
    """Replaces identifiers consistently: one value always becomes one token."""

    def __init__(
        self, seed: str, extra_terms: Iterable[str] = (), amount: float = 0.0
    ) -> None:
        self._seed = seed.encode()
        self.amount = amount  # fraction, 0.02 for 2%
        self.terms = [t for t in extra_terms if t]
        self._term_pattern = (
            re.compile(
                "|".join(
                    re.escape(t) for t in sorted(self.terms, key=len, reverse=True)
                ),
                re.IGNORECASE,
            )
            if self.terms
            else None
        )

    # -- tokens ---------------------------------------------------------------

    def _stream(self, value: str, n: int) -> bytes:
        return hashlib.shake_256(self._seed + b"\0" + value.encode()).digest(max(n, 1))

    def token(self, value: str) -> str:
        """Same length and character classes as value, derived from it and the seed."""
        stream = self._stream(value, len(value))
        out = []
        for ch, b in zip(value, stream, strict=False):
            if ch.isdigit() and ch.isascii():
                out.append(str(b % 10))
            elif ch.isalpha():
                letter = chr(ord("a") + b % 26)
                out.append(letter.upper() if ch.isupper() else letter)
            else:
                out.append(ch)
        result = "".join(out)
        if result == value and any(c.isalnum() for c in value):
            # Never hand back the original: step the first letter or digit.
            chars = list(result)
            for i, c in enumerate(chars):
                if c.isalnum():
                    chars[i] = (
                        ("1" if c == "0" else "0")
                        if c.isdigit()
                        else ("b" if c.lower() == "a" else "a")
                    )
                    if c.isupper():
                        chars[i] = chars[i].upper()
                    break
            result = "".join(chars)
        return result

    def hex_token(self, value: str) -> str:
        stream = self._stream("hex:" + value, len(value))
        upper = value == value.upper()
        out = []
        for ch, b in zip(value, stream, strict=False):
            if ch == "-":
                out.append(ch)
            else:
                digit = "0123456789abcdef"[b % 16]
                out.append(digit.upper() if upper else digit)
        result = "".join(out)
        return (
            result if result.lower() != value.lower() else self.hex_token(value + "\0")
        )

    # -- numbers --------------------------------------------------------------

    def nudge_decimal(self, token: str) -> str:
        """A decimal number nudged by up to self.amount of its value, written with
        the same sign, decimal places, exponent and integer width. The same input
        always gives the same output, so replicates stay equal. Anything that is not
        a plain decimal is returned as is."""
        m = DECIMAL.fullmatch(token)
        if not self.amount or m is None:
            return token
        sign, whole, frac, exponent = (
            m.group(1),
            m.group(2),
            m.group(3),
            m.group(4) or "",
        )
        value = float(token)
        if value == 0 or not math.isfinite(value):
            return token
        stream = self._stream("num:" + token, 2)
        direction = 1 if stream[0] % 2 else -1
        magnitude = self.amount * (0.25 + 0.75 * stream[1] / 255)
        decimals = len(frac)
        mantissa = abs(float(f"{whole}.{frac}"))

        width = (
            len(whole) + 1 + decimals if whole.startswith("0") and len(whole) > 1 else 0
        )

        def write(x: float) -> str:
            return sign + f"{x:.{decimals}f}".zfill(width) + exponent

        out = write(mantissa * (1 + direction * magnitude))
        if out == token:
            # Too small to move at this precision: step the last digit instead.
            step = 10.0**-decimals
            out = write(
                mantissa + step if mantissa - step <= 0 else mantissa + direction * step
            )
        return out

    def nudge_int(self, token: str, salt: int = 0) -> str:
        """A whole number moved by up to self.amount of its value (at least 1), with the
        same sign and leading zeros. 0 stays 0, and a positive number stays positive."""
        m = INTEGER.fullmatch(token)
        if not self.amount or m is None:
            return token
        sign, digits = m.group(1), m.group(2)
        value = int(digits)
        if value == 0:
            return token
        stream = self._stream(f"int:{token}#{salt}" if salt else "int:" + token, 2)
        direction = 1 if stream[0] % 2 else -1
        delta = max(1, round(value * self.amount * (0.25 + 0.75 * stream[1] / 255)))
        new = value + direction * delta
        if new <= 0:
            new = value + delta
        width = len(digits) if digits.startswith("0") else 0
        return sign + str(new).zfill(width)

    def nudge_word(self, token: str, salt: int = 0) -> str:
        """A word with a few characters swapped for others of the same kind (digit for
        digit, upper for upper, lower for lower). Length and shape are unchanged."""
        if not self.amount:
            return token
        positions = [i for i, c in enumerate(token) if c.isalnum() and c.isascii()]
        if not positions:
            return token
        count = max(1, round(len(token) * self.amount))
        stream = self._stream(
            f"word:{token}#{salt}" if salt else "word:" + token, 2 * count + 2
        )
        chars = list(token)
        for n in range(min(count, len(positions))):
            i = positions[stream[2 * n] % len(positions)]
            c = chars[i]
            alphabet = (
                "0123456789"
                if c.isdigit()
                else "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
                if c.isupper()
                else "abcdefghijklmnopqrstuvwxyz"
            )
            pick = alphabet[stream[2 * n + 1] % len(alphabet)]
            chars[i] = (
                pick if pick != c else alphabet[(alphabet.index(c) + 1) % len(alphabet)]
            )
        return "".join(chars)

    # -- text -----------------------------------------------------------------

    def scrub_text(self, text: str, level: str = FULL) -> tuple[str, Counter[str]]:
        counts: Counter[str] = Counter()

        def apply(
            label: str, pattern: re.Pattern[str], repl: Callable[[re.Match[str]], str]
        ) -> None:
            nonlocal text
            text, n = pattern.subn(repl, text)
            if label:
                counts[label] += n

        def unc(m: re.Match[str]) -> str:
            host = m.group(2)
            return m.group(1) + ("example.net" if "." in host else self.token(host))

        def user_dir(m: re.Match[str]) -> str:
            name = m.group(2)
            if name.lower() in GENERIC_PROFILE_DIRS:
                return m.group(0)
            counts["user path"] += 1
            return m.group(1) + self.token(name)

        def email(m: re.Match[str]) -> str:
            return f"{self.token(m.group(1))}@example.com"

        if self._term_pattern is not None:
            apply("known term", self._term_pattern, lambda m: self.token(m.group(0)))
        apply("unc host", UNC_HOST, unc)
        apply("", WIN_USER, user_dir)
        apply("", POSIX_USER, user_dir)
        apply("email", EMAIL, email)
        if level == FULL:
            apply("guid", GUID, lambda m: self.hex_token(m.group(0)))
            apply("ip", IPV4, lambda m: self.token(m.group(0)))

            def labelled(key: str, value: str) -> str | None:
                if is_label(key) and not is_sentinel(value):
                    counts["labelled field"] += 1
                    return self.token(value)
                return None

            def line(m: re.Match[str]) -> str:
                new = labelled(m["k"], m["v"])
                return m.group(0) if new is None else f"{m['k']}{m['sep']}{new}"

            def element(m: re.Match[str]) -> str:
                new = labelled(m["tag"], m["v"])
                return m.group(0) if new is None else f"{m.group(1)}{new}{m.group(4)}"

            def attribute(m: re.Match[str]) -> str:
                new = labelled(m["k"], m["v"])
                return m.group(0) if new is None else f"{m.group(1)}{new}{m.group(4)}"

            apply("", LABEL_LINE, line)
            apply("", LABEL_ELEMENT, element)
            apply("", LABEL_ATTRIBUTE, attribute)
        return text, +counts

    def _scrub_json_node(self, node: Any, counts: Counter[str], level: str) -> Any:
        if isinstance(node, dict):
            out = {}
            for k, v in node.items():
                if (
                    level == FULL
                    and isinstance(v, str)
                    and is_label(str(k))
                    and not is_sentinel(v)
                ):
                    counts["labelled field"] += 1
                    out[k] = self.token(v)
                else:
                    out[k] = self._scrub_json_node(v, counts, level)
            return out
        if isinstance(node, list):
            return [self._scrub_json_node(v, counts, level) for v in node]
        if isinstance(node, str):
            scrubbed, c = self.scrub_text(node, level)
            counts.update(c)
            return scrubbed
        return node


@dataclass
class Scrubbed:
    data: bytes
    counts: Counter[str]


def decode(data: bytes) -> tuple[str, str] | None:
    """(text, codec) such that text.encode(codec) restores data, or None for binary."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return (
                data.decode("utf-16"),
                "utf-16-le" if data[:2] == b"\xff\xfe" else "utf-16-be",
            )
        except UnicodeError:
            return None
    if b"\x00" in data[:8192]:
        return None
    bom = data.startswith(b"\xef\xbb\xbf")
    try:
        return (
            data.decode("utf-8-sig" if bom else "utf-8"),
            "utf-8-sig" if bom else "utf-8",
        )
    except UnicodeError:
        return data.decode("latin-1"), "latin-1"


def _encode(text: str, codec: str) -> bytes:
    if codec.startswith("utf-16"):
        # str.decode("utf-16") consumed the BOM; put it back.
        bom = b"\xff\xfe" if codec.endswith("le") else b"\xfe\xff"
        return bom + text.encode(codec)
    return text.encode(codec)


def is_zip(data: bytes) -> bool:
    """A zip starts with its local header. is_zipfile alone also accepts an old
    .xls whose tail happens to hold a zip directory."""
    return data.startswith(b"PK\x03\x04") and zipfile.is_zipfile(io.BytesIO(data))


def scrub_bytes(
    scrubber: Scrubber, name: str, data: bytes, level: str = FULL
) -> Scrubbed | None:
    """Anonymized bytes for a text, JSON or zip-based file, or None when the file
    is a format these rules cannot read (the caller reports it for manual review)."""
    if is_zip(data):
        return _scrub_zip(scrubber, data, level)
    decoded = decode(data)
    if decoded is None:
        return None
    text, codec = decoded
    counts: Counter[str] = Counter()
    if name.lower().endswith(".json"):
        try:
            doc = json.loads(text)
        except ValueError:
            doc = None
        if doc is not None:
            scrubbed = json.dumps(
                scrubber._scrub_json_node(doc, counts, level),
                indent=2,
                ensure_ascii=False,
            )
            return Scrubbed(_encode(scrubbed, codec), counts)
    text, counts = scrubber.scrub_text(text, level)
    return Scrubbed(_encode(text, codec), counts)


def _scrub_zip(scrubber: Scrubber, data: bytes, level: str) -> Scrubbed | None:
    counts: Counter[str] = Counter()
    out = io.BytesIO()
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(out, "w") as dst:
            for info in src.infolist():
                content = src.read(info)
                lower = info.filename.lower()
                if lower.startswith("docprops/"):
                    decoded = decode(content)
                    if decoded is not None:
                        text, codec = decoded
                        text, n = OFFICE_PROPERTY_ELEMENTS.subn(r"\1\2", text)
                        text = SENSITIVITY_LABEL.sub(
                            lambda m: scrubber.token(m.group(0)), text
                        )
                        counts["office property"] += n
                        content = _encode(text, codec)
                elif (
                    lower.endswith(TEXT_MEMBER_SUFFIXES)
                    or "/" not in lower
                    and "." not in lower
                ):
                    decoded = decode(content)
                    if decoded is not None:
                        text, codec = decoded
                        text, c = scrubber.scrub_text(text, level)
                        counts.update(c)
                        content = _encode(text, codec)
                new_name = info.filename
                if level == FULL:
                    new_name = GUID.sub(
                        lambda m: scrubber.hex_token(m.group(0)), new_name
                    )
                new_info = zipfile.ZipInfo(new_name, info.date_time)
                new_info.compress_type = info.compress_type
                new_info.external_attr = info.external_attr
                dst.writestr(new_info, content)
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError):
        return None
    return Scrubbed(out.getvalue(), counts)


def leaked_terms(scrubber: Scrubber, data: bytes) -> list[str]:
    """Known terms still present in the output, in any of the encodings text is stored in."""
    found = []
    blobs = [data]
    if is_zip(data):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                blobs = (
                    [data]
                    + [z.read(i) for i in z.infolist()]
                    + [i.filename.encode() for i in z.infolist()]
                )
        except (zipfile.BadZipFile, NotImplementedError, RuntimeError):
            pass
    for term in scrubber.terms:
        needles = {term.lower().encode("utf-8"), term.lower().encode("utf-16-le")}
        for blob in blobs:
            low = blob.lower()
            if any(n in low for n in needles):
                found.append(term)
                break
    return found
