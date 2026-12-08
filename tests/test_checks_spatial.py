"""C5-C7 on synthetic data with planted errors, and on real cells broken on purpose."""

from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import pyogrio
import pytest
from shapely.geometry import Point, Polygon, box

from enc_qc import checks as C
from enc_qc.read import write_gpkg

ROOT = Path(__file__).resolve().parents[1]
RULES = ROOT / "config" / "rules.yaml"
A, B = "US5AAAAA", "US5BBBBB"
X0, Y0 = -82.70, 27.60


def sq(dx, dy=0.0, w=0.01, h=0.01):
    """A box near Tampa, offset in degrees (0.01° is about 1 km)."""
    return box(X0 + dx, Y0 + dy, X0 + dx + w, Y0 + dy + h)


def layer(rows, **columns):
    """rows: (cell, LNAM, geometry, *values matching `columns` order)"""
    names = list(columns)
    data = {"cell": [r[0] for r in rows], "band": [int(r[0][2]) for r in rows],
            "LNAM": [r[1] for r in rows]}
    for i, name in enumerate(names):
        data[name] = [r[3 + i] for r in rows]
    return gpd.GeoDataFrame(data, geometry=[r[2] for r in rows], crs=C.WGS84)


@pytest.fixture
def rules():
    return C.Rules.from_yaml(RULES)


def same_shape(a, b) -> bool:
    """Same polygon regardless of start vertex and ring orientation."""
    return a.normalize().equals_exact(b.normalize(), 1e-9)


def ctx_for(tmp_path, rules, layers):
    path = tmp_path / "enc.gpkg"
    write_gpkg(layers, path)
    return C.Context(path, rules)


# --------------------------------------------------------------------------- C5


def test_c5_flags_shoaler_and_deeper_soundings_within_the_same_cell(tmp_path, rules):
    depare = layer(
        [(A, "D1", sq(0), 5.0, 10.0),
         (B, "D2", sq(0), 0.0, 2.0)],  # another cell (band) over the same water
        DRVAL1=None, DRVAL2=None,
    )
    drgare = layer([(A, "G1", sq(0.02), 8.0, np.nan)], DRVAL1=None, DRVAL2=None)  # no DRVAL2
    inside, in_drgare = Point(X0 + 0.005, Y0 + 0.005), Point(X0 + 0.025, Y0 + 0.005)
    soundg = layer(
        [(A, "OK", inside, 7.0), (A, "TOL", inside, 4.95), (A, "SHOAL", inside, 3.0),
         (A, "DEEP", inside, 12.0), (A, "EDGE", Point(X0, Y0 + 0.005), 1.0),
         (A, "GSHOAL", in_drgare, 7.0), (A, "GDEEP", in_drgare, 20.0),
         (B, "BOK", inside, 1.0)],
        DEPTH=None,
    )
    ctx = ctx_for(tmp_path, rules, {"DEPARE": depare, "DRGARE": drgare, "SOUNDG": soundg})
    f = C.check_c5_soundings(ctx).set_index("feature_ref")

    assert sorted(f.index) == ["DEEP", "GSHOAL", "SHOAL"]
    assert f.loc["SHOAL", "severity"] == "warning"
    assert "shallower" in f.loc["SHOAL", "message"] and "at least 5 m deep" in f.loc["SHOAL", "message"]
    assert f.loc["DEEP", "severity"] == "info"
    assert "deeper" in f.loc["DEEP", "message"] and "LNAM D1" in f.loc["DEEP", "message"]
    assert "8 m to no limit" in f.loc["GSHOAL", "message"]
    assert (f["object_class"] == "SOUNDG").all()


def test_c5_without_soundings_finds_nothing(tmp_path, rules):
    ctx = ctx_for(tmp_path, rules, {"DEPARE": layer([(A, "D1", sq(0), 0.0, 5.0)], DRVAL1=None, DRVAL2=None)})
    assert C.check_c5_soundings(ctx).empty


# --------------------------------------------------------------------------- C6


def _skin_layers():
    #  |  D1  |  L1  |
    #              | D2 |      <- D2 overlaps half of L1
    #  |<------- M_COVR (data coverage) ------->|  <- last 0.005° not covered: a gap
    return {
        "DEPARE": layer([(A, "D1", sq(0), 0.0, 5.0), (A, "D2", sq(0.015), 5.0, 10.0)],
                        DRVAL1=None, DRVAL2=None),
        "LNDARE": layer([(A, "L1", sq(0.01)), (A, "LPT", Point(X0 + 0.0275, Y0 + 0.005))]),
        "ACHARE": layer([(A, "AC", sq(0.02, w=0.01))]),  # not Group 1: must not fill the gap
        "M_COVR": layer([(A, "C1", sq(0, w=0.03), 1), (A, "C2", sq(0, 0.02), 2)], CATCOV=None),
    }


def test_c6_finds_overlap_and_gap(tmp_path, rules):
    f = C.check_c6_skin_of_earth(ctx_for(tmp_path, rules, _skin_layers()))
    assert set(f["severity"]) == {"error"}

    overlaps = f[f.message.str.contains("overlap")]
    assert len(overlaps) == 1
    assert "D2" in overlaps.message.iloc[0] and "L1" in overlaps.message.iloc[0]
    assert same_shape(overlaps.geometry.iloc[0], sq(0.015, w=0.005))

    gaps = f[f.message.str.startswith("Gap")]
    assert len(gaps) == 1
    assert same_shape(gaps.geometry.iloc[0], sq(0.025, w=0.005))
    assert gaps["object_class"].iloc[0] == "M_COVR"


