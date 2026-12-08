"""Step 3: QC checks on output/enc.gpkg.

Every check takes a Context and returns a GeoDataFrame of findings with FINDING_COLUMNS:
check_id, severity, cell, object_class, feature_ref, message, geometry (WGS 84).
`feature_ref` is the feature's LNAM (S-57 long name: agency + feature id), so a finding can
be traced back to the exact feature in the producer's data.

C1  Cell is up to date     manifest + each cell's DSID vs the NOAA catalog
C2  Geometry validity      invalid, empty and sliver geometries
C3  Mandatory attributes   rules.yaml: mandatory_attributes
C4  Attribute logic        DRVAL1 <= DRVAL2 on DEPARE and DRGARE
C5  Soundings vs areas     each sounding vs the depth range of the area it lies in (same cell)
C6  Skin of the earth      Group 1 areas must cover the cell's data coverage: no gaps, no overlaps
C7  Coverage per band      data coverage of cells in the same usage band must not overlap
C8  Chart vs S-102         optional: NOAA S-102 bathymetry vs depth areas (enc_qc/s102.py)

Release gate: any finding with severity `error` means the data cannot be released.

Spatial set operations run in the source WGS 84 coordinates, where S-57 shared edges are
exact; only the resulting areas are measured in an equal-area CRS.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import pyogrio
import shapely
import yaml

from enc_qc.fetch import CANCELLED, UNREADABLE, CatalogEntry, parse_catalog, read_manifest

log = logging.getLogger(__name__)

FINDING_COLUMNS = [
    "check_id",
    "severity",
    "cell",
    "object_class",
    "feature_ref",
    "message",
    "geometry",
]
SEVERITIES = ("error", "warning", "info")
FINDINGS_LAYER = "findings"
WGS84 = "EPSG:4326"
EQUAL_AREA = "EPSG:6933"  # WGS 84 / NSIDC EASE-Grid 2.0 Global: true areas in m² anywhere
POLYGON_TYPES = ("Polygon", "MultiPolygon")
DEPTH_RANGE_CLASSES = ("DEPARE", "DRGARE")  # C4: DRVAL1 <= DRVAL2


# --------------------------------------------------------------------------- rules


@dataclass
class Rules:
    severity: dict[str, str]
    tolerances: dict[str, float]
    mandatory_attributes: dict[str, list[str]]
    group1: list[str]
    usage_bands: dict[int, str]

    @classmethod
    def from_yaml(cls, path: str | Path) -> Rules:
        with open(path, encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
        rules = cls(
            severity=raw.get("severity", {}),
            tolerances=raw.get("tolerances", {}),
            mandatory_attributes=raw.get("mandatory_attributes", {}),
            group1=raw.get("group1", []),
            usage_bands=raw.get("usage_bands", {}),
        )
        bad = {k: v for k, v in rules.severity.items() if v not in SEVERITIES}
        if bad:
            raise ValueError(f"{path}: severities must be one of {SEVERITIES}, got {bad}")
        return rules

    def severity_for(self, check_id: str, kind: str | None = None) -> str:
        """Severity of a finding; `C2.sliver` overrides `C2` when both are set."""
        if kind and f"{check_id}.{kind}" in self.severity:
            return self.severity[f"{check_id}.{kind}"]
        if check_id not in self.severity:
            raise KeyError(f"rules.yaml has no severity for {check_id}")
        return self.severity[check_id]


# --------------------------------------------------------------------------- context


class Context:
    """What the checks read: the GeoPackage, the rules, the manifest and the cached catalog."""

    def __init__(
        self,
        gpkg: str | Path,
        rules: Rules,
        data_dir: str | Path | None = None,
        *,
        manifest: dict[str, dict] | None = None,
        catalog: dict[str, CatalogEntry] | None = None,
    ):
        self.gpkg = Path(gpkg)
        if not self.gpkg.exists():
            raise ValueError(f"{self.gpkg} not found; run `enc-qc read` first")
        self.rules = rules
        self.data_dir = Path(data_dir) if data_dir is not None else None
        self._manifest = manifest
        self._catalog = catalog
        self._layers: dict[str, pd.DataFrame] = {}
        # Extra tables a check produces (C8 statistics); `enc-qc check` stores them too.
        self.tables: dict[str, pd.DataFrame] = {}
        self.layer_types = {name: gtype for name, gtype in pyogrio.list_layers(self.gpkg)}

    def layer(self, name: str) -> pd.DataFrame | None:
        """A GeoPackage layer (GeoDataFrame, or DataFrame for tables); None if absent."""
        if name not in self.layer_types:
            return None
        if name not in self._layers:
            self._layers[name] = pyogrio.read_dataframe(self.gpkg, layer=name)
        return self._layers[name]

    def spatial_layers(self) -> list[str]:
        return sorted(
            n for n, t in self.layer_types.items() if t is not None and n != FINDINGS_LAYER
        )

    @property
    def manifest(self) -> dict[str, dict]:
        if self._manifest is None:
            self._manifest = read_manifest(self.data_dir / "manifest.csv") if self.data_dir else {}
        return self._manifest

    @property
    def catalog(self) -> dict[str, CatalogEntry]:
        if self._catalog is None:
            self._catalog = {}
            if self.data_dir is not None:
                for path in sorted((self.data_dir / "catalog").glob("*_ENCProdCat_19115.xml")):
                    self._catalog.update({e.cell: e for e in parse_catalog(path.read_bytes())})
        return self._catalog


# --------------------------------------------------------------------------- helpers


def empty_findings() -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(
        {c: pd.Series(dtype="object") for c in FINDING_COLUMNS[:-1]},
        geometry=gpd.GeoSeries([], crs=WGS84),
        crs=WGS84,
    )


def cell_coverage(ctx: Context, cell: str):
    """Where a cell is: catalog extent, else its M_COVR (CATCOV=1) from the GeoPackage, else
    from the cell file itself. NOAA's catalog drops the extent of cancelled cells."""
    entry = ctx.catalog.get(cell)
    if entry is not None and entry.extent is not None:
        return entry.extent
    cov = ctx.layer("M_COVR")
    if cov is not None and "CATCOV" in cov.columns:
        rows = cov[(cov["cell"] == cell) & (cov["CATCOV"] == 1)]
        if len(rows):
            return shapely.union_all(rows.geometry.values)
    row = ctx.manifest.get(cell) or {}
    path = ctx.data_dir / row["local_path"] if row.get("local_path") and ctx.data_dir else None
    if path is not None and path.is_file():
        from enc_qc.read import S57_OPEN_OPTIONS

        try:
            cov = pyogrio.read_dataframe(path, layer="M_COVR", **S57_OPEN_OPTIONS)
        except Exception as exc:  # unreadable cell: no location, the finding still stands
            log.debug("%s: no M_COVR: %s", cell, exc)
            return None
        rows = cov[cov["CATCOV"] == 1]
        if len(rows):
            return shapely.union_all(rows.geometry.values)
    return None


