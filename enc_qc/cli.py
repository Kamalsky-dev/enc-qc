"""Command-line entry point: enc-qc fetch | check | report | export-web | doctor."""

from __future__ import annotations

import argparse
import sys


def doctor() -> int:
    """Check that GDAL has the drivers this project needs."""
    from osgeo import gdal

    import geopandas
    import pyogrio
    import shapely

    print(f"GDAL      {gdal.__version__}")
    print(f"pyogrio   {pyogrio.__version__} (GDAL {pyogrio.__gdal_version_string__})")
    print(f"geopandas {geopandas.__version__}")
    print(f"shapely   {shapely.__version__}")

    required = {"S57": "S-57 ENC (vector, core)", "S102": "S-102 bathymetry (raster, optional step)"}
    ok = True
    for name, label in required.items():
        found = gdal.GetDriverByName(name) is not None
        print(f"{'OK ' if found else 'MISSING'} {name:5} {label}")
        ok &= found or name == "S102"
    return 0 if ok else 1


def _not_yet(name: str) -> int:
    print(f"enc-qc {name}: not implemented yet", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="enc-qc", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("fetch", help="parse the NOAA catalog and download changed cells")
    sub.add_parser("check", help="run QC checks; exit 1 if any finding is an error")
    sub.add_parser("report", help="write findings to GPKG, CSV and Markdown")
    sub.add_parser("export-web", help="write small GeoJSON/JSON files for the dashboard")
    sub.add_parser("doctor", help="check the GDAL install and drivers")

    args = parser.parse_args(argv)
    if args.command == "doctor":
        return doctor()
    return _not_yet(args.command)


if __name__ == "__main__":
    sys.exit(main())
