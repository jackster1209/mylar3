"""Canonical identity for releases moving through acquisition.

The legacy acquisition path reconstructs parts of a release name in several
modules.  This small value object gives those modules one stable key while
allowing the existing parsers to be migrated incrementally.
"""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re
import unicodedata


_ANNUAL_RE = re.compile(r"\bannual\b", re.IGNORECASE)
_SPACE_RE = re.compile(r"\s+")
_SERIES_PUNCTUATION_RE = re.compile(r"[^\w]+", re.UNICODE)


def normalize_series(value):
    value = unicodedata.normalize("NFKC", str(value or "")).casefold()
    value = value.replace("&", " and ")
    value = _SERIES_PUNCTUATION_RE.sub(" ", value)
    return _SPACE_RE.sub(" ", value).strip()


def normalize_year(value):
    match = re.search(r"(?:19|20)\d{2}", str(value or ""))
    return match.group(0) if match else ""


def normalize_issue(value):
    raw = str(value or "")
    fractions = {"\u00bd": ".5", "\u00bc": ".25", "\u00be": ".75"}
    for fraction, decimal in fractions.items():
        raw = raw.replace(fraction, decimal)
    raw = unicodedata.normalize("NFKC", raw).strip().casefold()
    raw = re.sub(r"^(?:issue|no\.?|#)\s*", "", raw)
    raw = _SPACE_RE.sub("", raw)
    raw = re.sub(r"^([+-]?)\.", r"\g<1>0.", raw)
    if re.fullmatch(r"[-+]?\d+(?:\.\d+)?", raw):
        try:
            normalized = format(Decimal(raw).normalize(), "f")
            return normalized.rstrip("0").rstrip(".") if "." in normalized else normalized
        except InvalidOperation:
            pass
    return raw


@dataclass(frozen=True)
class ReleaseIdentity:
    series: str
    issue: str = ""
    issue_end: str = ""
    year: str = ""
    volume: str = ""
    edition: str = ""
    publisher: str = ""
    language: str = ""
    book_type: str = ""
    annual: bool = False
    confidence: float = 1.0

    @classmethod
    def from_mapping(cls, value):
        series = value.get("series") or value.get("ComicName") or ""
        edition = value.get("edition") or value.get("Edition") or ""
        book_type = value.get("book_type") or value.get("Type") or ""
        annual = bool(value.get("annual")) or bool(
            _ANNUAL_RE.search(" ".join((str(series), str(edition), str(book_type))))
        )
        return cls(
            series=series,
            issue=value.get("issue") or value.get("issue_number") or value.get("IssueNumber") or value.get("Issue_Number") or "",
            issue_end=value.get("issue_end") or "",
            year=value.get("year") or value.get("ComicYear") or value.get("SeriesYear") or "",
            volume=value.get("volume") or value.get("Volume") or "",
            edition=edition,
            publisher=value.get("publisher") or value.get("Publisher") or "",
            language=value.get("language") or value.get("Language") or "",
            book_type=book_type,
            annual=annual,
            confidence=float(value.get("confidence", 1.0)),
        )

    def canonical(self):
        return {
            "annual": bool(self.annual),
            "book_type": normalize_series(self.book_type),
            "edition": normalize_series(self.edition),
            "issue": normalize_issue(self.issue),
            "issue_end": normalize_issue(self.issue_end),
            "language": normalize_series(self.language),
            "publisher": normalize_series(self.publisher),
            "series": normalize_series(self.series),
            "volume": normalize_issue(self.volume),
            "year": normalize_year(self.year),
        }

    @property
    def key(self):
        payload = json.dumps(self.canonical(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def matches(self, other):
        if not isinstance(other, ReleaseIdentity):
            other = ReleaseIdentity.from_mapping(other)
        left = self.canonical()
        right = other.canonical()
        required = ("series", "issue", "year", "volume", "annual")
        for field in required:
            if left[field] and right[field] and left[field] != right[field]:
                return False
        return True
