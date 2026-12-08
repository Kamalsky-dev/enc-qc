"""Optional step: cross-check the charts against NOAA S-102 bathymetry (check C8).

S-102 is the S-100 bathymetric surface product: an HDF5 grid of depth (band 1) and
uncertainty (band 2), positive down. NOAA publishes tiles for test and evaluation, **not for
navigation**, in the open S3 bucket `noaa-s102-pds`. Each tile is named after the ENC cell
it covers: `102US005TPAEF262287.h5` is the S-102 tile for cell US5TPAEF (`US00` is the
producer code, the trailing characters change with each new version).

fetch_s102   list the bucket under a prefix and download the tiles whose cell is in the
             manifest (data/s102/, with its own manifest.csv)
compare      per cell: each S-102 depth vs the depth range of the DEPARE/DRGARE it lies in,
             and the S-102 depth at each charted sounding
C8 findings  areas where S-102 is shallower than DRVAL1 or deeper than DRVAL2

The two products are compiled differently: the chart is generalised and shoal-biased, the
grid is a 4 m surface that may come from newer surveys. So C8 is information for the chart
compiler, never a release blocker. The comparison only runs when the tile's vertical datum
and the cell's sounding datum agree and the cell's depths are in metres; vectors are
reprojected to the tile's CRS (UTM).
"""

from __future__ import annotations

import csv
import logging
import math
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import requests
import shapely

from enc_qc.fetch import TIMEOUT_S, make_session, read_manifest

log = logging.getLogger(__name__)

BUCKET_URL = "https://noaa-s102-pds.s3.amazonaws.com/"
S3_NS = {"s3": "http://s3.amazonaws.com/doc/2006-03-01/"}
S102_DIR = "s102"
TILE_RE = re.compile(r"^102(?P<agency>[A-Z]{2})00(?P<cell>[1-6][A-Z0-9]{5})\w*\.h5$", re.I)
MANIFEST_FIELDS = [
    "cell",
    "tile",
    "key",
    "size",
    "etag",
    "last_modified",
    "local_path",
    "downloaded_at",
]

DEPTH_AREAS = ("DEPARE", "DRGARE")
BLOCK_M = 32.0  # shoal areas are built from blocks of about 32 m x 32 m
CELLS_TABLE = "s102_cells"
AREAS_TABLE = "s102_areas"

# S-57 VERDAT codes (DSID DSPM_SDAT: sounding datum) and their S-100 abbreviations
VERDAT = {
    3: "MSL",
    12: "MLLW",
    23: "LAT",
    24: "LOCAL",
    26: "MWL",
    30: "HAT",
}


# --------------------------------------------------------------------------- fetch


def tile_cell(name: str) -> str | None:
    """ENC cell a tile covers: 102US005TPAEF262287.h5 -> US5TPAEF."""
    m = TILE_RE.match(name)
    return f"{m['agency']}{m['cell']}".upper() if m else None


@dataclass(frozen=True)
class Tile:
    key: str
    size: int
    etag: str
    last_modified: str

    @property
    def name(self) -> str:
        return self.key.rsplit("/", 1)[-1]

    @property
    def cell(self) -> str | None:
        return tile_cell(self.name)

    @property
    def url(self) -> str:
        return BUCKET_URL + self.key


def parse_listing(xml: bytes) -> tuple[list[Tile], str | None]:
    """One page of an S3 ListObjectsV2 response: the tiles and the continuation token."""
    root = ET.fromstring(xml)
    tiles = [
        Tile(
            key=c.findtext("s3:Key", "", S3_NS),
            size=int(c.findtext("s3:Size", "0", S3_NS)),
            etag=c.findtext("s3:ETag", "", S3_NS).strip('"'),
            last_modified=c.findtext("s3:LastModified", "", S3_NS),
        )
        for c in root.findall("s3:Contents", S3_NS)
    ]
    truncated = root.findtext("s3:IsTruncated", "false", S3_NS) == "true"
    token = root.findtext("s3:NextContinuationToken", None, S3_NS) if truncated else None
    return [t for t in tiles if t.cell], token


