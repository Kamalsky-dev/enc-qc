"""Step 5: small data files for the static dashboard in site/.

  site/data/summary.json      the run: time, release gate, counts, one row per cell, cells
                              updated since the previous run, coverage per band
  site/data/coverage.geojson  one simplified coverage polygon per cell, with its result
  site/data/findings.geojson  one point per finding (a point inside the area for area findings)
  site/data/history.json      one entry per run, for the trend chart
  site/data/s102.geojson      optional C8: areas where S-102 is shallower than the chart

The dashboard (site/index.html, site/app.js) only reads these files. The previous run's
summary.json and history.json are read from the same folder before they are replaced: locally
they are the last export; in the weekly workflow they are downloaded from the live site first.
Depth areas and soundings are not exported, so the files stay small.
"""

from __future__ import annotations

import json
import logging
import math
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import shapely

from enc_qc import __version__
from enc_qc import checks as C
from enc_qc import report as R
from enc_qc.fetch import CANCELLED, AreaConfig, read_manifest

log = logging.getLogger(__name__)

SIMPLIFY_DEG = 0.0002  # about 20 m: plenty for a coverage outline on a web map
DECIMALS = 5  # about 1 m
HISTORY_MAX = 156  # three years of weekly runs
S102_SIMPLIFY_DEG = 0.0001  # about 10 m: shoal areas are built from ~32 m blocks
FILES = ("summary.json", "coverage.geojson", "findings.geojson", "history.json", "s102.geojson")


# --------------------------------------------------------------------------- helpers


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def clean(value):
    """numpy/pandas scalars to plain JSON values; NaN and blanks to None."""
    if value is None:
        return None
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        return None if math.isnan(value) else float(value)
    if isinstance(value, str):
        return value or None
    return value


def as_int(value):
    value = clean(value)
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def read_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        log.warning("ignoring %s: %s", path, exc)
        return default


def write_json(path: Path, obj) -> int:
    text = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    path.write_text(text, encoding="utf-8")
    return len(text.encode("utf-8"))


def geojson_geometry(geom, simplify: float = 0.0):
    """A GeoJSON geometry dict with coordinates rounded to ~1 m, or None."""
    if geom is None or geom.is_empty:
        return None
    if simplify:
        geom = shapely.simplify(geom, simplify, preserve_topology=True)
    geom = shapely.transform(geom, lambda xy: np.round(xy, DECIMALS))
    return shapely.geometry.mapping(geom)


def repository_from_env() -> str | None:
    """The GitHub repository URL when running in GitHub Actions."""
    repo = os.environ.get("GITHUB_REPOSITORY")
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    return f"{server}/{repo}" if repo else None


# --------------------------------------------------------------------------- content


def cell_rows(results) -> list[dict]:
    """One JSON row per cell, from report.cell_results()."""
    rows = []
    for cell, r in results.iterrows():
        rows.append({
            "cell": cell,
            "title": clean(r["title"]),
            "band": int(r["band"]),
            "edition": as_int(r["edition"]),
            "update": as_int(r["update"]),
            "issue_date": clean(r["issue_date"]),
            "status": clean(r["status"]),
            "read": r["source"] == "DSID",
            "result": r["result"],
            "error": int(r["error"]),
            "warning": int(r["warning"]),
            "info": int(r["info"]),
            "checks": clean(r["checks"]),
        })
    return rows


def _edition(row: dict | None) -> str | None:
    if not row or row.get("edition") is None:
        return None
    return f"{row['edition']}.{row['update'] or 0}"


def changes_since(previous: list[dict] | None, rows: list[dict]) -> list[dict]:
    """Cells that are new, removed, cancelled or have a new edition/update since last run.

    `previous` is None on the first run: nothing to compare with, so no changes.
    """
    if previous is None:
        return []
    before = {r["cell"]: r for r in previous}
    now = {r["cell"]: r for r in rows}
    out = []
    for cell in sorted(set(before) | set(now)):
        b, n = before.get(cell), now.get(cell)
        if b is None:
            change = "new cell"
        elif n is None:
            change = "removed"
        elif n.get("status") == CANCELLED and b.get("status") != CANCELLED:
            change = "cancelled"
        elif n.get("edition") != b.get("edition"):
            change = "new edition"
        elif n.get("update") != b.get("update"):
            change = "new update"
        else:
            continue
        out.append({"cell": cell, "change": change, "from": _edition(b), "to": _edition(n)})
    return out


