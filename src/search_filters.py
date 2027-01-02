"""Filters shared by desktop files, phone listings and cloud note queries."""
from pathlib import PurePath
import time
import unicodedata

# The desktop client uses rolling windows, including half of a 365-day year.
PERIODS = (0, 7, 30, 182.5, 365)
EXTENSIONS = {
    suffix: index for index, names in enumerate((
        "txt md pdf doc docx ppt pptx xls xlsx odt ods odp csv rtf pages numbers key epub wps et dps",
        "png jpg jpeg webp bmp tif tiff heic heif gif svg avif raw dng",
        "mp4 mkv avi webm mov m4v 3gp flv ts wmv mpg mpeg",
        "mp3 flac aac wav ogg m4a opus wma amr ape",
        "zip 7z rar tar xz gz bz2 zst tgz",
        "apk apks xapk rpm deb appimage exe msi",
    ), 2) for suffix in names.split()
}


def normalized(value):
    return unicodedata.normalize("NFKC", value).casefold()


def cutoff(period):
    if 0 < period < len(PERIODS):
        return time.time() - PERIODS[period] * 86400
    return 0


def matches(row, kind, since):
    if since and (row.get("mtime") or 0) < since:
        return False
    if not kind:
        return True
    if row.get("is_dir"):
        return kind == 1
    suffix = PurePath(row["name"]).suffix[1:].casefold()
    return EXTENSIONS.get(suffix, 8) == kind


def sort_key(row, order):
    name = normalized(row["name"])
    if order == 1:
        first = name
    elif order == 2:
        first = 0 if row["is_dir"] else -row.get("size", 0)
    elif order == 3:
        first = PurePath(name).suffix
    else:
        first = -(row.get("mtime") or 0)
    return first, name, row["path"]


def phone_indices(rows, keyword, kind, period, source, order):
    """Keep backend indices stable for selection, preview and file operations."""
    since, word = cutoff(period), normalized(keyword.strip())
    indices = [
        i for i, row in enumerate(rows)
        if (not source or row.get("searchSource", 0) & source)
        and (not word or word in normalized(row["name"]))
        and matches(row, kind, since)
    ]
    if order:
        indices.sort(key=lambda index: sort_key(rows[index], order - 1))
    return indices
