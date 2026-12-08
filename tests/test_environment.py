"""Environment checks: the package imports and GDAL has the drivers we rely on."""

import os

import pytest

from enc_qc.cli import main


def test_s57_options_set_on_import():
    import enc_qc  # noqa: F401

    assert "UPDATES=APPLY" in os.environ["OGR_S57_OPTIONS"]


def test_gdal_has_s57_driver():
    from osgeo import gdal

    assert gdal.GetDriverByName("S57") is not None


def test_gdal_has_s102_driver():
    from osgeo import gdal

    if gdal.GetDriverByName("S102") is None:
        pytest.skip("S-102 driver not available (optional step)")


def test_cli_doctor_passes():
    assert main(["doctor"]) == 0