def list_tiles(prefix: str, session=None) -> list[Tile]:
    """All S-102 tiles under a prefix of the bucket, e.g. `ed3.0.0/South_Florida/`."""
    session = session or make_session()
    tiles: list[Tile] = []
    token = None
    while True:
        params = {"list-type": "2", "prefix": prefix}
        if token:
            params["continuation-token"] = token
        resp = session.get(BUCKET_URL, params=params, timeout=TIMEOUT_S)
        resp.raise_for_status()
        page, token = parse_listing(resp.content)
        tiles += page
        if not token:
            return tiles


def latest_per_cell(tiles: list[Tile]) -> dict[str, Tile]:
    """One tile per cell; if a cell has several versions, the newest upload wins."""
    best: dict[str, Tile] = {}
    for t in tiles:
        if t.cell not in best or t.last_modified > best[t.cell].last_modified:
            best[t.cell] = t
    return best


def write_tile_manifest(path: Path, rows: dict[str, dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".csv.tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=MANIFEST_FIELDS)
        writer.writeheader()
        for cell in sorted(rows):
            writer.writerow({k: rows[cell].get(k, "") for k in MANIFEST_FIELDS})
    tmp.replace(path)


def _is_current(row: dict | None, tile: Tile, data_dir: Path) -> bool:
    if not row or row.get("key") != tile.key or row.get("etag") != tile.etag:
        return False
    path = data_dir / row.get("local_path", "")
    return path.is_file() and path.stat().st_size == tile.size


def download_tile(session, tile: Tile, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".h5.part")
    with session.get(tile.url, stream=True, timeout=TIMEOUT_S) as resp:
        resp.raise_for_status()
        with tmp.open("wb") as f:
            for chunk in resp.iter_content(1 << 20):
                f.write(chunk)
    if tmp.stat().st_size != tile.size:
        tmp.unlink()
        raise ValueError(f"{tile.name}: got {tmp.stat().st_size} bytes, expected {tile.size}")
    tmp.replace(dest)


@dataclass
class FetchS102Result:
    prefix: str
    listed: int
    matched: list[str]
    downloaded: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    no_tile: list[str] = field(default_factory=list)
    dry_run: bool = False

    def summary(self) -> str:
        text = (
            f"{self.listed} S-102 tiles under {self.prefix}; {len(self.matched)} match a cell: "
            f"{len(self.downloaded)} downloaded, {len(self.unchanged)} unchanged"
        )
        if self.removed:
            text += f", {len(self.removed)} removed"
        if self.no_tile:
            text += f"; no tile for {len(self.no_tile)} cells ({', '.join(self.no_tile)})"
        if self.failed:
            text += f"; FAILED: {', '.join(self.failed)}"
        if self.dry_run:
            text += " (dry run, nothing downloaded)"
        return text


def fetch_s102(
    prefix: str,
    data_dir: str | Path = "data",
    *,
    cells: list[str] | None = None,
    dry_run: bool = False,
    session=None,
) -> FetchS102Result:
    """Download the S-102 tiles named after the cells in data/manifest.csv."""
    data_dir = Path(data_dir)
    if cells is None:
        cells = sorted(read_manifest(data_dir / "manifest.csv"))
    if not cells:
        raise ValueError(f"no cells in {data_dir / 'manifest.csv'}; run `enc-qc fetch` first")
    session = session or make_session()
    log.info("Listing %s%s", BUCKET_URL, prefix)
    tiles = list_tiles(prefix, session)
    by_cell = latest_per_cell([t for t in tiles if t.cell in cells])
    result = FetchS102Result(
        prefix, len(tiles), sorted(by_cell), no_tile=sorted(set(cells) - set(by_cell)),
        dry_run=dry_run,
    )

    manifest_path = data_dir / S102_DIR / "manifest.csv"
    manifest = read_manifest(manifest_path)
    for cell in sorted(set(manifest) - set(by_cell)):
        result.removed.append(cell)
        if not dry_run:
            (data_dir / manifest.pop(cell)["local_path"]).unlink(missing_ok=True)
    for cell, tile in sorted(by_cell.items()):
        old = manifest.get(cell)
        if _is_current(old, tile, data_dir):
            result.unchanged.append(cell)
            continue
        result.downloaded.append(cell)
        if dry_run:
            continue
        dest = data_dir / S102_DIR / tile.name
        try:
            download_tile(session, tile, dest)
        except (requests.RequestException, ValueError, OSError) as exc:
            log.error("%s: download of %s failed: %s", cell, tile.name, exc)
            result.downloaded.remove(cell)
            result.failed.append(cell)
            continue
        local = dest.relative_to(data_dir).as_posix()
        if old and old.get("local_path") and old["local_path"] != local:
            (data_dir / old["local_path"]).unlink(missing_ok=True)  # the tile's previous version
        log.info("%s: %s downloaded (%.1f MB)", cell, tile.name, tile.size / 1e6)
        manifest[cell] = {
            "cell": cell,
            "tile": tile.name,
            "key": tile.key,
            "size": tile.size,
            "etag": tile.etag,
            "last_modified": tile.last_modified,
            "local_path": local,
            "downloaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        write_tile_manifest(manifest_path, manifest)  # after each tile, so a rerun resumes
    if not dry_run:
        write_tile_manifest(manifest_path, manifest)
    return result


# --------------------------------------------------------------------------- read


@dataclass
class Grid:
    """One S-102 tile in memory: depth and uncertainty (NaN = no data), positive down."""

    name: str
    depth: np.ndarray
    uncertainty: np.ndarray
    transform: object  # affine.Affine
    crs: object  # rasterio CRS
    vertical_datum: str
    issue_date: str

    @property
    def pixel_m(self) -> float:
        return abs(self.transform.a)

    @property
    def shape(self) -> tuple[int, int]:
        return self.depth.shape


def read_grid(path: str | Path) -> Grid:
    import rasterio

    path = Path(path)
    with rasterio.open(path, DEPTH_OR_ELEVATION="DEPTH") as src:
        if src.crs is None:
            raise ValueError(f"{path.name}: no CRS")
        depth = src.read(1, masked=True).astype("float32").filled(np.nan)
        if src.count >= 2:
            unc = src.read(2, masked=True).astype("float32").filled(np.nan)
        else:
            unc = np.zeros_like(depth)
        tags = src.tags()
        issue = tags.get("issueDate", "")
        if re.fullmatch(r"\d{8}", issue):
            issue = f"{issue[:4]}-{issue[4:6]}-{issue[6:]}"
        return Grid(
            name=path.name,
            depth=depth,
            uncertainty=unc,
            transform=src.transform,
            crs=src.crs,
            vertical_datum=tags.get("VERTICAL_DATUM_ABBREV", ""),
            issue_date=issue,
        )


# --------------------------------------------------------------------------- compare


def _blocks(a: np.ndarray, b: int, fill) -> np.ndarray:
    """(h, w) -> (h/b, w/b, b*b): the pixels of each b x b block, padded at the edges."""
    h, w = a.shape
    H, W = math.ceil(h / b), math.ceil(w / b)
    padded = np.full((H * b, W * b), fill, dtype=a.dtype)
    padded[:h, :w] = a
    return padded.reshape(H, b, W, b).transpose(0, 2, 1, 3).reshape(H, W, b * b)


@dataclass
class CellComparison:
    """S-102 vs one cell's depth areas and soundings."""

    cell: str
    tile: str
    issue_date: str = ""
    crs: str = ""
    pixel_m: float = float("nan")
    tile_datum: str = ""
    chart_datum: str = ""
    compared: bool = False
    note: str = ""
    pixels: int = 0  # S-102 pixels with data inside a depth area of the cell
    area_pixels: int = 0  # all pixels inside a depth area of the cell (within the tile)
    within: int = 0
    shoaler: int = 0
    deeper: int = 0
    soundings: int = 0
    soundings_within: int = 0
    soundings_shoaler: int = 0
    sounding_median_diff_m: float = float("nan")
    areas: pd.DataFrame | None = None  # per depth area
    shoal_areas: gpd.GeoDataFrame | None = None  # where S-102 is shallower (WGS 84)

    def row(self) -> dict:
        pct = (lambda n: round(100 * n / self.pixels, 2) if self.pixels else None)
        return {
            "cell": self.cell,
            "tile": self.tile,
            "issue_date": self.issue_date,
            "crs": self.crs,
            "pixel_m": self.pixel_m,
            "tile_datum": self.tile_datum,
            "chart_datum": self.chart_datum,
            "compared": self.compared,
            "note": self.note,
            "pixels": self.pixels,
            "coverage_pct": round(100 * self.pixels / self.area_pixels, 2)
            if self.area_pixels
            else None,
            "within_pct": pct(self.within),
            "shoaler_pct": pct(self.shoaler),
            "deeper_pct": pct(self.deeper),
            "shoal_areas": 0 if self.shoal_areas is None else len(self.shoal_areas),
            "shoal_km2": 0.0
            if self.shoal_areas is None or self.shoal_areas.empty
            else round(float(self.shoal_areas["area_m2"].sum()) / 1e6, 3),
            "soundings": self.soundings,
            "soundings_within": self.soundings_within,
            "soundings_shoaler": self.soundings_shoaler,
            "sounding_median_diff_m": None
            if math.isnan(self.sounding_median_diff_m)
            else round(self.sounding_median_diff_m, 2),
        }


def compare_cell(
    grid: Grid,
    cell: str,
    areas: gpd.GeoDataFrame,
    soundings: gpd.GeoDataFrame | None,
    *,
    tolerance_m: float = 0.3,
    min_area_m2: float = 10_000.0,
    chart_datum: str = "MLLW",
) -> CellComparison:
    """Compare one tile with one cell.

    `areas`: the cell's DEPARE/DRGARE polygons (WGS 84) with object_class, LNAM, DRVAL1,
    DRVAL2. `soundings`: the cell's SOUNDG points with DEPTH. A pixel agrees when its depth
    lies in [DRVAL1, DRVAL2] within `tolerance_m` plus the pixel's own uncertainty.
    Shallower than DRVAL1 is the case that matters: an ECDIS treats the whole area as at
    least DRVAL1 deep. Deeper than DRVAL2 is expected, since charts are shoal-biased, so it
    is only counted.
    """
    from rasterio import features

    res = CellComparison(
        cell=cell,
        tile=grid.name,
        issue_date=grid.issue_date,
        crs=grid.crs.to_string(),
        pixel_m=grid.pixel_m,
        tile_datum=grid.vertical_datum,
        chart_datum=chart_datum,
    )
    if not grid.vertical_datum or grid.vertical_datum.upper() != chart_datum.upper():
        res.note = (
            f"vertical datum differs (chart {chart_datum or '?'}, S-102 "
            f"{grid.vertical_datum or '?'}): not compared"
        )
        return res
    res.compared = True

    areas = areas.reset_index(drop=True)
    utm = areas.to_crs(grid.crs)
    labels = features.rasterize(
        ((g, i + 1) for i, g in enumerate(utm.geometry) if g is not None and not g.is_empty),
        out_shape=grid.shape,
        transform=grid.transform,
        fill=0,
        dtype="int32",
    )
    lo = np.concatenate([[np.nan], areas["DRVAL1"].to_numpy(float)])
    hi = np.concatenate([[np.nan], areas["DRVAL2"].to_numpy(float)])
    hi = np.where(np.isnan(hi), np.inf, hi)  # DRGARE often has no DRVAL2
    inside = labels > 0
    depth = grid.depth
    valid = inside & np.isfinite(depth)
    margin = tolerance_m + np.nan_to_num(grid.uncertainty, nan=0.0)
    d1, d2 = lo[labels], hi[labels]
    with np.errstate(invalid="ignore"):
        shoaler = valid & (depth < d1 - margin)
        deeper = valid & (depth > d2 + margin)
    res.area_pixels = int(inside.sum())
    res.pixels = int(valid.sum())
    res.shoaler = int(shoaler.sum())
    res.deeper = int(deeper.sum())
    res.within = res.pixels - res.shoaler - res.deeper

    res.areas = _area_stats(areas, labels, valid, shoaler, deeper, depth, grid.pixel_m)
    res.shoal_areas = shoal_areas(grid, areas, labels, shoaler, d1, min_area_m2)
    if soundings is not None and len(soundings):
        _compare_soundings(res, grid, soundings, tolerance_m)
    return res


def _area_stats(areas, labels, valid, shoaler, deeper, depth, pixel_m) -> pd.DataFrame:
    n = len(areas) + 1
    lab = labels[valid]
    count = np.bincount(lab, minlength=n)
    shoal = np.bincount(labels[shoaler], minlength=n)
    deep = np.bincount(labels[deeper], minlength=n)
    vals = pd.Series(depth[valid]).groupby(lab)
    dmin, dmed = vals.min(), vals.median()
    rows = []
    for i, area in areas.iterrows():
        k = i + 1
        if not count[k]:
            continue
        rows.append({
            "object_class": area["object_class"],
            "LNAM": area["LNAM"],
            "DRVAL1": area["DRVAL1"],
            "DRVAL2": area["DRVAL2"],
            "s102_km2": round(count[k] * pixel_m**2 / 1e6, 4),
            "within_pct": round(100 * (count[k] - shoal[k] - deep[k]) / count[k], 1),
            "shoaler_pct": round(100 * shoal[k] / count[k], 1),
            "deeper_pct": round(100 * deep[k] / count[k], 1),
            "s102_min_m": round(float(dmin[k]), 2),
            "s102_median_m": round(float(dmed[k]), 2),
        })
    return pd.DataFrame(rows)


def shoal_areas(grid: Grid, areas, labels, shoaler, d1, min_area_m2: float) -> gpd.GeoDataFrame:
    """Polygons (WGS 84) where S-102 is shallower than the depth area says.

    The grid is cut into blocks of about BLOCK_M; a block counts when at least half its
    pixels are shoaler, which drops single noisy pixels and thin slivers along contours.
    Connected blocks of the same depth area become one polygon; polygons smaller than
    `min_area_m2` are dropped.
    """
    from affine import Affine
    from rasterio import features

    empty = gpd.GeoDataFrame(
        {c: [] for c in ("object_class", "LNAM", "DRVAL1", "DRVAL2", "area_m2", "max_diff_m",
                         "s102_min_m")},
        geometry=[], crs="EPSG:4326",
    )
    if not shoaler.any():
        return empty
    b = max(1, round(BLOCK_M / grid.pixel_m))
    block_transform = grid.transform @ Affine.scale(b, b)
    flagged = _blocks(shoaler, b, False).sum(axis=-1) * 2 >= b * b
    if not flagged.any():
        return empty
    # Each block takes the depth area of its worst pixel, so a polygon never mixes two areas.
    diff = _blocks(np.where(shoaler, d1 - grid.depth, -np.inf).astype("float32"), b, -np.inf)
    worst = diff.argmax(axis=-1)[..., None]
    block_label = np.take_along_axis(_blocks(labels, b, 0), worst, axis=-1)[..., 0]
    block_diff = diff.max(axis=-1)
    shoal_depth = np.where(shoaler, grid.depth, np.inf).astype("float32")
    block_min = _blocks(shoal_depth, b, np.inf).min(axis=-1)
    region = np.where(flagged, block_label, 0).astype("int32")
    polys = [
        (shapely.geometry.shape(geom), int(value))
        for geom, value in features.shapes(region, mask=flagged, transform=block_transform)
    ]
    polys = [(g, v) for g, v in polys if g.area >= min_area_m2]
    if not polys:
        return empty
    ids = features.rasterize(  # polygon id per block, for the per-polygon statistics
        ((g, i + 1) for i, (g, _) in enumerate(polys)),
        out_shape=region.shape,
        transform=block_transform,
        fill=0,
        dtype="int32",
    )
    rows = []
    for i, (geom, value) in enumerate(polys):
        sel = (ids == i + 1) & flagged
        area = areas.iloc[value - 1]
        rows.append({
            "object_class": area["object_class"],
            "LNAM": area["LNAM"],
            "DRVAL1": area["DRVAL1"],
            "DRVAL2": area["DRVAL2"],
            "area_m2": round(geom.area),
            "max_diff_m": round(float(block_diff[sel].max()), 2),
            "s102_min_m": round(float(block_min[sel].min()), 2),
            "geometry": geom,
        })
    gdf = gpd.GeoDataFrame(pd.DataFrame(rows), geometry="geometry", crs=grid.crs)
    return gdf.to_crs("EPSG:4326")


def _compare_soundings(res: CellComparison, grid: Grid, soundings, tolerance_m: float) -> None:
    from rasterio.transform import rowcol

    pts = soundings.to_crs(grid.crs)
    rows, cols = rowcol(grid.transform, pts.geometry.x.to_numpy(), pts.geometry.y.to_numpy())
    rows, cols = np.asarray(rows, dtype=int), np.asarray(cols, dtype=int)
    h, w = grid.shape
    ok = (rows >= 0) & (rows < h) & (cols >= 0) & (cols < w)
    s102 = np.full(len(pts), np.nan)
    unc = np.zeros(len(pts))
    s102[ok] = grid.depth[rows[ok], cols[ok]]
    unc[ok] = np.nan_to_num(grid.uncertainty[rows[ok], cols[ok]], nan=0.0)
    charted = pts["DEPTH"].to_numpy(float)
    have = np.isfinite(s102) & np.isfinite(charted)
    if not have.any():
        return
    diff = s102[have] - charted[have]  # > 0: S-102 is deeper than the charted sounding
    margin = tolerance_m + unc[have]
    res.soundings = int(have.sum())
    res.soundings_within = int((np.abs(diff) <= margin).sum())
    res.soundings_shoaler = int((diff < -margin).sum())
    res.sounding_median_diff_m = float(np.median(diff))


# --------------------------------------------------------------------------- C8


def tile_paths(data_dir: str | Path) -> dict[str, Path]:
    """Cell -> local S-102 tile, from data/s102/manifest.csv."""
    data_dir = Path(data_dir)
    rows = read_manifest(data_dir / S102_DIR / "manifest.csv")
    return {
        cell: data_dir / row["local_path"]
        for cell, row in rows.items()
        if row.get("local_path") and (data_dir / row["local_path"]).is_file()
    }


def chart_datums(dsid: pd.DataFrame | None) -> dict[str, tuple[str, int | None]]:
    """Cell -> (sounding datum abbreviation, depth units code) from the DSID table."""
    if dsid is None or "DSPM_SDAT" not in dsid.columns:
        return {}
    out = {}
    for _, r in dsid.iterrows():
        sdat = r.get("DSPM_SDAT")
        duni = r.get("DSPM_DUNI")
        code = int(sdat) if pd.notna(sdat) else None
        out[r["cell"]] = (
            VERDAT.get(code, f"VERDAT {code}" if code is not None else ""),
            int(duni) if pd.notna(duni) else None,
        )
    return out


def compare_all(ctx) -> list[CellComparison]:
    """Compare every cell that has an S-102 tile (checks.Context in, one result per cell)."""
    if ctx.data_dir is None:
        return []
    paths = tile_paths(ctx.data_dir)
    if not paths:
        return []
    tol = float(ctx.rules.tolerances.get("s102_depth_m", 0.3))
    min_area = float(ctx.rules.tolerances.get("s102_area_m2", 10_000.0))
    datums = chart_datums(ctx.layer("DSID"))

    from enc_qc.checks import repaired_polygons

    frames = []
    for name in DEPTH_AREAS:
        df = ctx.layer(name)
        if df is None or df.empty or "DRVAL1" not in df.columns:
            continue
        polys = repaired_polygons(df)
        drval2 = polys["DRVAL2"] if "DRVAL2" in polys.columns else np.nan
        frames.append(
            polys[["cell", "LNAM", "DRVAL1", "geometry"]].assign(DRVAL2=drval2, object_class=name)
        )
    areas = None
    if frames:
        areas = gpd.GeoDataFrame(pd.concat(frames, ignore_index=True), crs="EPSG:4326")
    snd = ctx.layer("SOUNDG")
    if snd is not None and "DEPTH" not in snd.columns:
        snd = None

    results = []
    for cell, path in sorted(paths.items()):
        datum, duni = datums.get(cell, ("", None))
        if areas is None or not (areas["cell"] == cell).any():
            results.append(CellComparison(cell, path.name, note="no depth areas in the GeoPackage"))
            continue
        if duni not in (None, 1):
            note = f"depth units code {duni}, not metres: not compared"
            results.append(CellComparison(cell, path.name, note=note))
            continue
        try:
            grid = read_grid(path)
        except Exception as exc:  # a broken tile is a finding about the tile, not a crash
            log.error("%s: cannot read %s: %s", cell, path.name, exc)
            results.append(CellComparison(cell, path.name, note=f"cannot read tile: {exc}"))
            continue
        cell_areas = areas[(areas["cell"] == cell).to_numpy()]
        cell_snd = snd[(snd["cell"] == cell).to_numpy()] if snd is not None else None
        res = compare_cell(
            grid, cell, cell_areas, cell_snd,
            tolerance_m=tol, min_area_m2=min_area, chart_datum=datum,
        )
        log.info(
            "C8 %s vs %s: %s pixels, %.1f%% within, %.1f%% shoaler, %.1f%% deeper, %d shoal areas",
            cell, path.name, f"{res.pixels:,}",
            100 * res.within / res.pixels if res.pixels else 0,
            100 * res.shoaler / res.pixels if res.pixels else 0,
            100 * res.deeper / res.pixels if res.pixels else 0,
            0 if res.shoal_areas is None else len(res.shoal_areas),
        )
        results.append(res)
    return results


def _fmt(v) -> str:
    return "?" if v is None or (isinstance(v, float) and math.isnan(v)) else f"{v:g}"


def shoal_message(r, tile: str, issue_date: str) -> str:
    rng = f"{_fmt(r['DRVAL1'])}–{_fmt(r['DRVAL2'])} m"
    least = r["s102_min_m"]
    least_text = (
        f"S-102 dries {-least:.1f} m above chart datum here"
        if least < 0
        else f"least S-102 depth {least:.1f} m"
    )
    return (
        f"S-102 is up to {r['max_diff_m']:.1f} m shallower than the {r['object_class']} it lies "
        f"in ({rng}, LNAM {r['LNAM']}) over {r['area_m2']:,.0f} m²; {least_text} "
        f"({tile}, issued {issue_date or '?'})."
    )


def findings_from(results: list[CellComparison], rules) -> gpd.GeoDataFrame:
    """C8 findings: one per shoal area, with the polygon as geometry."""
    from enc_qc.checks import FINDING_COLUMNS, WGS84, concat_findings

    parts = []
    for res in results:
        shoal = res.shoal_areas
        if shoal is None or shoal.empty:
            continue
        n = len(shoal)
        parts.append(
            gpd.GeoDataFrame(
                {
                    "check_id": ["C8"] * n,
                    "severity": [rules.severity_for("C8")] * n,
                    "cell": [res.cell] * n,
                    "object_class": shoal["object_class"].tolist(),
                    "feature_ref": shoal["LNAM"].tolist(),
                    "message": [
                        shoal_message(r, res.tile, res.issue_date) for _, r in shoal.iterrows()
                    ],
                },
                geometry=list(shoal.geometry.values),
                crs=WGS84,
            )[FINDING_COLUMNS]
        )
    return concat_findings(parts)


def cells_table(results: list[CellComparison]) -> pd.DataFrame:
    return pd.DataFrame([r.row() for r in results])


def areas_table(results: list[CellComparison]) -> pd.DataFrame:
    frames = [
        r.areas.assign(cell=r.cell, tile=r.tile)
        for r in results
        if r.areas is not None and not r.areas.empty
    ]
    if not frames:
        return pd.DataFrame()
    df = pd.concat(frames, ignore_index=True)
    return df[["cell", "tile"] + [c for c in df.columns if c not in ("cell", "tile")]]
