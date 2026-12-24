"""Read the product id and the version date out of a .gme file's header."""

from __future__ import annotations

import re
import struct
from pathlib import Path

from tiptoi_linux.i18n import _
from tiptoi_linux.pen._base import PenError

GME_PRODUCT_ID_OFFSET = 0x14
GME_HEADER_OFFSET = 0x20
GME_HEADER_READ_BYTES = 0x100

# the yyyymmdd date that ends the header text, e.g. "...Wieso Weshalb Warum 20231015" -> "20231015"
_TRAILING_DATE_RE = re.compile(r"(\d{8})$")


def _read_header(path: Path) -> bytes:
    try:
        with open(path, "rb") as handle:
            return handle.read(GME_HEADER_READ_BYTES)
    except OSError as exc:
        raise PenError(_("cannot read {path}: {error}").format(path=path, error=exc)) from exc


def read_gme_product_id(path: Path) -> int | None:
    """The id the pen matches against a book's activation symbol; None if the header has none."""
    data = _read_header(path)
    if len(data) < GME_PRODUCT_ID_OFFSET + 4:
        return None
    # WHY: verified on 2026-12-25 against all 321 catalog files - this little-endian uint32 always
    # equals the catalog's Items._id. 0 is not a product.
    (product_id,) = struct.unpack_from("<I", data, GME_PRODUCT_ID_OFFSET)
    return product_id or None


def read_gme_version(path: Path) -> str | None:
    data = _read_header(path)

    # WHY: verified against 32/32 catalog titles on a real pen on 2026-09-28 - every .gme's header
    # starts at this offset and its NUL-terminated ASCII text ends in the installed yyyymmdd date
    text_bytes = data[GME_HEADER_OFFSET:].split(b"\0", 1)[0]
    try:
        text = text_bytes.decode("ascii")
    except UnicodeDecodeError:
        return None

    match = _TRAILING_DATE_RE.search(text)
    return match.group(1) if match else None