def coverage_collection(ctx: C.Context, rows: list[dict], updated: set[str]) -> dict:
    coverage = C.coverage_by_cell(ctx)
    features = []
    for row in rows:
        geom = coverage.get(row["cell"])
        if geom is None:  # not read, e.g. cancelled: catalog extent or the cell file's M_COVR
            geom = C.cell_coverage(ctx, row["cell"])
        props = {k: row[k] for k in ("cell", "title", "band", "edition", "update", "issue_date",
                                     "status", "result", "error", "warning", "info")}
        props["updated"] = row["cell"] in updated
        features.append({"type": "Feature", "properties": props,
                         "geometry": geojson_geometry(geom, SIMPLIFY_DEG)})
    return {"type": "FeatureCollection", "features": features}


def findings_collection(findings) -> dict:
    lon, lat = R.locate(findings)
    features = []
    attrs = findings.drop(columns="geometry")
    for row, x, y in zip(attrs.itertuples(index=False), lon, lat):
        located = not (np.isnan(x) or np.isnan(y))
        features.append({
            "type": "Feature",
            "properties": {
                "check_id": row.check_id,
                "severity": row.severity,
                "cell": clean(row.cell),
                "band": int(row.cell[2]) if isinstance(row.cell, str) else None,
                "object_class": clean(row.object_class),
                "feature_ref": clean(row.feature_ref),
                "message": row.message,
                "position": R.format_position(x, y),
            },
            "geometry": ({"type": "Point", "coordinates": [round(float(x), 6), round(float(y), 6)]}
                         if located else None),
        })
    return {"type": "FeatureCollection", "features": features}


def s102_collection(findings) -> dict:
    """C8 findings as polygons, for the map layer of S-102 shoal areas."""
    c8 = findings[(findings["check_id"] == "C8").to_numpy()]
    lon, lat = R.locate(c8)
    features = []
    for row, geom, x, y in zip(c8.drop(columns="geometry").itertuples(index=False),
                               c8.geometry.values, lon, lat):
        features.append({
            "type": "Feature",
            "properties": {
                "check_id": row.check_id,
                "severity": row.severity,
                "cell": clean(row.cell),
                "band": int(row.cell[2]) if isinstance(row.cell, str) else None,
                "object_class": clean(row.object_class),
                "feature_ref": clean(row.feature_ref),
                "message": row.message,
                "position": R.format_position(x, y),
            },
            "geometry": geojson_geometry(geom, S102_SIMPLIFY_DEG),
        })
    return {"type": "FeatureCollection", "features": features}


S102_FIELDS = (
    "cell", "tile", "issue_date", "pixel_m", "compared", "note", "coverage_pct", "within_pct",
    "shoaler_pct", "deeper_pct", "shoal_areas", "shoal_km2", "soundings", "soundings_within",
    "soundings_shoaler", "sounding_median_diff_m",
)


def s102_summary(gpkg: Path, rules: C.Rules) -> dict | None:
    """Per-cell C8 statistics for summary.json; None when C8 did not run."""
    from enc_qc.s102 import CELLS_TABLE

    table = R.load_table(gpkg, CELLS_TABLE)
    if table is None or table.empty:
        return None
    cells = []
    for rec in table.to_dict(orient="records"):
        row = {k: clean(rec.get(k)) for k in S102_FIELDS}
        row["compared"] = bool(rec.get("compared"))
        row["band"] = int(rec["cell"][2])
        cells.append(row)
    return {
        "tolerance_m": float(rules.tolerances.get("s102_depth_m", 0.3)),
        "min_area_m2": float(rules.tolerances.get("s102_area_m2", 10_000)),
        "cells": cells,
    }


def history_entry(summary: dict) -> dict:
    return {
        "run": summary["generated"],
        "gate": summary["gate"],
        **summary["counts"],
        "cells_checked": summary["cells"]["checked"],
        "fail": summary["cells"]["FAIL"],
        "warn": summary["cells"]["WARN"],
        "pass": summary["cells"]["PASS"],
        "updated": len(summary["updates"]),
    }


