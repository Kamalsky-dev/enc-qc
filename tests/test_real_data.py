"""Smoke tests on real NOAA cells. Skipped until `enc-qc fetch` has downloaded data."""

from pathlib import Path

import pytest

import enc_qc  # noqa: F401  (sets OGR_S57_OPTIONS)
from enc_qc.fetch import ACTIVE, read_dsid, read_manifest

DATA = Path(__file__).resolve().parents[1] / "data"
MANIFEST = DATA / "manifest.csv"

pytestmark = pytest.mark.skipif(
    not MANIFEST.exists(), reason="no downloaded cells (run `enc-qc fetch`)"
)


def _active_rows():
    return [r for r in read_manifest(MANIFEST).values() if r.get("status") == ACTIVE]


def test_active_cells_match_catalog_edition_and_update():
    rows = _active_rows()
    assert rows, "manifest has no active cells"
    mismatched = [
        (r["cell"], read_dsid(DATA / r["local_path"]), (int(r["edition"]), int(r["update"])))
        for r in rows
        if read_dsid(DATA / r["local_path"]) != (int(r["edition"]), int(r["update"]))
    ]
    assert not mismatched


def test_gdal_reads_object_classes_not_generic_layers():
    # Without GDAL's S-57 tables (GDAL_DATA unset) cells open as generic Point/Line/Area layers.
    import pyogrio

    layers = {name for name, _ in pyogrio.list_layers(DATA / _active_rows()[0]["local_path"])}
    assert {"DSID", "M_COVR"} <= layers
    assert "Area" not in layers
