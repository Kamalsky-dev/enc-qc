"""Checks C1-C4 on a tiny synthetic GeoPackage with one planted error of each kind."""

from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import pyogrio
import pytest
from shapely.geometry import Point, Polygon, box

from enc_qc import checks as C
from enc_qc.cli import main
from enc_qc.fetch import CatalogEntry, write_manifest
from enc_qc.read import write_gpkg

RULES = Path(__file__).resolve().parents[1] / "config" / "rules.yaml"
A, B = "US4AAAAA", "US5BBBBB"

SQUARE = box(-82.70, 27.60, -82.69, 27.61)  # ~1 km across
BOWTIE = Polygon([(-82.68, 27.60), (-82.67, 27.61), (-82.67, 27.60), (-82.68, 27.61)])
SLIVER = Polygon([(-82.66, 27.60), (-82.66 + 2e-5, 27.60), (-82.66, 27.60 + 2e-6)])  # ~0.4 m²


def _depare(rows):
    """rows: (cell, lnam, geometry, drval1, drval2)"""
    cell, lnam, geom, d1, d2 = zip(*rows)
    return gpd.GeoDataFrame(
        {"cell": cell, "band": [int(c[2]) for c in cell], "LNAM": lnam, "DRVAL1": d1, "DRVAL2": d2},
        geometry=list(geom),
        crs=C.WGS84,
    )


def _dsid(editions: dict[str, tuple[int, int]]):
    return pd.DataFrame(
        {
            "cell": list(editions),
            "band": [int(c[2]) for c in editions],
            "DSID_EDTN": [str(e) for e, _ in editions.values()],
            "DSID_UPDN": [str(u) for _, u in editions.values()],
        }
    )


def _mcovr(catcov, geom=box(-82.8, 27.5, -82.5, 27.9)):
    return gpd.GeoDataFrame(
        {"cell": [A] * len(catcov), "band": [4] * len(catcov), "LNAM": [f"M{i}" for i in range(len(catcov))],
         "CATCOV": catcov},
        geometry=[geom] * len(catcov),
        crs=C.WGS84,
    )


def _lights():
    return gpd.GeoDataFrame(
        {"cell": [A], "band": [4], "LNAM": ["L1"], "COLOUR": ["1,4"]},
        geometry=[Point(-82.65, 27.65)],
        crs=C.WGS84,
    )


@pytest.fixture
def broken_gpkg(tmp_path):
    """One feature per kind of error, plus clean features that must not be flagged."""
    layers = {
        "DSID": _dsid({A: (1, 2), B: (3, 0)}),
        "DEPARE": _depare(
            [
                (A, "OK", SQUARE, 0.0, 5.0),
                (A, "EQUAL", SQUARE, 5.0, 5.0),
                (A, "BOWTIE", BOWTIE, 0.0, 5.0),
                (A, "NOGEOM", None, 0.0, 5.0),
                (A, "SLIVER", SLIVER, 0.0, 5.0),
                (B, "REVERSED", SQUARE, 10.0, 5.0),
                (B, "NODRVAL2", SQUARE, 5.0, np.nan),
            ]
        ),
        "M_COVR": _mcovr([1, None]),
        "LIGHTS": _lights(),
    }
    path = tmp_path / "enc.gpkg"
    write_gpkg(layers, path)
    return path


@pytest.fixture
def clean_gpkg(tmp_path):
    layers = {
        "DSID": _dsid({A: (1, 2)}),
        "DEPARE": _depare([(A, "OK", SQUARE, 0.0, 5.0)]),
        "M_COVR": _mcovr([1], SQUARE),  # the depth area covers the whole cell: no C6 gap
        "LIGHTS": _lights(),
    }
    path = tmp_path / "enc.gpkg"
    write_gpkg(layers, path)
    return path


@pytest.fixture
def rules():
    return C.Rules.from_yaml(RULES)


def _entry(cell, edition, update):
    return CatalogEntry(
        cell=cell, title="t", edition=edition, update=update, edition_date="2026-01-01",
        issue_date="2026-06-01", scale=45000, zip_url="", extent=box(-82.8, 27.5, -82.5, 27.9),
    )


def _refs(findings, check_id):
    return sorted(findings.loc[findings.check_id == check_id, "feature_ref"])


# --------------------------------------------------------------------------- rules


