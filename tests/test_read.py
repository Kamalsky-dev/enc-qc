"""Tests for enc_qc.read. Unit tests use synthetic frames; the last ones use real cells if present."""

from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import pyogrio
import pytest
from shapely.geometry import Point, box

from enc_qc import read as R
from enc_qc.fetch import write_manifest


def _cell_layers(cell: str, x: float) -> dict[str, pd.DataFrame]:
    """What read_cell returns for a tiny fake cell: a mixed-geometry class and a DSID table."""
    lndare = gpd.GeoDataFrame(
        {
            "cell": [cell, cell],
            "band": [int(cell[2])] * 2,
            "LNAM": [f"{cell}A", f"{cell}B"],
            "LNAM_REFS": ["0226011E24FC0032,0226011E24FD0032", None],
        },
        geometry=[box(x, 0, x + 1, 1), Point(x + 0.5, 0.5)],  # area + point in one class
        crs="EPSG:4326",
    )
    dsid = pd.DataFrame({"cell": [cell], "band": [int(cell[2])], "DSID_EDTN": ["1"]})
    return {"LNDARE": lndare, "DSID": dsid}


# --------------------------------------------------------------------------- unit


def test_flatten_lists_turns_arrays_into_text():
    df = pd.DataFrame(
        {
            "LNAM_REFS": [np.array(["A1", "B2"]), None, np.array(["C3"])],
            "FFPT_RIND": [np.array([2, 2]), np.nan, np.array([1])],
            "OBJNAM": ["x", None, "z"],
        }
    )
    out = R.flatten_lists(df)
    values = lambda col: [None if pd.isna(v) else v for v in out[col]]  # noqa: E731
    assert values("LNAM_REFS") == ["A1,B2", None, "C3"]
    assert values("FFPT_RIND") == ["2,2", None, "1"]
    assert values("OBJNAM") == ["x", None, "z"]


def test_combine_stacks_classes_across_cells_in_cell_order():
    layers = R.combine({"US5BBBBB": _cell_layers("US5BBBBB", 10), "US4AAAAA": _cell_layers("US4AAAAA", 0)})
    assert list(layers) == ["DSID", "LNDARE"]
    lnd = layers["LNDARE"]
    assert isinstance(lnd, gpd.GeoDataFrame) and lnd.crs.to_epsg() == 4326
    assert lnd["cell"].tolist() == ["US4AAAAA", "US4AAAAA", "US5BBBBB", "US5BBBBB"]
    assert not isinstance(layers["DSID"], gpd.GeoDataFrame)


def test_write_gpkg_keeps_mixed_geometry_and_plain_tables(tmp_path):
    out = tmp_path / "out" / "enc.gpkg"
    R.write_gpkg(R.combine({"US4AAAAA": _cell_layers("US4AAAAA", 0)}), out)

    assert {name for name, _ in pyogrio.list_layers(out)} == {"LNDARE", "DSID"}
    lnd = pyogrio.read_dataframe(out, layer="LNDARE")
    assert sorted(lnd.geom_type) == ["Point", "Polygon"]
    assert lnd["LNAM_REFS"].iloc[0] == "0226011E24FC0032,0226011E24FD0032"
    dsid = pyogrio.read_dataframe(out, layer="DSID", read_geometry=False)
    assert dsid["cell"].tolist() == ["US4AAAAA"]
    assert not (out.parent / "enc.partial.gpkg").exists()


def test_write_gpkg_replaces_old_file_completely(tmp_path):
    out = tmp_path / "enc.gpkg"
    R.write_gpkg({"OLDLYR": _cell_layers("US4AAAAA", 0)["LNDARE"]}, out)
    R.write_gpkg({"DSID": _cell_layers("US4AAAAA", 0)["DSID"]}, out)
    assert [name for name, _ in pyogrio.list_layers(out)] == ["DSID"]


def _manifest(tmp_path, statuses: dict[str, str]):
    rows = {
        cell: {"cell": cell, "edition": 1, "update": 0, "status": status,
               "local_path": f"cells/{cell}/{cell}.000"}
        for cell, status in statuses.items()
    }
    write_manifest(tmp_path / "manifest.csv", rows)


def test_read_all_skips_cancelled_and_reports_failures(tmp_path, monkeypatch):
    _manifest(tmp_path, {"US4AAAAA": "active", "US3CXL00": "cancelled", "US5BROKE": "active"})

    def fake_read_cell(path, cell):
        if cell == "US5BROKE":
            raise RuntimeError("corrupt ISO 8211 record")
        return _cell_layers(cell, 0)

    monkeypatch.setattr(R, "read_cell", fake_read_cell)
    result = R.read_all(tmp_path, tmp_path / "enc.gpkg", workers=1)
    assert result.cells == ["US4AAAAA"]
    assert result.skipped == {"US3CXL00": "cancelled"}
    assert list(result.failed) == ["US5BROKE"]
    assert result.features == {"DSID": 1, "LNDARE": 2}
    assert "FAILED US5BROKE" in result.summary()


def test_read_all_without_manifest_explains_what_to_do(tmp_path):
    with pytest.raises(ValueError, match="enc-qc fetch"):
        R.read_all(tmp_path, tmp_path / "enc.gpkg")


# --------------------------------------------------------------------------- real data

DATA = Path(__file__).resolve().parents[1] / "data"


def _smallest_active_cell():
    from enc_qc.fetch import ACTIVE, read_manifest

    rows = [r for r in read_manifest(DATA / "manifest.csv").values() if r.get("status") == ACTIVE]
    if not rows:
        pytest.skip("no downloaded cells (run `enc-qc fetch`)")
    return min(rows, key=lambda r: (DATA / r["local_path"]).stat().st_size)


@pytest.mark.skipif(not (DATA / "manifest.csv").exists(), reason="no downloaded cells")
def test_read_real_cell():
    row = _smallest_active_cell()
    layers = R.read_cell(DATA / row["local_path"], row["cell"])

    assert {"DSID", "M_COVR"} <= set(layers)
    for name, df in layers.items():
        assert (df["cell"] == row["cell"]).all()
        assert (df["band"] == int(row["cell"][2])).all()
        # nothing GeoPackage cannot store
        for col in df.columns.drop("geometry", errors="ignore"):
            assert not df[col].map(lambda v: isinstance(v, (list, np.ndarray))).any(), (name, col)
    if "SOUNDG" in layers:
        snd = layers["SOUNDG"]
        assert "DEPTH" in snd and set(snd.geom_type) == {"Point"} and snd.has_z.all()
