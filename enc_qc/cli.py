"""Command-line entry point: enc-qc fetch | fetch-s102 | read | check | report | export-web | doctor."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path


def cmd_fetch(args: argparse.Namespace) -> int:
    from enc_qc.fetch import AreaConfig, fetch

    cfg = AreaConfig.from_yaml(args.config)
    try:
        result = fetch(cfg, args.data_dir, dry_run=args.dry_run)
    except ValueError as exc:
        print(f"enc-qc fetch: {exc}", file=sys.stderr)
        return 1
    print(result.summary())
    return 1 if result.failed else 0


def cmd_fetch_s102(args: argparse.Namespace) -> int:
    """Optional step: download the NOAA S-102 tiles named after the cells (for check C8)."""
    from enc_qc.fetch import AreaConfig
    from enc_qc.s102 import fetch_s102

    prefix = args.prefix or AreaConfig.from_yaml(args.config).s102_prefix
    if not prefix:
        print(f"enc-qc fetch-s102: set s102_prefix in {args.config} or pass --prefix",
              file=sys.stderr)
        return 2
    try:
        result = fetch_s102(prefix, args.data_dir, dry_run=args.dry_run)
    except (ValueError, OSError) as exc:
        print(f"enc-qc fetch-s102: {exc}", file=sys.stderr)
        return 1
    print(result.summary())
    return 1 if result.failed else 0


def cmd_check(args: argparse.Namespace) -> int:
    """Run the checks, store the findings layer, and apply the release gate."""
    from enc_qc import checks

    try:
        rules = checks.Rules.from_yaml(args.rules)
        ctx = checks.Context(args.gpkg, rules, args.data_dir)
        findings = checks.run_checks(ctx, only=args.only)
        checks.write_findings(findings, args.gpkg)
        checks.write_tables(ctx.tables, args.gpkg)
    except (ValueError, KeyError) as exc:
        print(f"enc-qc check: {exc}", file=sys.stderr)
        return 2
    print(checks.summary(findings, args.only))
    if not args.only or "C7" in args.only:
        table = checks.band_coverage(ctx)
        if len(table):
            print("\nCoverage per usage band:")
            print(table.to_string(index=False, float_format=lambda v: f"{v:,.1f}"))
    print(f"\n{len(findings)} findings written to {args.gpkg} (layer '{checks.FINDINGS_LAYER}')")
    return 0 if checks.release_gate_passed(findings) else 1


def cmd_report(args: argparse.Namespace) -> int:
    """Write findings.csv, summary.md and issue notes. Exit 0 even if the gate failed."""
    from enc_qc.report import make_report

    try:
        result = make_report(args.gpkg, args.data_dir, args.rules, args.out_dir)
    except (ValueError, KeyError) as exc:
        print(f"enc-qc report: {exc}", file=sys.stderr)
        return 2
    print(result.text())
    return 0


def cmd_read(args: argparse.Namespace) -> int:
    from enc_qc.read import read_all

    try:
        result = read_all(args.data_dir, args.out, workers=args.workers)
    except (ValueError, PermissionError) as exc:
        print(f"enc-qc read: {exc}", file=sys.stderr)
        return 1
    print(result.summary())
    return 1 if result.failed else 0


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


def cmd_export_web(args: argparse.Namespace) -> int:
    """Write site/data/ for the dashboard."""
    from enc_qc.web_export import export_web

    try:
        result = export_web(args.gpkg, args.data_dir, args.rules, args.site_dir,
                            area_path=args.config)
    except (ValueError, KeyError) as exc:
        print(f"enc-qc export-web: {exc}", file=sys.stderr)
        return 2
    print(result.text())
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="enc-qc", description=__doc__)
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    p_fetch = sub.add_parser("fetch", help="parse the NOAA catalog and download changed cells")
    p_fetch.add_argument("--config", type=Path, default=Path("config/area.yaml"))
    p_fetch.add_argument("--data-dir", type=Path, default=Path("data"))
    p_fetch.add_argument("--dry-run", action="store_true", help="list changes, download nothing")

    p_s102 = sub.add_parser(
        "fetch-s102", help="optional: download NOAA S-102 bathymetry tiles for check C8"
    )
    p_s102.add_argument("--config", type=Path, default=Path("config/area.yaml"))
    p_s102.add_argument("--data-dir", type=Path, default=Path("data"))
    p_s102.add_argument("--prefix", help="S-102 bucket folder; default: s102_prefix in --config")
    p_s102.add_argument("--dry-run", action="store_true", help="list tiles, download nothing")

    p_read = sub.add_parser("read", help="read the active cells into output/enc.gpkg")
    p_read.add_argument("--data-dir", type=Path, default=Path("data"))
    p_read.add_argument("--out", type=Path, default=Path("output/enc.gpkg"))
    p_read.add_argument("--workers", type=int, default=None, help="parallel processes")

    p_check = sub.add_parser("check", help="run QC checks; exit 1 if any finding is an error")
    p_check.add_argument("--gpkg", type=Path, default=Path("output/enc.gpkg"))
    p_check.add_argument("--data-dir", type=Path, default=Path("data"))
    p_check.add_argument("--rules", type=Path, default=Path("config/rules.yaml"))
    p_check.add_argument("--only", nargs="+", metavar="CHECK", help="e.g. --only C1 C4")
    p_report = sub.add_parser("report", help="findings.csv, summary.md and issue notes per cell")
    p_report.add_argument("--gpkg", type=Path, default=Path("output/enc.gpkg"))
    p_report.add_argument("--data-dir", type=Path, default=Path("data"))
    p_report.add_argument("--rules", type=Path, default=Path("config/rules.yaml"))
    p_report.add_argument("--out-dir", type=Path, default=Path("output"))
    p_web = sub.add_parser("export-web", help="site/data/: small JSON/GeoJSON for the dashboard")
    p_web.add_argument("--gpkg", type=Path, default=Path("output/enc.gpkg"))
    p_web.add_argument("--data-dir", type=Path, default=Path("data"))
    p_web.add_argument("--rules", type=Path, default=Path("config/rules.yaml"))
    p_web.add_argument("--config", type=Path, default=Path("config/area.yaml"),
                       help="area config, for the dashboard title")
    p_web.add_argument("--site-dir", type=Path, default=Path("site"))
    sub.add_parser("doctor", help="check the GDAL install and drivers")

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)-7s %(message)s",
    )
    for noisy in ("pyogrio", "rasterio"):
        logging.getLogger(noisy).setLevel(logging.DEBUG if args.verbose else logging.WARNING)
    if args.command == "doctor":
        return doctor()
    if args.command == "fetch":
        return cmd_fetch(args)
    if args.command == "fetch-s102":
        return cmd_fetch_s102(args)
    if args.command == "read":
        return cmd_read(args)
    if args.command == "check":
        return cmd_check(args)
    if args.command == "report":
        return cmd_report(args)
    if args.command == "export-web":
        return cmd_export_web(args)
    parser.error(f"unknown command {args.command}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
