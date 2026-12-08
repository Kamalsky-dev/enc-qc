"""Step 1: fetch S-57 cells from NOAA.

Parses the NOAA ENC Product Catalog (ISO 19115 XML), selects cells, downloads only the
cells whose edition or update number changed since the last run, unpacks each one into
data/cells/<CELL>/ and writes data/manifest.csv.

Catalog:  https://charts.noaa.gov/ENCs/<NAME>_ENCProdCat_19115.xml
          NAME is a state (FL), Coast Guard district (07CGD) or region (08Region).
Cell zip: https://www.charts.noaa.gov/ENCs/<CELL>.zip
          holds ENC_ROOT/<CELL>/<CELL>.000 (base cell), .001, .002, ... (updates) and text files.

The base cell and its update files must stay together in one folder so GDAL applies the
updates. A new edition restarts the update count, so a cell folder is always replaced as a
whole: leftover update files from an older edition must never sit next to a new base cell.

A producer cancels a cell by issuing an update that sets the DSID edition to 0. NOAA's ISO
catalog keeps listing such cells as normal, so after unpacking we read the cell's own DSID
(updates applied) and mark it `cancelled` in the manifest. Later steps skip cancelled cells.
"""

from __future__ import annotations

import csv
import hashlib
import io
import logging
import re
import shutil
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

import requests
import shapely
import yaml
from lxml import etree
from requests.adapters import HTTPAdapter
from shapely.geometry import Polygon, box
from urllib3.util.retry import Retry

from enc_qc import __version__

log = logging.getLogger(__name__)

CATALOG_URL = "https://charts.noaa.gov/ENCs/{name}_ENCProdCat_19115.xml"
USER_AGENT = f"enc-qc/{__version__} (S-57 QC learning project)"
TIMEOUT_S = 60

NS = {
    "gmd": "http://www.isotc211.org/2005/gmd",
    "gco": "http://www.isotc211.org/2005/gco",
    "gml": "http://www.opengis.net/gml/3.2",
}
# Producer code (2), usage band 1-6, then 5 characters, e.g. US4FL1PQ
CELL_RE = re.compile(r"^[A-Z0-9]{2}[1-6][A-Z0-9]{5}$")

MANIFEST_FIELDS = [
    "cell",
    "title",
    "band",
    "scale",
    "edition",
    "update",
    "edition_date",
    "issue_date",
    "zip_url",
    "zip_sha256",
    "local_path",
    "status",
    "downloaded_at",
]

# Cell status in the manifest
ACTIVE = "active"
CANCELLED = "cancelled"
UNREADABLE = "unreadable"

# Change reasons
NEW = "new"
NEW_EDITION = "new edition"
NEW_UPDATE = "new update"
MISSING = "missing locally"
UNCHANGED = "unchanged"
REMOVED = "removed"
_DOWNLOAD_REASONS = {NEW, NEW_EDITION, NEW_UPDATE, MISSING}


# --------------------------------------------------------------------------- config


