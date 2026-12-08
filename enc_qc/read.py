"""Step 2: read the downloaded S-57 cells into one GeoPackage.

Reads every active cell listed in data/manifest.csv with GDAL (update files applied) and
writes output/enc.gpkg with one layer per S-57 object class (DEPARE, SOUNDG, M_COVR, ...).
Every row gets a `cell` and `band` column. DSID and C_AGGR have no geometry and are
written as plain tables.

Notes
- Coordinates stay in WGS 84 lon/lat (EPSG:4326). Reproject (gdf.estimate_utm_crs())
  before measuring areas or applying metric tolerances.
- Some object classes mix geometry types (LNDARE has areas, lines and points), so their
  layer has geometry type GEOMETRY. Filter with gdf.geom_type when a check needs one
  primitive. QGIS shows such a layer as one sublayer per type; in a layer URI add
  e.g. `|layername=LNDARE|geometrytype=Polygon`.
- SOUNDG is split into one 3D point per sounding, with a DEPTH column.
- List attributes are stored as comma-separated text, e.g. COLOUR "4,3,4".
- Opening a cell applies its updates, which costs ~0.1 s per layer read, so cells are
  read in parallel worker processes.
"""

from __future__ import annotations

import logging
import math
import os
import time
import warnings
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pyogrio

import enc_qc  # noqa: F401  (sets OGR_S57_OPTIONS for tools that open cells without options)
from enc_qc.fetch import ACTIVE, read_manifest

log = logging.getLogger(__name__)

S57_OPEN_OPTIONS = {
    "UPDATES": "APPLY",  # merge .001, .002, ... into the base cell
    "SPLIT_MULTIPOINT": "ON",  # one point per sounding ...
    "ADD_SOUNDG_DEPTH": "ON",  # ... with a DEPTH column (needs SPLIT_MULTIPOINT)
    "LIST_AS_STRING": "ON",  # S-57 list attributes (COLOUR, STATUS, ...) as text
}


def _to_text(value):
    """Arrays/lists -> 'a,b,c'; leave strings and missing values alone."""
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, float) and math.isnan(value):
        return None
    return ",".join(str(v) for v in value)


def flatten_lists(df: pd.DataFrame) -> pd.DataFrame:
    """GeoPackage cannot store list fields (e.g. LNAM_REFS, FFPT_RIND): store them as text."""
    for col in df.columns:
        if col == "geometry" or df[col].dtype != object:
            continue
        if df[col].map(lambda v: v is not None and not isinstance(v, (str, float))).any():
            df[col] = df[col].map(_to_text)
    return df


def read_cell(path: str | Path, cell: str) -> dict[str, pd.DataFrame]:
    """Read every non-empty object class of one cell, updates applied."""
    layers = {}
    with warnings.catch_warnings():
        # GDAL notes that big depth areas with >100 rings are slow to assemble; harmless.
        warnings.filterwarnings("ignore", message="organizePolygons", category=RuntimeWarning)
        for name, _ in pyogrio.list_layers(path):
            df = pyogrio.read_dataframe(path, layer=name, **S57_OPEN_OPTIONS)
            if df.empty:
                continue
            df = flatten_lists(df)
            df.insert(0, "cell", cell)
            df.insert(1, "band", int(cell[2]))
            layers[name] = df
    return layers


def combine(per_cell: dict[str, dict[str, pd.DataFrame]]) -> dict[str, pd.DataFrame]:
    """Stack each object class across cells (in cell-name order)."""
    by_layer: dict[str, list[pd.DataFrame]] = defaultdict(list)
    for cell in sorted(per_cell):
        for name, df in per_cell[cell].items():
            by_layer[name].append(df)
    out = {}
    for name in sorted(by_layer):
        frames = by_layer[name]
        df = pd.concat(frames, ignore_index=True)
        if isinstance(frames[0], gpd.GeoDataFrame):
            df = gpd.GeoDataFrame(df, geometry="geometry", crs=frames[0].crs)
        out[name] = df
    return out


def write_gpkg(layers: dict[str, pd.DataFrame], out_path: Path) -> None:
    """Write all layers to a fresh GeoPackage, then swap it into place."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(out_path.stem + ".partial.gpkg")
    tmp.unlink(missing_ok=True)
    for name, df in layers.items():
        pyogrio.write_dataframe(df, tmp, layer=name, driver="GPKG", promote_to_multi=False)
    try:
        tmp.replace(out_path)
    except PermissionError as exc:
        raise PermissionError(
            f"cannot replace {out_path}: is it open in QGIS? Close it and run again "
            f"(the new data is in {tmp})"
        ) from exc


@dataclass
class ReadResult:
    out_path: Path
    cells: list[str] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)  # cell -> manifest status
    failed: dict[str, str] = field(default_factory=dict)  # cell -> error
    features: dict[str, int] = field(default_factory=dict)  # layer -> feature count
    seconds: float = 0.0

    def summary(self) -> str:
        total = sum(self.features.values())
        text = (
            f"{len(self.cells)} cells -> {self.out_path}: {len(self.features)} layers, "
            f"{total:,} features in {self.seconds:.0f}s"
        )
        if self.skipped:
            text += "; skipped " + ", ".join(f"{c} ({s})" for c, s in self.skipped.items())
        if self.failed:
            text += "; FAILED " + ", ".join(self.failed)
        return text


def read_all(
    data_dir: str | Path = "data",
    out_path: str | Path = "output/enc.gpkg",
    *,
    workers: int | None = None,
) -> ReadResult:
    start = time.perf_counter()
    data_dir, out_path = Path(data_dir), Path(out_path)
    manifest = read_manifest(data_dir / "manifest.csv")
    if not manifest:
        raise ValueError(f"no cells in {data_dir / 'manifest.csv'}; run `enc-qc fetch` first")

    result = ReadResult(out_path=out_path)
    todo = {}
    for cell, row in sorted(manifest.items()):
        if row.get("status") == ACTIVE:
            todo[cell] = data_dir / row["local_path"]
        else:
            result.skipped[cell] = row.get("status") or "no status"
            log.info("%s: skipped (%s)", cell, result.skipped[cell])

    per_cell: dict[str, dict[str, pd.DataFrame]] = {}

    def done(cell: str, layers: dict | None, error: Exception | None) -> None:
        if error is not None:
            log.error("%s: cannot read: %s", cell, error)
            result.failed[cell] = str(error)
            return
        per_cell[cell] = layers
        n = sum(len(df) for df in layers.values())
        log.info("%s: %d object classes, %d features", cell, len(layers), n)

    workers = workers or min(len(todo), os.cpu_count() or 1)
    if workers <= 1:
        for cell, path in todo.items():
            try:
                done(cell, read_cell(path, cell), None)
            except Exception as exc:  # GDAL raises several error types for bad cells
                done(cell, None, exc)
    else:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(read_cell, path, cell): cell for cell, path in todo.items()}
            for fut in as_completed(futures):
                exc = fut.exception()
                done(futures[fut], None if exc else fut.result(), exc)

    if not per_cell:
        raise ValueError("no cell could be read; nothing written")
    layers = combine(per_cell)
    write_gpkg(layers, out_path)

    result.cells = sorted(per_cell)
    result.features = {name: len(df) for name, df in layers.items()}
    result.seconds = time.perf_counter() - start
    return result
