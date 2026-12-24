"""Fetch, parse, and cache the Ravensburger tiptoi product catalog."""

from __future__ import annotations

import csv
import io
import os
import tempfile
import time
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path

from tiptoi_linux.net import https_opener
from tiptoi_linux.errors import TiptoiError
from tiptoi_linux.i18n import _

CATALOG_URL = "https://cdn.ravensburger.de/db/tiptoi.csv"
DEFAULT_MAX_AGE_SECONDS = 86400
MAX_CATALOG_BYTES = 4 * 1024 * 1024
GME_SUFFIX = ".gme"


class CatalogError(TiptoiError):
    """Raised for catalog network or parse failures."""


@dataclass(frozen=True)
class Product:
    version: str
    url: str
    name: str
    product_id: int | None = None
    # WHY: a few series (quiz cards, figures, mini play worlds) use one id for several files, so the
    # id alone doesn't identify those titles
    shares_id: bool = False


@dataclass(frozen=True)
class Catalog:
    products: tuple[Product, ...]

    def by_name(self, name: str) -> Product | None:
        # SHORTCUT: linear scan over 321 products, index by name if the catalog grows past a few thousand
        for product in self.products:
            if product.name == name:
                return product
        return None

    def search(self, term: str) -> list[Product]:
        needle = term.lower()
        return [product for product in self.products if needle in product.name.lower()]


@dataclass(frozen=True)
class LoadedCatalog:
    catalog: Catalog
    # WHY: set when the network refresh failed and the catalog came from an expired cache instead;
    # callers decide how to surface it (the CLI prints a warning, the GUI marks the status bar)
    stale_reason: str | None = None


def is_safe_file_name(name: str) -> bool:
    if name in ("", ".", ".."):
        return False
    if "/" in name or "\\" in name or "\0" in name:
        return False
    return name == Path(name).name


def gme_file_name(product: Product) -> str:
    """The file name a product has in the download cache and on the pen."""
    if not is_safe_file_name(product.name):
        raise CatalogError(_("refusing unsafe product name: {name!r}").format(name=product.name))
    return f"{product.name}{GME_SUFFIX}"


def _comparable_name(name: str) -> str:
    return " ".join(name.replace("_", " ").split()).casefold()


def is_same_title(product: Product, file_name: str, product_id: int | None) -> bool:
    """Whether a .gme file with this name and header product id is the given catalog title.

    The pen itself goes by the id, so a renamed file is still the same title. The name only decides
    where the id is unknown or shared by several titles.
    """
    if product.product_id is None or product_id is None:
        try:
            return gme_file_name(product).casefold() == file_name.casefold()
        except CatalogError:
            return False  # an unsafe catalog name can't be a file on the pen
    if product.product_id != product_id:
        return False
    if not product.shares_id:
        return True
    stem = file_name[: -len(GME_SUFFIX)] if file_name.lower().endswith(GME_SUFFIX) else file_name
    return _comparable_name(product.name) == _comparable_name(stem)


def _parse_product_id(value: str) -> int | None:
    value = value.strip()
    return int(value) if value.isascii() and value.isdigit() and int(value) > 0 else None


def _fallback_name(url: str) -> str:
    basename = urllib.parse.unquote(url.rsplit("/", 1)[-1])
    if basename.lower().endswith(GME_SUFFIX):
        return basename[: -len(GME_SUFFIX)]
    return basename


def parse_catalog(text: str) -> Catalog:
    rows = [row for row in csv.reader(io.StringIO(text)) if row]

    item_rows = rows
    for idx, row in enumerate(rows):
        if row[0].strip() == "Items._id":
            item_rows = rows[idx + 1 :]
            break
    # WHY: if the header row is missing/renamed, fall back to scanning everything - the
    # 4-field/non-empty-url/.gme filter below is selective enough to reject header/firmware rows

    products: list[Product] = []
    for row in item_rows:
        if len(row) != 4:
            continue
        raw_id, version, url, file_name = row
        if not url:
            continue
        if not url.lower().endswith(GME_SUFFIX):
            # excludes non-product rows (e.g. the OTA firmware .bin row)
            continue
        name = file_name if file_name else _fallback_name(url)
        products.append(Product(version=version, url=url, name=name, product_id=_parse_product_id(raw_id)))

    id_counts = Counter(product.product_id for product in products)
    return Catalog(
        products=tuple(
            replace(product, shares_id=product.product_id is not None and id_counts[product.product_id] > 1)
            for product in products
        )
    )