def _feature_ref(df: pd.DataFrame) -> list:
    if "LNAM" in df.columns:
        return df["LNAM"].tolist()
    if "RCID" in df.columns:
        return df["RCID"].astype(str).tolist()
    return [None] * len(df)


def findings_for(
    features: pd.DataFrame,
    check_id: str,
    severity: str,
    object_class: str,
    message: str | list[str],
) -> gpd.GeoDataFrame:
    """One finding per feature row, keeping the feature's geometry."""
    n = len(features)
    if n == 0:
        return empty_findings()
    geometry = (
        features.geometry.values if isinstance(features, gpd.GeoDataFrame) else [None] * n
    )
    return gpd.GeoDataFrame(
        {
            "check_id": [check_id] * n,
            "severity": [severity] * n,
            "cell": features["cell"].tolist(),
            "object_class": [object_class] * n,
            "feature_ref": _feature_ref(features),
            "message": [message] * n if isinstance(message, str) else list(message),
        },
        geometry=list(geometry),
        crs=WGS84,
    )


def concat_findings(parts: list[gpd.GeoDataFrame]) -> gpd.GeoDataFrame:
    parts = [p for p in parts if len(p)]
    if not parts:
        return empty_findings()
    return gpd.GeoDataFrame(pd.concat(parts, ignore_index=True), geometry="geometry", crs=WGS84)


