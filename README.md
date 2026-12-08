# enc-qc

Automated quality checks for IHO S-57 electronic navigational charts (ENCs), using free NOAA data.

> **Not for navigation.** Chart data: NOAA. This is a learning project, not an S-58 validator.

## What it does (planned)

1. **Fetch:** parse NOAA's ENC Product Catalog and download only the cells that changed.
2. **Read:** load cells with GDAL/OGR into GeoPandas, with update files applied.
3. **Check:** geometry validity, mandatory attributes, depth-range logic, soundings vs depth areas, skin-of-the-earth gaps and overlaps, coverage per usage band.
4. **Report:** pass/fail per cell; the release gate fails on any `error`.
5. **Publish:** static dashboard on GitHub Pages, refreshed by a weekly GitHub Actions run.

## Setup (Windows, macOS, Linux)

Requires [Miniforge](https://github.com/conda-forge/miniforge) (conda-forge GDAL includes the S-57 driver).

```bash
conda env create -f environment.yml
conda activate enc-qc
pip install -e . --no-deps
enc-qc doctor        # checks GDAL and the S57 / S102 drivers
pytest
```

## Layout

```
config/rules.yaml   mandatory attributes, tolerances, severities
enc_qc/             fetch, read, checks, report, web_export, cli
tests/              pytest
```

## Status

- [x] Environment and project skeleton
- [ ] Fetch (catalog, download, manifest)
- [ ] Read (S-57 to GeoPackage)
- [ ] Checks C1–C7
- [ ] Report
- [ ] Tests on synthetic error cases
- [ ] Dashboard + weekly automation
- [ ] *(optional)* S-102 cross-check

## Limitations

- Implements a handful of S-58-style checks, not the full standard.
- Tested on NOAA data only.
- Not for navigation. See NOAA's terms of use on the [Chart Downloader page](https://charts.noaa.gov/ENCs/ENCs.shtml).