def cache_path() -> Path:
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg_cache) if xdg_cache else Path.home() / ".cache"
    return base / "tiptoi-linux" / "tiptoi.csv"


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=path.parent, prefix=".tiptoi-", suffix=".tmp")
    try:
        try:
            handle = os.fdopen(fd, "w", encoding="latin-1")
        except BaseException:
            os.close(fd)  # WHY: fdopen failed before wrapping fd in a file object, so nothing else owns it
            raise
        with handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())  # WHY: without this, rename metadata can hit disk before the data does
        os.replace(tmp_path, path)  # WHY: atomic rename so an interrupted write never leaves a truncated cache
    except BaseException:
        Path(tmp_path).unlink(missing_ok=True)
        raise


def download_catalog(
    url: str = CATALOG_URL,
    *,
    cache: Path | None = None,
    opener: urllib.request.OpenerDirector = https_opener,
) -> Catalog:
    scheme = urllib.parse.urlparse(url).scheme
    if scheme != "https":
        # WHY: the catalog is a trust boundary for later .gme downloads; never follow a downgrade to http
        raise CatalogError(_("refusing to download catalog over non-https URL: {url}").format(url=url))

    target = cache_path() if cache is None else cache

    try:
        with opener.open(url, timeout=30) as response:
            raw = response.read(MAX_CATALOG_BYTES + 1)
    except OSError as exc:  # covers URLError, HTTPError, and timeouts
        raise CatalogError(_("failed to download catalog from {url}: {error}").format(url=url, error=exc)) from exc

    if len(raw) > MAX_CATALOG_BYTES:
        raise CatalogError(
            _("catalog response from {url} exceeds {max_bytes} bytes").format(url=url, max_bytes=MAX_CATALOG_BYTES)
        )

    # WHY: the server reports ISO-8859 and the content is ASCII today; latin-1 decodes
    # any byte sequence without raising, unlike utf-8 which could fail on future input
    text = raw.decode("latin-1")
    catalog = parse_catalog(text)
    if not catalog.products:
        # WHY: parse-then-validate-then-write so an HTML error page or empty 200 never clobbers a good cache
        raise CatalogError(
            _("catalog downloaded from {url} has zero products; refusing to overwrite cache").format(url=url)
        )

    try:
        _atomic_write(target, text)
    except OSError as exc:
        raise CatalogError(_("cannot write catalog cache at {path}: {error}").format(path=target, error=exc)) from exc

    return catalog


def load_catalog(
    *,
    force: bool = False,
    max_age: int = DEFAULT_MAX_AGE_SECONDS,
    url: str = CATALOG_URL,
    cache: Path | None = None,
    allow_stale: bool = True,
) -> LoadedCatalog:
    path = cache_path() if cache is None else cache

    if not force:
        try:
            age = time.time() - path.stat().st_mtime
        except FileNotFoundError:
            age = None
        except OSError as exc:
            raise CatalogError(_("cannot read catalog cache at {path}: {error}").format(path=path, error=exc)) from exc
        # WHY: also reject a negative age so clock skew or a restored backup can't pin a stale cache forever
        if age is not None and 0 <= age < max_age:
            try:
                text = path.read_text(encoding="latin-1")
            except OSError as exc:
                raise CatalogError(
                    _("cannot read catalog cache at {path}: {error}").format(path=path, error=exc)
                ) from exc
            return LoadedCatalog(parse_catalog(text))

    try:
        return LoadedCatalog(download_catalog(url, cache=path))
    except CatalogError as exc:
        if not allow_stale:
            raise
        try:
            text = path.read_text(encoding="latin-1")
        except FileNotFoundError:
            raise CatalogError(
                _("{error}; no cached catalog available at {path}").format(error=exc, path=path)
            ) from exc
        except OSError as read_exc:
            raise CatalogError(
                _("cannot read catalog cache at {path}: {error}").format(path=path, error=read_exc)
            ) from read_exc
        return LoadedCatalog(parse_catalog(text), stale_reason=str(exc))