def polygons_only(df: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    return df[df.geom_type.isin(POLYGON_TYPES).to_numpy()]


def repaired_polygons(df: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Polygon features ready for set operations: empties dropped, invalid ones repaired.

    GEOS raises TopologyException on invalid input (e.g. a self-intersecting ring), and C2
    already reports those features, so the spatial checks work on a repaired copy.
    """
    df = polygons_only(df)
    df = df[~np.asarray(shapely.is_empty(df.geometry.values))]
    invalid = ~np.asarray(shapely.is_valid(df.geometry.values))
    if not invalid.any():
        return df
    geoms = np.array(df.geometry.values, dtype=object)
    geoms[invalid] = [polygonal(g) for g in shapely.make_valid(geoms[invalid])]
    df = df.set_geometry(gpd.GeoSeries(geoms, index=df.index, crs=df.crs))
    return df[df.geometry.notna().to_numpy()]


def area_m2(geoms) -> np.ndarray:
    """Areas in m² of WGS 84 geometries, measured in an equal-area projection."""
    return gpd.GeoSeries(list(geoms), crs=WGS84).to_crs(EQUAL_AREA).area.to_numpy()


def polygonal(geom):
    """Keep only the polygon parts (an intersection can also return touching lines/points)."""
    if geom is None or geom.geom_type in POLYGON_TYPES:
        return geom
    parts = [p for p in shapely.get_parts(geom) if p.geom_type in POLYGON_TYPES]
    return shapely.union_all(parts) if parts else None


def interior_overlaps(geoms: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Index pairs (i < j) whose interiors intersect, and their polygonal intersection.

    Neighbouring S-57 areas share edges, so they `intersect` but only `touch`; those pairs are
    dropped before the (more expensive) intersection is computed.
    """
    if len(geoms) < 2:
        return np.array([], int), np.array([], int), np.array([], object)
    tree = shapely.STRtree(geoms)
    left, right = tree.query(geoms, predicate="intersects")
    keep = left < right
    left, right = left[keep], right[keep]
    if len(left):
        keep = ~shapely.touches(geoms[left], geoms[right])
        left, right = left[keep], right[keep]
    inter = np.array(
        [polygonal(g) for g in shapely.intersection(geoms[left], geoms[right])], dtype=object
    )
    return left, right, inter


def _fmt_range(d1, d2) -> str:
    hi = "no limit" if d2 is None or pd.isna(d2) else f"{d2:g} m"
    return f"{d1:g} m to {hi}"


def _is_blank(s: pd.Series) -> pd.Series:
    blank = s.isna()
    if pd.api.types.is_string_dtype(s) or s.dtype == object:
        blank |= s.astype("string").str.strip().eq("").fillna(False).astype(bool)
    return blank


_REASON_AT = re.compile(r"^(.*)\[([-+\d.eE]+) ([-+\d.eE]+)\]$")


def describe_reason(reason: str) -> str:
    """'Self-intersection[-82.6 27.7]' -> 'Self-intersection at lon -82.600000, lat 27.700000'."""
    m = _REASON_AT.match(reason)
    if not m:
        return reason
    return f"{m.group(1)} at lon {float(m.group(2)):.6f}, lat {float(m.group(3)):.6f}"


# --------------------------------------------------------------------------- checks


def check_c1_up_to_date(ctx: Context) -> gpd.GeoDataFrame:
    """Each cell's own DSID edition/update vs the catalog; cancelled and unreadable cells."""
    if not ctx.manifest:
        log.warning("C1 skipped: no manifest")
        return empty_findings()
    if not ctx.catalog:
        log.warning("C1 skipped: no cached catalog in %s/catalog", ctx.data_dir)
        return empty_findings()

    dsid = ctx.layer("DSID")
    local = {}
    if dsid is not None:
        for row in dsid.itertuples():
            local[row.cell] = (int(row.DSID_EDTN), int(row.DSID_UPDN))

    rows = []
    for cell, m in sorted(ctx.manifest.items()):
        entry = ctx.catalog.get(cell)
        status = m.get("status")
        if status == CANCELLED:
            kind = "cancelled"
            msg = (
                f"Cell has been cancelled by its producer (update {m['update']} sets the edition "
                "to 0). It must be withdrawn and no longer distributed."
            )
        elif status == UNREADABLE:
            kind, msg = "unreadable", "GDAL cannot read this cell (corrupt or incomplete files)."
        elif cell not in local:
            kind, msg = "not_read", "Cell is in the manifest but missing from the GeoPackage."
        elif entry is None:
            kind, msg = "not_in_catalog", "Cell is no longer listed in the NOAA catalog."
        elif local[cell] != (entry.edition, entry.update):
            e, u = local[cell]
            kind = "out_of_date"
            msg = (
                f"Cell is out of date: local edition {e} update {u}, catalog edition "
                f"{entry.edition} update {entry.update} (issued {entry.issue_date})."
            )
        else:
            continue
        rows.append(
            {
                "check_id": "C1",
                "severity": ctx.rules.severity_for("C1", kind),
                "cell": cell,
                "object_class": "DSID",
                "feature_ref": cell,
                "message": msg,
                "geometry": cell_coverage(ctx, cell),
            }
        )
    if not rows:
        return empty_findings()
    return gpd.GeoDataFrame(rows, geometry="geometry", crs=WGS84)


def check_c2_geometry(ctx: Context) -> gpd.GeoDataFrame:
    """Empty or missing geometry, invalid geometry (with location) and sliver polygons."""
    sliver_m2 = float(ctx.rules.tolerances.get("sliver_area_m2", 0))
    parts = []
    for name in ctx.spatial_layers():
        gdf = ctx.layer(name)
        geom = gdf.geometry.values
        missing = np.asarray(shapely.is_missing(geom) | shapely.is_empty(geom))
        if missing.any():
            parts.append(
                findings_for(
                    gdf[missing], "C2", ctx.rules.severity_for("C2", "empty"), name,
                    "Feature has no geometry.",
                )
            )
        rest = gdf[~missing]
        valid = np.asarray(shapely.is_valid(rest.geometry.values))
        if (~valid).any():
            bad = rest[~valid]
            reasons = shapely.is_valid_reason(bad.geometry.values)
            msgs = [f"Invalid {t}: {describe_reason(r)}." for t, r in zip(bad.geom_type, reasons)]
            parts.append(
                findings_for(bad, "C2", ctx.rules.severity_for("C2", "invalid"), name, msgs)
            )
        if sliver_m2 > 0:
            is_poly = valid & rest.geom_type.isin(POLYGON_TYPES).to_numpy()
            polys = rest[is_poly]
            if len(polys):
                area = polys.to_crs(EQUAL_AREA).area.to_numpy()
                small = area < sliver_m2
                if small.any():
                    msgs = [
                        f"Sliver polygon: area {a:.2f} m² is below {sliver_m2:g} m²."
                        for a in area[small]
                    ]
                    parts.append(
                        findings_for(
                            polys[small], "C2", ctx.rules.severity_for("C2", "sliver"), name, msgs
                        )
                    )
    return concat_findings(parts)


def check_c3_mandatory_attributes(ctx: Context) -> gpd.GeoDataFrame:
    """Every attribute listed under mandatory_attributes in rules.yaml must have a value."""
    parts = []
    for name, attrs in sorted(ctx.rules.mandatory_attributes.items()):
        df = ctx.layer(name)
        if df is None or df.empty:
            continue
        for attr in attrs:
            missing = (
                _is_blank(df[attr]).to_numpy()
                if attr in df.columns
                else np.ones(len(df), dtype=bool)
            )
            if missing.any():
                parts.append(
                    findings_for(
                        df[missing], "C3", ctx.rules.severity_for("C3"), name,
                        f"Mandatory attribute {attr} is missing.",
                    )
                )
    return concat_findings(parts)


def check_c4_attribute_logic(ctx: Context) -> gpd.GeoDataFrame:
    """The shallow limit of a depth range may not be deeper than its deep limit."""
    parts = []
    for name in DEPTH_RANGE_CLASSES:
        df = ctx.layer(name)
        if df is None or not {"DRVAL1", "DRVAL2"} <= set(df.columns):
            continue
        bad = df[(df["DRVAL1"] > df["DRVAL2"]).fillna(False).to_numpy()]
        msgs = [
            f"DRVAL1 ({d1:g} m) is greater than DRVAL2 ({d2:g} m): the shallow limit is deeper "
            "than the deep limit."
            for d1, d2 in zip(bad["DRVAL1"], bad["DRVAL2"])
        ]
        parts.append(findings_for(bad, "C4", ctx.rules.severity_for("C4"), name, msgs))
    return concat_findings(parts)


def check_c5_soundings(ctx: Context) -> gpd.GeoDataFrame:
    """Each sounding vs the depth range of the depth/dredged area it lies in, within one cell.

    Shallower than DRVAL1 is the safety-relevant case: an ECDIS treats the whole area as at
    least DRVAL1 deep. Deeper than DRVAL2 usually means a hole that has no contour of its own.
    """
    tol = float(ctx.rules.tolerances.get("sounding_depth_m", 0))
    snd = ctx.layer("SOUNDG")
    if snd is None or snd.empty or "DEPTH" not in snd.columns:
        return empty_findings()
    snd = snd[["cell", "LNAM", "DEPTH", "geometry"]]

    parts = []
    for name in DEPTH_RANGE_CLASSES:
        areas = ctx.layer(name)
        if areas is None or "DRVAL1" not in areas.columns:
            continue
        areas = repaired_polygons(areas).assign(DRVAL2=areas.get("DRVAL2", np.nan))
        areas = areas[["cell", "LNAM", "DRVAL1", "DRVAL2", "geometry"]]
        j = gpd.sjoin(snd, areas, predicate="within", lsuffix="snd", rsuffix="area")
        j = j[j["cell_snd"] == j["cell_area"]]  # cells of different bands overlap
        j = j.rename(columns={"cell_snd": "cell", "LNAM_snd": "LNAM"})
        upper = j["DRVAL2"].fillna(np.inf)
        cases = {
            "shoaler": (
                (j["DEPTH"] < j["DRVAL1"] - tol).fillna(False).to_numpy(),
                "Sounding {d:g} m is shallower than the {name} it lies in ({rng}, LNAM {ref}); "
                "an ECDIS treats this area as at least {d1:g} m deep.",
            ),
            "deeper": (
                (j["DEPTH"] > upper + tol).fillna(False).to_numpy(),
                "Sounding {d:g} m is deeper than the {name} it lies in ({rng}, LNAM {ref}).",
            ),
        }
        for kind, (mask, template) in cases.items():
            sub = j[mask]
            msgs = [
                template.format(d=d, name=name, rng=_fmt_range(d1, d2), ref=ref, d1=d1)
                for d, d1, d2, ref in zip(sub["DEPTH"], sub["DRVAL1"], sub["DRVAL2"], sub["LNAM_area"])
            ]
            parts.append(
                findings_for(sub, "C5", ctx.rules.severity_for("C5", kind), "SOUNDG", msgs)
            )
    return concat_findings(parts)


def _group1(ctx: Context) -> gpd.GeoDataFrame:
    frames = []
    for name in ctx.rules.group1:
        df = ctx.layer(name)
        if df is not None and not df.empty:
            polys = repaired_polygons(df)
            frames.append(polys[["cell", "LNAM", "geometry"]].assign(object_class=name))
    if not frames:
        return gpd.GeoDataFrame(
            {"cell": [], "LNAM": [], "object_class": []}, geometry=[], crs=WGS84
        )
    return gpd.GeoDataFrame(pd.concat(frames, ignore_index=True), crs=WGS84)


def coverage_by_cell(ctx: Context) -> dict[str, object]:
    """Union of each cell's M_COVR areas with CATCOV = 1 (data present)."""
    cov = ctx.layer("M_COVR")
    if cov is None or "CATCOV" not in cov.columns:
        return {}
    cov = repaired_polygons(cov)
    cov = cov[(cov["CATCOV"] == 1).to_numpy()]
    return {cell: shapely.union_all(g.geometry.values) for cell, g in cov.groupby("cell")}


def check_c6_skin_of_earth(ctx: Context) -> gpd.GeoDataFrame:
    """Group 1 areas must cover each cell's data coverage exactly once.

    An ECDIS must know for every point whether it is land, water of a known depth, or
    unsurveyed: a gap leaves it undefined, an overlap makes it ambiguous.
    """
    gap_tol = float(ctx.rules.tolerances.get("gap_area_m2", 0))
    ovl_tol = float(ctx.rules.tolerances.get("overlap_area_m2", 0))
    group1 = _group1(ctx)
    coverage = coverage_by_cell(ctx)
    rows = []
    for cell in sorted(set(group1["cell"]) | set(coverage)):
        polys = group1[(group1["cell"] == cell).to_numpy()].reset_index(drop=True)
        geoms = polys.geometry.values.to_numpy() if len(polys) else np.array([], object)

        left, right, inter = interior_overlaps(geoms)
        areas = area_m2(inter) if len(inter) else np.array([])
        for i, k, g, a in zip(left, right, inter, areas):
            if g is None or a <= ovl_tol:
                continue
            a_cls, b_cls = polys.at[i, "object_class"], polys.at[k, "object_class"]
            rows.append({
                "kind": "overlap", "cell": cell, "object_class": a_cls,
                "feature_ref": polys.at[i, "LNAM"], "geometry": g,
                "message": f"{a_cls} {polys.at[i, 'LNAM']} and {b_cls} {polys.at[k, 'LNAM']} "
                f"overlap by {a:,.1f} m²: the skin of the earth must cover each point once.",
            })

        if cell in coverage:
            skin = shapely.union_all(geoms) if len(geoms) else None
            gap = coverage[cell] if skin is None else shapely.difference(coverage[cell], skin)
            gap_parts = [p for p in shapely.get_parts(gap) if p.geom_type in POLYGON_TYPES]
            for g, a in zip(gap_parts, area_m2(gap_parts) if gap_parts else []):
                if a <= gap_tol:
                    continue
                rows.append({
                    "kind": "gap", "cell": cell, "object_class": "M_COVR", "feature_ref": None,
                    "geometry": g,
                    "message": f"Gap of {a:,.1f} m² in the skin of the earth: no Group 1 area "
                    "(DEPARE, DRGARE, LNDARE, UNSARE, ...) covers this part of the cell's data "
                    "coverage.",
                })
    if not rows:
        return empty_findings()
    df = pd.DataFrame(rows)
    df["check_id"] = "C6"
    df["severity"] = [ctx.rules.severity_for("C6", k) for k in df["kind"]]
    return gpd.GeoDataFrame(df[FINDING_COLUMNS], geometry="geometry", crs=WGS84)


def check_c7_band_coverage(ctx: Context) -> gpd.GeoDataFrame:
    """Cells of the same usage band must not have overlapping data coverage."""
    ovl_tol = float(ctx.rules.tolerances.get("overlap_area_m2", 0))
    coverage = coverage_by_cell(ctx)
    rows = []
    for band, cells in _cells_by_band(coverage).items():
        geoms = np.array([coverage[c] for c in cells], dtype=object)
        left, right, inter = interior_overlaps(geoms)
        areas = area_m2(inter) if len(inter) else np.array([])
        for i, k, g, a in zip(left, right, inter, areas):
            if g is None or a <= ovl_tol:
                continue
            band_name = ctx.rules.usage_bands.get(band, "")
            rows.append({
                "check_id": "C7", "severity": ctx.rules.severity_for("C7"), "cell": cells[i],
                "object_class": "M_COVR", "feature_ref": cells[k], "geometry": g,
                "message": f"Data coverage of {cells[i]} and {cells[k]} (both band {band} "
                f"{band_name}) overlaps by {a / 1e6:,.3f} km²; an ECDIS could show either "
                "cell's data here.",
            })
    if not rows:
        return empty_findings()
    return gpd.GeoDataFrame(pd.DataFrame(rows)[FINDING_COLUMNS], geometry="geometry", crs=WGS84)


def _cells_by_band(coverage: dict[str, object]) -> dict[int, list[str]]:
    by_band: dict[int, list[str]] = {}
    for cell in sorted(coverage):
        by_band.setdefault(int(cell[2]), []).append(cell)
    return by_band


def band_coverage(ctx: Context) -> pd.DataFrame:
    """Per usage band: number of cells, covered area and overlapping area (km²)."""
    coverage = coverage_by_cell(ctx)
    rows = []
    for band, cells in _cells_by_band(coverage).items():
        geoms = np.array([coverage[c] for c in cells], dtype=object)
        _, _, inter = interior_overlaps(geoms)
        inter = [g for g in inter if g is not None]
        rows.append({
            "band": band,
            "name": ctx.rules.usage_bands.get(band, ""),
            "cells": len(cells),
            "coverage_km2": float(area_m2([shapely.union_all(geoms)])[0]) / 1e6,
            "overlap_km2": float(area_m2(inter).sum()) / 1e6 if inter else 0.0,
        })
    return pd.DataFrame(rows, columns=["band", "name", "cells", "coverage_km2", "overlap_km2"])


def check_c8_s102(ctx: Context) -> gpd.GeoDataFrame:
    """Optional: chart depth areas vs NOAA S-102 bathymetry tiles (`enc-qc fetch-s102`).

    Info only: areas where the S-102 surface is shallower than the depth area it lies in.
    Without tiles C8 finds nothing. See enc_qc/s102.py.
    """
    from enc_qc import s102

    results = s102.compare_all(ctx)
    if not results:
        log.info("C8 skipped: no S-102 tiles; run `enc-qc fetch-s102` first")
    ctx.tables[s102.CELLS_TABLE] = s102.cells_table(results)
    ctx.tables[s102.AREAS_TABLE] = s102.areas_table(results)
    return s102.findings_from(results, ctx.rules)


CheckFn = Callable[[Context], gpd.GeoDataFrame]
CHECKS: dict[str, tuple[str, CheckFn]] = {
    "C1": ("Cell is up to date", check_c1_up_to_date),
    "C2": ("Geometry validity", check_c2_geometry),
    "C3": ("Mandatory attributes", check_c3_mandatory_attributes),
    "C4": ("Attribute logic", check_c4_attribute_logic),
    "C5": ("Soundings vs depth areas", check_c5_soundings),
    "C6": ("Skin of the earth", check_c6_skin_of_earth),
    "C7": ("Coverage per usage band", check_c7_band_coverage),
    "C8": ("Chart vs S-102 bathymetry", check_c8_s102),
}


# --------------------------------------------------------------------------- running


def run_checks(ctx: Context, only: list[str] | None = None) -> gpd.GeoDataFrame:
    unknown = set(only or []) - set(CHECKS)
    if unknown:
        raise ValueError(f"unknown checks {sorted(unknown)}; available: {', '.join(CHECKS)}")
    parts = []
    for check_id, (title, fn) in CHECKS.items():
        if only and check_id not in only:
            continue
        start = time.perf_counter()
        found = fn(ctx)
        log.info(
            "%s %-25s %4d findings (%.1fs)", check_id, title, len(found), time.perf_counter() - start
        )
        parts.append(found)
    findings = concat_findings(parts)
    if len(findings):
        rank = findings["severity"].map({s: i for i, s in enumerate(SEVERITIES)})
        findings = findings.assign(_rank=rank).sort_values(
            ["_rank", "check_id", "cell", "object_class"], kind="stable"
        )
        findings = findings.drop(columns="_rank").reset_index(drop=True)
    return findings[FINDING_COLUMNS]


def write_findings(findings: gpd.GeoDataFrame, gpkg: str | Path) -> None:
    """Replace the `findings` layer in the GeoPackage."""
    pyogrio.write_dataframe(
        findings,
        gpkg,
        layer=FINDINGS_LAYER,
        driver="GPKG",
        geometry_type="Unknown",
        promote_to_multi=False,
    )


def write_tables(tables: dict[str, pd.DataFrame], gpkg: str | Path) -> None:
    """Store extra tables in the GeoPackage; an empty table removes a stale one."""
    existing = {name for name, _ in pyogrio.list_layers(gpkg)}
    for name, df in tables.items():
        if len(df):
            pyogrio.write_dataframe(df, gpkg, layer=name, driver="GPKG")
        elif name in existing:
            from osgeo import ogr

            with ogr.ExceptionMgr(useExceptions=True):
                ds = ogr.Open(str(gpkg), 1)
                ds.DeleteLayer(name)
                ds = None  # closes the GeoPackage


def release_gate_passed(findings: pd.DataFrame) -> bool:
    return not (findings["severity"] == "error").any()


def summary(findings: pd.DataFrame, checks: list[str] | None = None) -> str:
    lines = []
    for check_id in checks or list(CHECKS):
        sub = findings[findings["check_id"] == check_id]
        counts = sub["severity"].value_counts()
        cols = "  ".join(f"{int(counts.get(s, 0)):4d} {s}" for s in SEVERITIES)
        lines.append(f"{check_id} {CHECKS[check_id][0]:25} {cols}")
    errors = findings[findings["severity"] == "error"]
    if errors.empty:
        lines.append(f"Release gate: PASS (0 errors, {len(findings)} other findings)")
    else:
        cells = sorted(errors["cell"].dropna().unique())
        lines.append(
            f"Release gate: FAIL ({len(errors)} errors in {len(cells)} cells: {', '.join(cells)})"
        )
    return "\n".join(lines)
