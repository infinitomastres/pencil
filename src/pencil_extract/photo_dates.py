"""Date staged photos from the upload time embedded in their S3 key.

Pencil's JPGs carry no EXIF, and the API's `date` field is offset
inconsistently (often +5h, sometimes not). Every S3 key, though, starts with
the upload time in epoch milliseconds, which matches S3's Last-Modified.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import piexif

from pencil_extract.config import school_tz

_EPOCH_MS_RE = re.compile(r"/(\d{13})[^/]*$")
_JPEG_SUFFIXES = {".jpg", ".jpeg"}


def upload_time(url: str) -> datetime | None:
    match = _EPOCH_MS_RE.search(urlsplit(url).path)
    if not match:
        return None
    return datetime.fromtimestamp(int(match.group(1)) / 1000, tz=timezone.utc)


def stamp(path: Path, url: str) -> bool:
    """Write the upload time into EXIF (school-local + offset) and file mtime."""
    when = upload_time(url)
    if when is None or path.suffix.lower() not in _JPEG_SUFFIXES:
        return False

    local = when.astimezone(school_tz())
    taken = local.strftime("%Y:%m:%d %H:%M:%S").encode()
    raw_offset = local.strftime("%z")
    offset = f"{raw_offset[:3]}:{raw_offset[3:]}".encode()

    try:
        exif = piexif.load(str(path))
    except Exception:
        exif = {"0th": {}, "Exif": {}, "GPS": {}, "1st": {}, "thumbnail": None}

    exif["0th"][piexif.ImageIFD.DateTime] = taken
    exif["Exif"][piexif.ExifIFD.DateTimeOriginal] = taken
    exif["Exif"][piexif.ExifIFD.DateTimeDigitized] = taken
    exif["Exif"][piexif.ExifIFD.OffsetTime] = offset
    exif["Exif"][piexif.ExifIFD.OffsetTimeOriginal] = offset
    exif["Exif"][piexif.ExifIFD.OffsetTimeDigitized] = offset

    piexif.insert(piexif.dump(exif), str(path))
    ts = when.timestamp()
    os.utime(path, (ts, ts))
    return True