def test_rules_kind_overrides_check_severity(rules):
    assert rules.severity_for("C2") == "error"
    assert rules.severity_for("C2", "sliver") == "warning"
    assert rules.severity_for("C2", "no-such-kind") == "error"


def test_rules_reject_unknown_severity(tmp_path):
    p = tmp_path / "rules.yaml"
    p.write_text("severity:\n  C2: fatal\n")
    with pytest.raises(ValueError, match="severities"):
        C.Rules.from_yaml(p)


# --------------------------------------------------------------------------- C1


def test_c1_flags_out_of_date_cancelled_and_unread_cells(broken_gpkg, rules):
    manifest = {
        A: {"cell": A, "status": "active", "update": "2"},  # DSID 1.2 == catalog 1.2
        B: {"cell": B, "status": "active", "update": "0"},  # DSID 3.0, catalog has 3.1
        "US3CXL00": {"cell": "US3CXL00", "status": "cancelled", "update": "1"},
        "US5UNRD0": {"cell": "US5UNRD0", "status": "active", "update": "0"},  # not in GeoPackage
    }
    catalog = {A: _entry(A, 1, 2), B: _entry(B, 3, 1),
               "US3CXL00": _entry("US3CXL00", 52, 1), "US5UNRD0": _entry("US5UNRD0", 1, 0)}
    ctx = C.Context(broken_gpkg, rules, manifest=manifest, catalog=catalog)
    f = C.check_c1_up_to_date(ctx).set_index("cell")

    assert sorted(f.index) == sorted([B, "US3CXL00", "US5UNRD0"])
    assert "local edition 3 update 0, catalog edition 3 update 1" in f.loc[B, "message"]
    assert "cancelled" in f.loc["US3CXL00", "message"]
    assert "missing from the GeoPackage" in f.loc["US5UNRD0", "message"]
    assert set(f["severity"]) == {"warning"}
    assert f.geometry.notna().all()  # located at the cell's catalog coverage


def test_c1_locates_cell_by_mcovr_when_catalog_has_no_extent(broken_gpkg, rules):
    # NOAA's catalog has no extent for cancelled cells; fall back to the cell's own M_COVR
    entry = _entry(A, 1, 3)
    entry = CatalogEntry(**{**entry.__dict__, "extent": None})
    manifest = {A: {"cell": A, "status": "active", "update": "2"}}
    ctx = C.Context(broken_gpkg, rules, manifest=manifest, catalog={A: entry})
    f = C.check_c1_up_to_date(ctx)
    assert len(f) == 1
    assert f.geometry.iloc[0].equals(box(-82.8, 27.5, -82.5, 27.9))  # the CATCOV=1 polygon


def test_c1_skips_without_catalog(broken_gpkg, rules):
    ctx = C.Context(broken_gpkg, rules, manifest={A: {"status": "active"}}, catalog={})
    assert C.check_c1_up_to_date(ctx).empty


# --------------------------------------------------------------------------- C2


def test_c2_flags_invalid_empty_and_sliver_geometry(broken_gpkg, rules):
    f = C.check_c2_geometry(C.Context(broken_gpkg, rules)).set_index("feature_ref")

    assert sorted(f.index) == ["BOWTIE", "NOGEOM", "SLIVER"]
    assert "Self-intersection at lon" in f.loc["BOWTIE", "message"]
    assert f.loc["BOWTIE", "severity"] == "error"
    assert f.loc["NOGEOM", "severity"] == "error"
    assert f.loc["SLIVER", "severity"] == "warning"
    assert "below 10 m²" in f.loc["SLIVER", "message"]


def test_c2_ignores_its_own_findings_layer(broken_gpkg, rules):
    C.write_findings(C.check_c2_geometry(C.Context(broken_gpkg, rules)), broken_gpkg)
    again = C.check_c2_geometry(C.Context(broken_gpkg, rules))
    assert len(again) == 3


# --------------------------------------------------------------------------- C3, C4


def test_c3_flags_missing_mandatory_attributes(broken_gpkg, rules):
    f = C.check_c3_mandatory_attributes(C.Context(broken_gpkg, rules))
    assert sorted(zip(f.object_class, f.feature_ref, f.message)) == [
        ("DEPARE", "NODRVAL2", "Mandatory attribute DRVAL2 is missing."),
        ("M_COVR", "M1", "Mandatory attribute CATCOV is missing."),
    ]
    assert set(f.severity) == {"error"}


