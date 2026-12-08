# enc-qc

Automated quality checks for IHO S-57 electronic navigational charts (ENCs), using free NOAA data.

> **Not for navigation.** Chart data: NOAA. This is a learning project, not an S-58 validator.

**Live dashboard:** <https://kamalsky-dev.github.io/enc-qc/> (Tampa Bay, refreshed every Monday)

## What it does

1. **Fetch:** parse NOAA's ENC Product Catalog and download only the cells that changed.
2. **Read:** load cells with GDAL/OGR into GeoPandas, with update files applied.
3. **Check:** geometry validity, mandatory attributes, depth-range logic, soundings vs depth areas, skin-of-the-earth gaps and overlaps, coverage per usage band.
4. **Report:** pass/fail per cell, a findings CSV and an issue note per cell for the producer;
   the release gate fails on any `error`.
5. **Publish:** a static dashboard on GitHub Pages, refreshed by a weekly GitHub Actions run,
   and a QGIS project for a closer look.

## Setup (Windows, macOS, Linux)

Requires [Miniforge](https://github.com/conda-forge/miniforge) (conda-forge GDAL includes the S-57 driver).

```bash
conda env create -f environment.yml
conda activate enc-qc
pip install -e . --no-deps
enc-qc doctor        # checks GDAL and the S57 / S102 drivers
pytest
```

## Usage

```bash
enc-qc fetch --dry-run   # list what would be downloaded
enc-qc fetch             # download new or changed cells into data/cells/<CELL>/
enc-qc read              # all active cells -> output/enc.gpkg, one layer per object class
enc-qc check             # QC checks -> `findings` layer; exit 1 if any error (release gate)
enc-qc report            # output/summary.md, output/findings.csv, output/issues/<CELL>.md
enc-qc export-web        # site/data/: small JSON/GeoJSON files for the dashboard
```

`config/area.yaml` picks the cells: a NOAA catalog (state, Coast Guard district or region) plus
optional title, usage-band and bounding-box filters. The default is the 33 Tampa Bay cells in the
Florida catalog. Re-runs only download cells whose edition or update changed, and
`data/manifest.csv` records each cell's edition, update, dates, sha256 and status. Cells that the
producer has cancelled (an update setting the DSID edition to 0) are marked `cancelled`.

`enc-qc read` opens every active cell with its updates applied and writes `output/enc.gpkg`:
one layer per S-57 object class (`DEPARE`, `SOUNDG`, `M_COVR`, ...) with `cell` and `band`
columns, soundings split into 3D points with a `DEPTH` column, and list attributes stored as
text. Coordinates are WGS 84 lon/lat. Object classes that mix areas, lines and points (e.g.
`LNDARE`) keep them in one layer; QGIS shows them as one sublayer per geometry type.

`enc-qc check` runs the checks below and writes every finding (check, severity, cell, object
class, the feature's LNAM, message, location) to a `findings` layer in `output/enc.gpkg`.
Severities and tolerances live in `config/rules.yaml`. Exit codes: 0 = release gate passed,
1 = at least one `error` finding, 2 = could not run.

| ID | Check | Default severity |
|---|---|---|
| C1 | Cell is up to date: each cell's own DSID edition/update vs the catalog; cancelled or unreadable cells | warning (unreadable: error) |
| C2 | Geometry validity: invalid (with location), empty, sliver polygons below 10 m² | error (slivers: warning) |
| C3 | Mandatory attributes present (`DEPARE` → `DRVAL1`, `DRVAL2`; `DRGARE` → `DRVAL1`; `M_COVR` → `CATCOV`) | error |
| C4 | Attribute logic: `DRVAL1 <= DRVAL2` on `DEPARE` and `DRGARE` | error |
| C5 | Soundings vs depth areas: each sounding against the range of the `DEPARE`/`DRGARE` it lies in, same cell only, ±0.1 m | shallower than `DRVAL1`: warning; deeper than `DRVAL2`: info |
| C6 | Skin of the earth: Group 1 areas must cover each cell's `M_COVR` (`CATCOV = 1`) with no gaps and no overlaps | error |
| C7 | Coverage per usage band: cells in the same band must not overlap; also prints covered/overlapping km² per band | warning |

Invalid polygons are repaired (`make_valid`) before the spatial checks C5–C7, so one bad
feature cannot crash them; C2 still reports it.

`enc-qc report` turns the findings into files a reviewer can read:

- `output/summary.md`: release gate, findings per check, one row per cell with its edition,
  issue date and result (FAIL = any error, WARN = warnings only, PASS), coverage per band.
- `output/findings.csv`: every finding with a lon/lat position, for a spreadsheet or GIS.
- `output/issues/<CELL>.md`: a note per FAIL or WARN cell, written for the producer: the cell's
  edition and update, then each error and warning with its object class, LNAM, position
  (e.g. `27°54.000'N 082°33.808'W`) and message. Info findings are counted, not listed.

**Tampa Bay, Dec 2026:** release gate passes. C1 flags the cancelled cell `US3GC07M`, C2 finds
9 sliver polygons (2–10 m²), and C5 finds 502 soundings deeper than their depth area's `DRVAL2`
(holes without their own contour) but none shallower than `DRVAL1`. The report has 6 WARN
cells and 27 PASS cells. 7 of the 9 slivers lie exactly on a cell limit (e.g. 082°30.000'W),
and the same sliver appears in the band 4 and band 5 cell that share that limit: they look like
leftovers of cutting the source data into cells, not drawing errors. The skin of the earth (C6)
and same-band coverage (C7) are exact, even with zero tolerance. Since NOAA's released data is
clean there, the tests plant each kind of error, including tests that take a real cell and
remove or duplicate a depth area.

## View in QGIS

`qgis/load_results.py` loads `output/enc.gpkg` into QGIS (tested with 3.44 LTR):

- One group per usage band, the most detailed band on top, as an ECDIS shows the best-scale cell.
- Simplified chart styling: depth areas shaded by `DRVAL1`, land, coastline, cell limits, and
  soundings at 1:30,000 and larger.
- The findings on top, coloured by severity. Area findings also get a marker, so a 5 m² sliver
  stays visible at any scale. Identify or map tips show each finding's check, cell, LNAM and message.
- Layers open read-only, so the GeoPackage stays as the pipeline wrote it.

There are two ways to run it:

- **In QGIS:** Plugins → Python Console → Show Editor, open `qgis/load_results.py`, press Run.
  Running it again replaces the `enc-qc` group.
- **Without opening QGIS:** run it with QGIS's own Python. It writes `output/enc_qc.qgz`
  (double-click to open, with a print layout) and `output/enc_qc_map.png`.

```powershell
& "C:\Program Files\QGIS 3.44.16\bin\python-qgis-ltr.bat" qgis/load_results.py --title "ENC QC findings, Tampa Bay"
```

![Tampa Bay ENC QC map: depth areas by usage band, cell limits and findings by severity](docs/tampa_bay_qc_map.png)

## Dashboard

Live at <https://kamalsky-dev.github.io/enc-qc/>.

`site/` is a static page for GitHub Pages: `index.html`, `app.js` and `style.css`, with Leaflet
from a CDN and an OpenStreetMap basemap. It reads the files `enc-qc export-web` writes to
`site/data/` (about 200 KB for Tampa Bay):

- `summary.json`: run time, release gate, counts, one row per cell, cells updated since the
  previous run, coverage per band.
- `coverage.geojson`: each cell's simplified coverage, with its result.
- `findings.geojson`: one point per finding.
- `history.json`: one entry per run, for the trend. A re-run on the same day replaces that day.

The page shows the release gate, cells checked, results per cell, what changed since the last
run (and which cells were issued in the 30 days before it), and the findings per run as three
small charts, one per severity, each with its own scale. Below one filter row (usage band and
severity) come the map of cells and findings, findings per check, and the cell, finding and
coverage tables. Clicking a row finds it on the map. Every chart has a table view. Light and
dark modes follow the system setting (`?theme=dark` forces one).

To try it locally:

```bash
enc-qc export-web
python -m http.server -d site 8000    # then open http://localhost:8000
```

### Weekly run

`.github/workflows/weekly.yml` runs every Monday at 06:00 UTC, on demand, and on pushes that
change the code, config or site. It installs the environment with micromamba and runs `doctor`,
`fetch`, `read`, `check`, `report` and `export-web`, then deploys `site/` to GitHub Pages. Before
it exports, it downloads the live site's `summary.json` and `history.json`, so the trend and the
"updated since last run" list carry on from run to run without committing data to the repo. The
downloaded cells are cached between runs, so `fetch` only downloads what changed. A failed
release gate does not fail the run: it is a result to publish. The report files are attached to
each run as an artifact, and `summary.md` is shown as the job summary. `tests.yml` runs pytest on
every push.

One-time setup on GitHub: Settings → Pages → Source: **GitHub Actions**. GitHub pauses scheduled
workflows after 60 days without repository activity; re-enable it from the Actions tab.

## Layout

```
config/area.yaml       which cells to fetch
config/rules.yaml      mandatory attributes, tolerances, severities
enc_qc/                fetch, read, checks, report, web_export, cli
qgis/load_results.py   QGIS project and map from the results
site/                  the dashboard (data/ is written by export-web)
.github/workflows/     weekly QC run + Pages deploy, tests
docs/                  images for this README
tests/                 pytest
```

## Status

- [x] Environment and project skeleton
- [x] Fetch (catalog, download, manifest)
- [x] Read (S-57 to GeoPackage)
- [x] Checks C1–C4 (up to date, geometry, mandatory attributes, depth-range logic) + release gate
- [x] Checks C5–C7 (soundings vs depth areas, skin of the earth, coverage per band)
- [x] Report (summary, CSV, issue note per cell)
- [x] QGIS loader (styled project and map image)
- [x] Tests on synthetic error cases
- [x] Dashboard + weekly automation ([live](https://kamalsky-dev.github.io/enc-qc/))
- [ ] *(optional)* S-102 cross-check

## Limitations

- Implements a handful of S-58-style checks, not the full standard.
- Tested on NOAA data only.
- Not for navigation. See NOAA's terms of use on the [Chart Downloader page](https://charts.noaa.gov/ENCs/ENCs.shtml).
