"""Step 3: QC checks on output/enc.gpkg.

Every check takes a Context and returns a GeoDataFrame of findings with FINDING_COLUMNS:
check_id, severity, cell, object_class, feature_ref, message, geometry (WGS 84).
`feature_ref` is the feature's LNAM (S-57 long name: agency + feature id), so a finding can
be traced back to the exact feature in the producer's data.

C1  Cell is up to date     manifest + each cell's DSID vs the NOAA catalog
C2  Geometry validity      invalid, empty and sliver geometries
C3  Mandatory attributes   rules.yaml: mandatory_attributes
C4  Attribute logic        DRVAL1 <= DRVAL2 on DEPARE and DRGARE

Release gate: any finding with severity `error` means the data cannot be released.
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
    row = ctx.manifest.get(cell)
    if row and ctx.data_dir is not None and (ctx.data_dir / row["local_path"]).exists():
        from enc_qc.read import S57_OPEN_OPTIONS

        try:
            cov = pyogrio.read_dataframe(
                ctx.data_dir / row["local_path"], layer="M_COVR", **S57_OPEN_OPTIONS
            )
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


CheckFn = Callable[[Context], gpd.GeoDataFrame]
CHECKS: dict[str, tuple[str, CheckFn]] = {
    "C1": ("Cell is up to date", check_c1_up_to_date),
    "C2": ("Geometry validity", check_c2_geometry),
    "C3": ("Mandatory attributes", check_c3_mandatory_attributes),
    "C4": ("Attribute logic", check_c4_attribute_logic),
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
            "%s %-22s %4d findings (%.1fs)", check_id, title, len(found), time.perf_counter() - start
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


def release_gate_passed(findings: pd.DataFrame) -> bool:
    return not (findings["severity"] == "error").any()


def summary(findings: pd.DataFrame, checks: list[str] | None = None) -> str:
    lines = []
    for check_id in checks or list(CHECKS):
        sub = findings[findings["check_id"] == check_id]
        counts = sub["severity"].value_counts()
        cols = "  ".join(f"{int(counts.get(s, 0)):4d} {s}" for s in SEVERITIES)
        lines.append(f"{check_id} {CHECKS[check_id][0]:22} {cols}")
    errors = findings[findings["severity"] == "error"]
    if errors.empty:
        lines.append(f"Release gate: PASS (0 errors, {len(findings)} other findings)")
    else:
        cells = sorted(errors["cell"].dropna().unique())
        lines.append(
            f"Release gate: FAIL ({len(errors)} errors in {len(cells)} cells: {', '.join(cells)})"
        )
    return "\n".join(lines)