def append_history(history: list[dict], entry: dict) -> list[dict]:
    """Add this run; a re-run on the same day replaces that day's entry."""
    day = entry["run"][:10]
    kept = [h for h in history if isinstance(h, dict) and str(h.get("run", ""))[:10] != day]
    return sorted(kept + [entry], key=lambda h: h["run"])[-HISTORY_MAX:]


# --------------------------------------------------------------------------- main


@dataclass
class ExportResult:
    out_dir: Path
    sizes: dict[str, int] = field(default_factory=dict)
    runs: int = 0
    updates: list[dict] = field(default_factory=list)
    previous_run: str | None = None

    def text(self) -> str:
        files = ", ".join(f"{name} {size / 1024:,.0f} KB" for name, size in self.sizes.items())
        if self.previous_run is None:
            since = "first run, nothing to compare with"
        else:
            since = f"{len(self.updates)} cells updated since {self.previous_run[:10]}"
        return f"{self.out_dir}: {files}\n{self.runs} runs in history; {since}"


def export_web(
    gpkg: str | Path = "output/enc.gpkg",
    data_dir: str | Path = "data",
    rules_path: str | Path = "config/rules.yaml",
    site_dir: str | Path = "site",
    *,
    area_path: str | Path | None = "config/area.yaml",
    repository: str | None = None,
    now: datetime | None = None,
) -> ExportResult:
    gpkg, data_dir = Path(gpkg), Path(data_dir)
    out = Path(site_dir) / "data"
    out.mkdir(parents=True, exist_ok=True)
    previous = read_json(out / "summary.json", None)
    history = read_json(out / "history.json", [])
    if not isinstance(history, list):
        history = []

    findings = R.load_findings(gpkg)
    rules = C.Rules.from_yaml(rules_path)
    ctx = C.Context(gpkg, rules, data_dir)
    manifest = read_manifest(data_dir / "manifest.csv")
    results = R.cell_results(findings, R.cell_table(gpkg, manifest, findings))
    rows = cell_rows(results)
    previous_rows = previous.get("cell_rows") if isinstance(previous, dict) else None
    updates = changes_since(previous_rows, rows)
    area = ""
    if area_path is not None and Path(area_path).exists():
        area = AreaConfig.from_yaml(area_path).name

    counts = findings["severity"].value_counts()
    severity_counts = {s: int(counts.get(s, 0)) for s in C.SEVERITIES}
    by_result = results["result"].value_counts()
    summary = {
        "generated": iso_utc(now or datetime.now(timezone.utc)),
        "previous_run": previous.get("generated") if isinstance(previous, dict) else None,
        "enc_qc_version": __version__,
        "area": area,
        "repository": repository if repository is not None else repository_from_env(),
        "gate": "PASS" if C.release_gate_passed(findings) else "FAIL",
        "counts": severity_counts,
        "cells": {"total": len(rows), "checked": sum(r["read"] for r in rows),
                  **{k: int(by_result.get(k, 0)) for k in R.RESULT_ORDER}},
        "checks": {cid: title for cid, (title, _) in C.CHECKS.items()},
        "usage_bands": {str(k): v for k, v in rules.usage_bands.items()},
        "updates": updates,
        "cell_rows": rows,
        "bands": [{"band": int(b["band"]), "name": b["name"], "cells": int(b["cells"]),
                   "coverage_km2": round(float(b["coverage_km2"]), 1),
                   "overlap_km2": round(float(b["overlap_km2"]), 3)}
                  for b in C.band_coverage(ctx).to_dict(orient="records")],
        "s102": s102_summary(gpkg, rules),
    }
    history = append_history(history, history_entry(summary))

    updated = {u["cell"] for u in updates}
    result = ExportResult(out_dir=out, updates=updates, runs=len(history),
                          previous_run=summary["previous_run"])
    result.sizes["summary.json"] = write_json(out / "summary.json", summary)
    result.sizes["coverage.geojson"] = write_json(
        out / "coverage.geojson", coverage_collection(ctx, rows, updated))
    result.sizes["findings.geojson"] = write_json(
        out / "findings.geojson", findings_collection(findings))
    result.sizes["history.json"] = write_json(out / "history.json", history)
    result.sizes["s102.geojson"] = write_json(out / "s102.geojson", s102_collection(findings))
    return result