def test_c3_missing_column_flags_every_feature(tmp_path, rules):
    no_col = _depare([(A, "X", SQUARE, 0.0, 5.0), (A, "Y", SQUARE, 1.0, 2.0)]).drop(columns="DRVAL2")
    write_gpkg({"DEPARE": no_col}, tmp_path / "enc.gpkg")
    f = C.check_c3_mandatory_attributes(C.Context(tmp_path / "enc.gpkg", rules))
    assert _refs(f, "C3") == ["X", "Y"]


def test_c4_flags_reversed_depth_range_only(broken_gpkg, rules):
    f = C.check_c4_attribute_logic(C.Context(broken_gpkg, rules))
    assert _refs(f, "C4") == ["REVERSED"]
    assert "DRVAL1 (10 m) is greater than DRVAL2 (5 m)" in f.message.iloc[0]


# --------------------------------------------------------------------------- running


def test_run_checks_returns_standard_columns_sorted_by_severity(broken_gpkg, rules):
    f = C.run_checks(C.Context(broken_gpkg, rules))
    assert list(f.columns) == C.FINDING_COLUMNS
    assert f.crs.to_epsg() == 4326
    severities = f.severity.tolist()
    assert severities == sorted(severities, key=C.SEVERITIES.index)
    assert not C.release_gate_passed(f)


def test_spatial_checks_run_despite_invalid_geometry(broken_gpkg, rules):
    # The bowtie used for C2 made GEOS raise TopologyException in C6 before repair was added
    f = C.run_checks(C.Context(broken_gpkg, rules), only=["C5", "C6", "C7"])
    assert (f.check_id == "C6").any()


def test_run_checks_rejects_unknown_check(clean_gpkg, rules):
    with pytest.raises(ValueError, match="unknown checks"):
        C.run_checks(C.Context(clean_gpkg, rules), only=["C99"])


def _cli(gpkg, data_dir, *extra):
    return main(["check", "--gpkg", str(gpkg), "--data-dir", str(data_dir), "--rules", str(RULES), *extra])


def test_cli_release_gate_fails_on_errors_and_replaces_findings(broken_gpkg, tmp_path, capsys):
    data = tmp_path / "data"
    write_manifest(data / "manifest.csv", {A: {"cell": A, "status": "active"}})
    assert _cli(broken_gpkg, data) == 1
    n = pyogrio.read_info(broken_gpkg, layer="findings")["features"]
    assert n > 0
    assert _cli(broken_gpkg, data) == 1
    assert pyogrio.read_info(broken_gpkg, layer="findings")["features"] == n  # replaced, not appended
    assert "Release gate: FAIL" in capsys.readouterr().out


def test_cli_release_gate_passes_on_clean_data(clean_gpkg, tmp_path, capsys):
    assert _cli(clean_gpkg, tmp_path) == 0
    assert "Release gate: PASS" in capsys.readouterr().out
    assert pyogrio.read_info(clean_gpkg, layer="findings")["features"] == 0


def test_cli_without_gpkg_says_run_read(tmp_path, capsys):
    assert _cli(tmp_path / "missing.gpkg", tmp_path) == 2
    assert "enc-qc read" in capsys.readouterr().err


# --------------------------------------------------------------------------- real data

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(
    not (ROOT / "output" / "enc.gpkg").exists() or not (ROOT / "data" / "manifest.csv").exists(),
    reason="run `enc-qc fetch` and `enc-qc read` first",
)
def test_real_data_checks_run(rules):
    from enc_qc.fetch import CANCELLED, read_manifest

    ctx = C.Context(ROOT / "output" / "enc.gpkg", rules, ROOT / "data")
    f = C.run_checks(ctx)
    assert list(f.columns) == C.FINDING_COLUMNS
    cancelled = {c for c, r in read_manifest(ROOT / "data" / "manifest.csv").items()
                 if r["status"] == CANCELLED}
    is_cancelled = f.message.str.contains("cancelled")
    assert set(f.loc[is_cancelled, "cell"]) == cancelled
    assert f.loc[is_cancelled].geometry.notna().all()  # located on the map
    assert f.geometry.notna().all()
