"""Canonical file-date fields used by library evidence and mutation."""

import re
from datetime import date


DATE_TAGS = {
    "flac": {"date": "DATE", "release_date": "RELEASEDATE", "original_date": "ORIGINALDATE"},
    "mp3": {"date": "TDRC", "release_date": "TDRL", "original_date": "TDOR"},
}
RELEASE_DATE_DESCRIPTION = (
    "Independent release date, separate from date (FLAC DATE / ID3 TDRC). "
    "Use YYYY, YYYY-MM or YYYY-MM-DD. Empty string removes the tag. "
    "Supported for FLAC RELEASEDATE and existing ID3v2.4 TDRL."
)


def valid_release_date(value: object, *, allow_empty: bool = False) -> bool:
    if allow_empty and value == "":
        return True
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}(?:-[0-9]{2}){0,2}", value):
        return False
    parts = [int(part) for part in value.split("-")]
    try:
        date(*(parts + [1] * (3 - len(parts))))
    except ValueError:
        return False
    return True