def test_c6_survives_invalid_geometry(tmp_path, rules):
    # A self-intersecting depth area (C2's job to report) must not crash the skin-of-earth check
    layers = _skin_layers()
    # fills the 0.005° gap strip with a ring that crosses itself in the middle
    bowtie = Polygon([(X0 + 0.025, Y0), (X0 + 0.03, Y0 + 0.01), (X0 + 0.03, Y0), (X0 + 0.025, Y0 + 0.01)])
    layers["DEPARE"] = pd.concat(
        [layers["DEPARE"], layer([(A, "BOWTIE", bowtie, 0.0, 5.0)], DRVAL1=None, DRVAL2=None)],
        ignore_index=True,
    )
    f = C.check_c6_skin_of_earth(ctx_for(tmp_path, rules, layers))
    assert f.message.str.contains("overlap").sum() == 1  # D2/L1 still found
    # the bowtie fills two triangles of the former gap, so two smaller gaps remain
    assert f.message.str.startswith("Gap").sum() == 2


def test_c6_touching_areas_that_cover_the_cell_are_clean(tmp_path, rules):
    layers = _skin_layers()
    layers["DEPARE"] = layer([(A, "D1", sq(0), 0.0, 5.0), (A, "D2", sq(0.02), 5.0, 10.0)],
                             DRVAL1=None, DRVAL2=None)
    assert C.check_c6_skin_of_earth(ctx_for(tmp_path, rules, layers)).empty


# --------------------------------------------------------------------------- C7


def _coverage_layers():
    return {
        "M_COVR": layer(
            [("US5AAAAA", "a", sq(0), 1),
             ("US5BBBBB", "b", sq(0.005), 1),  # overlaps A by half
             ("US5CCCCC", "c", sq(-0.01), 1),  # touches A
             ("US4DDDDD", "d", sq(0), 1)],     # same place, other band
            CATCOV=None,
        )
    }


def test_c7_flags_overlap_within_a_band_only(tmp_path, rules):
    f = C.check_c7_band_coverage(ctx_for(tmp_path, rules, _coverage_layers()))
    assert list(zip(f["cell"], f["feature_ref"])) == [("US5AAAAA", "US5BBBBB")]
    assert f["severity"].iloc[0] == "warning"
    assert "band 5 Harbour" in f["message"].iloc[0]
    assert same_shape(f.geometry.iloc[0], sq(0.005, w=0.005))


def test_band_coverage_table(tmp_path, rules):
    t = C.band_coverage(ctx_for(tmp_path, rules, _coverage_layers())).set_index("band")
    assert t.loc[5, "cells"] == 3 and t.loc[4, "cells"] == 1
    half = C.area_m2([sq(0.005, w=0.005)])[0] / 1e6
    assert t.loc[5, "overlap_km2"] == pytest.approx(half)
    assert t.loc[4, "overlap_km2"] == 0


# --------------------------------------------------------------------------- real data, broken on purpose

GPKG = ROOT / "output" / "enc.gpkg"
real_data = pytest.mark.skipif(not GPKG.exists(), reason="run `enc-qc fetch` and `enc-qc read` first")


def _real_cell_layers():
    """Group 1 + M_COVR layers of the real cell with the fewest depth areas (fast)."""
    dep = pyogrio.read_dataframe(GPKG, layer="DEPARE", read_geometry=False, columns=["cell"])
    counts = dep["cell"].value_counts()
    cell = counts[counts > 1].index[-1]
    names = {n for n, _ in pyogrio.list_layers(GPKG)}
    rules = C.Rules.from_yaml(RULES)
    return cell, {
        n: pyogrio.read_dataframe(GPKG, layer=n, where=f"cell = '{cell}'")
        for n in [*rules.group1, "M_COVR"]
        if n in names
    }


@real_data
def test_c6_reports_a_depth_area_removed_from_a_real_cell(tmp_path, rules):
    cell, layers = _real_cell_layers()
    assert C.check_c6_skin_of_earth(ctx_for(tmp_path / "clean", rules, layers)).empty

    removed = C.polygons_only(layers["DEPARE"]).iloc[[0]]
    layers["DEPARE"] = layers["DEPARE"].drop(index=removed.index)
    f = C.check_c6_skin_of_earth(ctx_for(tmp_path / "broken", rules, layers))

    assert len(f) and f.message.str.startswith("Gap").all() and set(f["cell"]) == {cell}
    assert C.area_m2(f.geometry).sum() == pytest.approx(C.area_m2(removed.geometry)[0], rel=1e-6)


@real_data
def test_c6_reports_a_duplicated_depth_area_in_a_real_cell(tmp_path, rules):
    _, layers = _real_cell_layers()
    dup = C.polygons_only(layers["DEPARE"]).iloc[[0]].assign(LNAM="DUPLICATE")
    layers["DEPARE"] = pd.concat([layers["DEPARE"], dup], ignore_index=True)
    f = C.check_c6_skin_of_earth(ctx_for(tmp_path, rules, layers))

    assert len(f) == 1 and "DUPLICATE" in f.message.iloc[0]
    assert C.area_m2(f.geometry)[0] == pytest.approx(C.area_m2(dup.geometry)[0], rel=1e-6)