@dataclass
class AreaConfig:
    """Which cells to fetch. All filters are combined with AND; None means no filter."""

    catalog: str = "FL"
    name: str = ""  # shown on the report and dashboard, e.g. "Tampa Bay"
    title_regex: str | None = None
    bands: list[int] | None = None
    bbox: list[float] | None = None  # [min_lon, min_lat, max_lon, max_lat]
    s102_prefix: str | None = None  # S-102 bucket folder, e.g. "ed3.0.0/South_Florida/"

    @classmethod
    def from_yaml(cls, path: str | Path) -> AreaConfig:
        with open(path, encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
        unknown = set(raw) - {"catalog", "name", "title_regex", "bands", "bbox", "s102_prefix"}
        if unknown:
            raise ValueError(f"{path}: unknown keys {sorted(unknown)}")
        cfg = cls(**raw)
        if cfg.bbox is not None and len(cfg.bbox) != 4:
            raise ValueError(f"{path}: bbox needs 4 numbers [min_lon, min_lat, max_lon, max_lat]")
        return cfg


# --------------------------------------------------------------------------- catalog


@dataclass(frozen=True)
class CatalogEntry:
    cell: str
    title: str
    edition: int
    update: int
    edition_date: str  # catalog "revision" date = DSID UADT (when this edition was released)
    issue_date: str  # catalog "publication" date = DSID ISDT (when the latest update was issued)
    scale: int | None
    zip_url: str
    extent: shapely.Geometry | None = field(default=None, compare=False)  # lon/lat

    @property
    def band(self) -> int:
        return int(self.cell[2])


def parse_edition(text: str | None) -> tuple[int, int]:
    """NOAA writes edition and update as one string: '27.3' is edition 27, update 3."""
    m = re.fullmatch(r"\s*(\d+)(?:\.(\d+))?\s*", text or "")
    if not m:
        raise ValueError(f"unexpected edition string: {text!r}")
    return int(m.group(1)), int(m.group(2) or 0)


def _text(el, path: str) -> str | None:
    found = el.find(path, NS)
    return found.text.strip() if found is not None and found.text else None


def _ring(ring_el) -> list[tuple[float, float]]:
    # GML 3.2 in EPSG:4326 lists coordinates as "lat lon"; shapely wants (lon, lat).
    pts = []
    for pos in ring_el.iterfind("gml:pos", NS):
        lat, lon = map(float, pos.text.split())
        pts.append((lon, lat))
    return pts


def _parse_extent(ident) -> shapely.Geometry | None:
    polys = []
    for poly in ident.iterfind(".//gmd:EX_BoundingPolygon//gml:Polygon", NS):
        ext = poly.find("gml:exterior/gml:LinearRing", NS)
        if ext is None:
            continue
        holes = [_ring(r) for r in poly.iterfind("gml:interior/gml:LinearRing", NS)]
        shell = _ring(ext)
        if len(shell) >= 3:
            polys.append(shapely.make_valid(Polygon(shell, holes)))
    return shapely.union_all(polys) if polys else None


def parse_catalog(xml: bytes) -> list[CatalogEntry]:
    """Parse a NOAA ISO 19115 ENC Product Catalog into one entry per cell."""
    root = etree.fromstring(xml)
    entries = []
    for md in root.iterfind(".//gmd:MD_Metadata", NS):
        ident = md.find("gmd:identificationInfo/gmd:MD_DataIdentification", NS)
        if ident is None:
            continue
        cit = ident.find("gmd:citation/gmd:CI_Citation", NS)
        cell = _text(cit, "gmd:title/gco:CharacterString") if cit is not None else None
        edition_text = _text(cit, "gmd:edition/gco:CharacterString") if cit is not None else None
        if not cell or not CELL_RE.match(cell) or edition_text is None:
            continue  # the catalog's own series record, not a cell
        edition, update = parse_edition(edition_text)

        dates = {}
        for d in cit.iterfind("gmd:date/gmd:CI_Date", NS):
            code = d.find("gmd:dateType/gmd:CI_DateTypeCode", NS)
            if code is not None:
                dates[code.get("codeListValue")] = _text(d, "gmd:date/gco:Date")

        scale = _text(
            ident,
            "gmd:spatialResolution/gmd:MD_Resolution/gmd:equivalentScale/"
            "gmd:MD_RepresentativeFraction/gmd:denominator/gco:Integer",
        )
        url = _text(md, "gmd:distributionInfo//gmd:CI_OnlineResource/gmd:linkage/gmd:URL")
        entries.append(
            CatalogEntry(
                cell=cell,
                title=_text(cit, "gmd:alternateTitle/gco:CharacterString") or "",
                edition=edition,
                update=update,
                edition_date=dates.get("revision") or "",
                issue_date=dates.get("publication") or "",
                scale=int(scale) if scale else None,
                zip_url=url or f"https://www.charts.noaa.gov/ENCs/{cell}.zip",
                extent=_parse_extent(ident),
            )
        )
    return entries


def select(entries: list[CatalogEntry], cfg: AreaConfig) -> list[CatalogEntry]:
    pattern = re.compile(cfg.title_regex, re.IGNORECASE) if cfg.title_regex else None
    area = box(*cfg.bbox) if cfg.bbox else None
    out = []
    for e in entries:
        if cfg.bands and e.band not in cfg.bands:
            continue
        if pattern and not pattern.search(e.title):
            continue
        if area is not None and (e.extent is None or not e.extent.intersects(area)):
            continue
        out.append(e)
    return sorted(out, key=lambda e: e.cell)


# --------------------------------------------------------------------------- manifest


def read_manifest(path: Path) -> dict[str, dict[str, str]]:
    if not path.exists():
        return {}
    with path.open(newline="", encoding="utf-8") as f:
        return {row["cell"]: row for row in csv.DictReader(f)}


def write_manifest(path: Path, rows: dict[str, dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".csv.tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=MANIFEST_FIELDS)
        writer.writeheader()
        for cell in sorted(rows):
            writer.writerow({k: rows[cell].get(k, "") for k in MANIFEST_FIELDS})
    tmp.replace(path)


@dataclass(frozen=True)
class Change:
    cell: str
    reason: str
    detail: str = ""

    @property
    def needs_download(self) -> bool:
        return self.reason in _DOWNLOAD_REASONS


def plan_changes(
    selected: list[CatalogEntry], manifest: dict[str, dict[str, str]], data_dir: Path
) -> list[Change]:
    """Compare the catalog selection with what is on disk."""
    changes = []
    for e in selected:
        old = manifest.get(e.cell)
        if old is None:
            changes.append(Change(e.cell, NEW, f"edition {e.edition} update {e.update}"))
            continue
        old_ed, old_up = int(old["edition"]), int(old["update"])
        if e.edition != old_ed:
            changes.append(Change(e.cell, NEW_EDITION, f"edition {old_ed} -> {e.edition}"))
        elif e.update != old_up:
            changes.append(Change(e.cell, NEW_UPDATE, f"update {old_up} -> {e.update}"))
        elif not old.get("local_path") or not (data_dir / old["local_path"]).is_file():
            changes.append(Change(e.cell, MISSING, old["local_path"]))
        else:
            changes.append(Change(e.cell, UNCHANGED))
    selected_cells = {e.cell for e in selected}
    for cell in sorted(set(manifest) - selected_cells):
        changes.append(Change(cell, REMOVED, "no longer in the catalog selection"))
    return changes


# --------------------------------------------------------------------------- download


def make_session() -> requests.Session:
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    retry = Retry(
        total=3,
        backoff_factor=2,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET",),
    )
    session.mount("https://", HTTPAdapter(max_retries=retry))
    return session


def _get(session, url: str) -> bytes:
    resp = session.get(url, timeout=TIMEOUT_S)
    resp.raise_for_status()
    return resp.content


def update_numbers(cell_dir: Path, cell: str) -> list[int]:
    """Sorted file numbers present for a cell: 0 is the base .000, 1.. are updates."""
    return sorted(int(p.suffix[1:]) for p in cell_dir.glob(f"{cell}.[0-9][0-9][0-9]"))


def extract_cell(zip_bytes: bytes, cell: str, dest: Path) -> list[int]:
    """Unpack ENC_ROOT/<CELL>/* from a NOAA zip into dest, replacing dest entirely.

    Returns the file numbers found (see update_numbers).
    """
    prefix = PurePosixPath("ENC_ROOT", cell)
    tmp = dest.with_name(dest.name + ".partial")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                path = PurePosixPath(info.filename.replace("\\", "/"))
                try:
                    rel = path.relative_to(prefix)
                except ValueError:
                    continue  # CATALOG.031, README.TXT, USERAGREEMENT.TXT
                if ".." in rel.parts or rel.is_absolute():
                    raise ValueError(f"unsafe path in zip: {info.filename}")
                target = tmp.joinpath(*rel.parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, target.open("wb") as out:
                    shutil.copyfileobj(src, out)
        if not (tmp / f"{cell}.000").exists():
            raise ValueError(f"{cell}: zip has no ENC_ROOT/{cell}/{cell}.000")
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    if dest.exists():
        shutil.rmtree(dest)
    tmp.rename(dest)
    return update_numbers(dest, cell)


def read_dsid(base_cell: Path) -> tuple[int, int]:
    """Edition and update number from the cell's own DSID record, with updates applied."""
    import pyogrio  # GDAL; enc_qc/__init__ has set OGR_S57_OPTIONS (UPDATES=APPLY)

    dsid = pyogrio.read_dataframe(base_cell, layer="DSID", read_geometry=False)
    return int(dsid["DSID_EDTN"].iloc[0]), int(dsid["DSID_UPDN"].iloc[0])


def cell_status(base_cell: Path, entry: CatalogEntry | None = None) -> str:
    cell = base_cell.stem
    try:
        edition, update = read_dsid(base_cell)
    except Exception as exc:  # GDAL raises several error types for corrupt files
        log.error("%s: cannot read DSID: %s", cell, exc)
        return UNREADABLE
    if edition == 0:
        log.warning("%s: CANCELLED by its producer (update %d sets edition 0)", cell, update)
        return CANCELLED
    if entry is not None and (edition, update) != (entry.edition, entry.update):
        log.warning(
            "%s: DSID says edition %d update %d, catalog says %d.%d",
            cell,
            edition,
            update,
            entry.edition,
            entry.update,
        )
    return ACTIVE


def download_cell(session, entry: CatalogEntry, data_dir: Path) -> dict[str, object]:
    data = _get(session, entry.zip_url)
    dest = data_dir / "cells" / entry.cell
    numbers = extract_cell(data, entry.cell, dest)
    if numbers != list(range(entry.update + 1)):
        log.warning(
            "%s: catalog says update %d but the zip holds %s",
            entry.cell,
            entry.update,
            ", ".join(f".{n:03d}" for n in numbers),
        )
    base_cell = dest / f"{entry.cell}.000"
    status = cell_status(base_cell, entry)
    log.info(
        "%s: edition %d update %d downloaded (%.2f MB)",
        entry.cell,
        entry.edition,
        entry.update,
        len(data) / 1e6,
    )
    return {
        "cell": entry.cell,
        "title": entry.title,
        "band": entry.band,
        "scale": entry.scale or "",
        "edition": entry.edition,
        "update": entry.update,
        "edition_date": entry.edition_date,
        "issue_date": entry.issue_date,
        "zip_url": entry.zip_url,
        "zip_sha256": hashlib.sha256(data).hexdigest(),
        "local_path": base_cell.relative_to(data_dir).as_posix(),
        "status": status,
        "downloaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


# --------------------------------------------------------------------------- main


@dataclass
class FetchResult:
    selected: int
    changes: list[Change]
    failed: list[str]
    dry_run: bool = False
    cancelled: list[str] = field(default_factory=list)

    def count(self, reason: str) -> int:
        return sum(c.reason == reason for c in self.changes)

    def summary(self) -> str:
        parts = [
            f"{self.count(r)} {r}"
            for r in (NEW, NEW_EDITION, NEW_UPDATE, MISSING, UNCHANGED, REMOVED)
            if self.count(r)
        ]
        text = f"{self.selected} cells selected: " + (", ".join(parts) or "nothing to do")
        if self.cancelled:
            text += f"; cancelled by producer: {', '.join(self.cancelled)}"
        if self.failed:
            text += f"; FAILED: {', '.join(self.failed)}"
        if self.dry_run:
            text += " (dry run, nothing downloaded)"
        return text


def fetch(
    cfg: AreaConfig,
    data_dir: str | Path = "data",
    *,
    dry_run: bool = False,
    session=None,
) -> FetchResult:
    data_dir = Path(data_dir)
    session = session or make_session()

    url = CATALOG_URL.format(name=cfg.catalog)
    log.info("Reading catalog %s", url)
    xml = _get(session, url)
    entries = parse_catalog(xml)
    selected = select(entries, cfg)
    log.info("%d cells in catalog, %d selected", len(entries), len(selected))
    if not selected:
        # Guard: an empty selection would otherwise mark every local cell as removed.
        raise ValueError("no cells match the area config; nothing was changed")

    manifest_path = data_dir / "manifest.csv"
    manifest = read_manifest(manifest_path)
    changes = plan_changes(selected, manifest, data_dir)
    for c in changes:
        if c.reason != UNCHANGED:
            log.info("%-9s %-15s %s", c.cell, c.reason, c.detail)
    if dry_run:
        return FetchResult(len(selected), changes, [], dry_run=True)

    catalog_dir = data_dir / "catalog"
    catalog_dir.mkdir(parents=True, exist_ok=True)
    (catalog_dir / f"{cfg.catalog}_ENCProdCat_19115.xml").write_bytes(xml)

    by_cell = {e.cell: e for e in selected}
    failed = []
    for c in changes:
        if c.reason == REMOVED:
            shutil.rmtree(data_dir / "cells" / c.cell, ignore_errors=True)
            manifest.pop(c.cell, None)
        elif c.needs_download:
            try:
                manifest[c.cell] = download_cell(session, by_cell[c.cell], data_dir)
            except (requests.RequestException, zipfile.BadZipFile, ValueError, OSError) as exc:
                log.error("%s: download failed: %s", c.cell, exc)
                failed.append(c.cell)
                continue
        else:
            continue
        write_manifest(manifest_path, manifest)  # after each cell, so an interrupted run resumes

    # Rows written before the status column existed
    for row in manifest.values():
        if not row.get("status"):
            row["status"] = cell_status(data_dir / row["local_path"])

    write_manifest(manifest_path, manifest)
    cancelled = sorted(c for c, row in manifest.items() if row.get("status") == CANCELLED)
    return FetchResult(len(selected), changes, failed, cancelled=cancelled)
