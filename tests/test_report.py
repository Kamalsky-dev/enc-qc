"""report.py: findings.csv, summary.md and issue notes from a findings layer."""

from datetime import datetime, timezone
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
from shapely.geometry import Point, box

from enc_qc import checks as C
from enc_qc import report as R
from enc_qc.cli import main
from enc_qc.fetch import write_manifest
from enc_qc.read import write_gpkg

ROOT = Path(__file__).resolve().parents[1]
RULES = ROOT / "config" / "rules.yaml"
NOW = datetime(2026, 12, 8, 9, 30, tzinfo=timezone.utc)

FAIL_CELL, WARN_CELL, INFO_CELL, CLEAN_CELL, GONE_CELL = (
    "US4AAAAA", "US5BBBBB", "US5CCCCC", "US5DDDDD", "US5EEEEE"
)
READ_CELLS = [FAIL_CELL, WARN_CELL, INFO_CELL, CLEAN_CELL]
SQUARE = box(-82.70, 27.60, -82.69, 27.61)


def finding(check_id, severity, cell, obj, ref, message, geom):
    return dict(check_id=check_id, severity=severity, cell=cell, object_class=obj,
                feature_ref=ref, message=message, geometry=geom)


def findings_frame(rows) -> gpd.GeoDataFrame:
    if not rows:
        return C.empty_findings()
    return gpd.GeoDataFrame(rows, geometry="geometry", crs=C.WGS84)[C.FINDING_COLUMNS]


def setup_run(tmp_path, rows) -> tuple[Path, Path]:
    """A GeoPackage with DSID, M_COVR and the given findings, and a manifest next to it."""
    dsid = pd.DataFrame({
        "cell": READ_CELLS,
        "band": [int(c[2]) for c in READ_CELLS],
        "DSID_EDTN": ["3", "1", "1", "2"],
        "DSID_UPDN": ["1", "0", "4", "0"],
        "DSID_ISDT": ["20260601", "20260115", "20260301", "20251201"],
    })
    mcovr = gpd.GeoDataFrame(
        {"cell": READ_CELLS, "band": [int(c[2]) for c in READ_CELLS],
         "LNAM": [f"M{i}" for i in range(4)], "CATCOV": [1] * 4},
        geometry=[box(-82.8 + 0.1 * i, 27.5, -82.7 + 0.1 * i, 27.6) for i in range(4)],
        crs=C.WGS84,
    )
    gpkg = tmp_path / "enc.gpkg"
    write_gpkg({"DSID": dsid, "M_COVR": mcovr}, gpkg)
    C.write_findings(findings_frame(rows), gpkg)

    data_dir = tmp_path / "data"
    manifest = {c: {"cell": c, "title": f"Title {c[-1]}", "edition": "1", "update": "0",
                    "issue_date": "2026-01-01", "status": "active"} for c in READ_CELLS}
    manifest[GONE_CELL] = {"cell": GONE_CELL, "title": "Old chart", "edition": "7",
                           "update": "2", "issue_date": "2024-05-05", "status": "cancelled"}
    write_manifest(data_dir / "manifest.csv", manifest)
    return gpkg, data_dir


ROWS = [
    finding("C2", "error", FAIL_CELL, "DEPARE", "BOWTIE", "Self-intersection at ...", SQUARE),
    finding("C3", "error", FAIL_CELL, "DEPARE", "NOVAL", "DEPARE without DRVAL2.",
            Point(-82.6131, 27.6872)),
    finding("C2", "warning", WARN_CELL, "DEPARE", "SLIV", "Sliver of 2.00 m².", SQUARE),
    finding("C6", "warning", WARN_CELL, "DEPARE", None, "Gap of 40.00 m² in group 1.", SQUARE),
    finding("C5", "info", INFO_CELL, "SOUNDG", "S1", "Sounding 12.0 m is deeper than 10 m.",
            Point(-82.5, 27.55)),
    finding("C1", "warning", GONE_CELL, "DSID", GONE_CELL, f"{GONE_CELL} has been cancelled.",
            box(-82.9, 27.4, -82.8, 27.5)),
]


@pytest.fixture
def run(tmp_path):
    gpkg, data_dir = setup_run(tmp_path, ROWS)
    out = tmp_path / "output"
    return R.make_report(gpkg, data_dir, RULES, out, now=NOW), out


# --------------------------------------------------------------------------- positions


@pytest.mark.parametrize(
    "lon, lat, text",
    [
        (-82.6131, 27.6872, "27°41.232'N 082°36.786'W"),
        (151.2093, -33.8688, "33°52.128'S 151°12.558'E"),
        (10.99999999, 0.0, "00°00.000'N 011°00.000'E"),  # 59.9999 minutes rounds up a degree
        (np.nan, 27.0, "position unknown"),
    ],
)
def test_format_position(lon, lat, text):
    assert R.format_position(lon, lat) == text


def test_locate_points_polygons_and_missing_geometry():
    f = findings_frame([
        finding("C2", "error", FAIL_CELL, "DEPARE", "A", "m", Point(1.0, 2.0)),
        finding("C2", "error", FAIL_CELL, "DEPARE", "B", "m", box(0, 0, 2, 2)),
        finding("C2", "error", FAIL_CELL, "DEPARE", "C", "m", None),
    ])
    lon, lat = R.locate(f)
    assert (lon[0], lat[0]) == (1.0, 2.0)
    assert 0 < lon[1] < 2 and 0 < lat[1] < 2
    assert np.isnan(lon[2]) and np.isnan(lat[2])


# --------------------------------------------------------------------------- make_report


def test_report_result_per_cell(run):
    result, out = run
    assert not result.gate_passed
    assert result.counts == {"FAIL": 1, "WARN": 2, "PASS": 2}
    assert sorted(p.name for p in result.notes) == [
        f"{c}.md" for c in sorted([FAIL_CELL, WARN_CELL, GONE_CELL])
    ]
    assert "Release gate FAIL; cells: 1 FAIL, 2 WARN, 2 PASS" in result.text()


def test_csv_has_every_finding_with_a_position(run):
    _, out = run
    csv = pd.read_csv(out / "findings.csv")
    assert list(csv.columns) == C.FINDING_COLUMNS[:-1] + ["lon", "lat"]
    assert len(csv) == len(ROWS)
    assert csv[["lon", "lat"]].notna().all().all()
    noval = csv.set_index("feature_ref").loc["NOVAL"]
    assert (noval.lon, noval.lat) == (-82.6131, 27.6872)


def test_summary(run):
    _, out = run
    text = (out / "summary.md").read_text(encoding="utf-8")
    assert "**Release gate: FAIL**: 2 errors, 3 warnings, 1 info" in text
    assert "Result per cell: 1 FAIL, 2 WARN, 2 PASS" in text
    assert f"Cells: 5, of which 4 checked (1 not read: {GONE_CELL} cancelled)" in text
    assert f"[{FAIL_CELL}](issues/{FAIL_CELL}.md)" in text
    assert f"[{CLEAN_CELL}]" not in text  # PASS cells get no note
    assert "| C2 | Geometry validity | 1 | 1 | 0 |" in text
    assert "## Coverage per usage band" in text
    assert "Not for navigation" in text
    # FAIL cells first, then WARN, then PASS
    rows = [line for line in text.splitlines() if line.startswith("| [US") or line.startswith("| US")]
    results = [line.split("|")[6].strip() for line in rows]
    assert results == ["**FAIL**", "**WARN**", "**WARN**", "**PASS**", "**PASS**"]


def test_issue_note_for_a_failing_cell(run):
    _, out = run
    note = (out / "issues" / f"{FAIL_CELL}.md").read_text(encoding="utf-8")
    assert note.startswith(f"# QC issue note: {FAIL_CELL}")
    assert f"| Cell | {FAIL_CELL} — Title A |" in note
    assert "| Usage band | 4 (Approach) |" in note
    assert "| Edition / update | 3 / 1 (issued 2026-06-01) |" in note  # from DSID, not manifest
    assert "| Checked | 2026-12-08 09:30 UTC" in note
    assert "**FAIL**: 2 errors, 0 warnings, 0 info" in note
    assert "### 1. C2 Geometry validity (error)" in note
    assert "- Object: DEPARE, LNAM BOWTIE" in note
    assert "- Position: 27°41.232'N 082°36.786'W" in note
    assert note.rstrip().endswith(f"Generated by enc-qc {R.__version__}.")


def test_issue_note_without_feature_ref_and_for_a_cancelled_cell(run):
    _, out = run
    warn = (out / "issues" / f"{WARN_CELL}.md").read_text(encoding="utf-8")
    assert "- Object: DEPARE\n" in warn  # the gap has no LNAM
    assert "nan" not in warn
    gone = (out / "issues" / f"{GONE_CELL}.md").read_text(encoding="utf-8")
    assert "| Edition / update | 7 / 2 (issued 2024-05-05; from the catalog, cell not read) |" in gone
    assert "- Object: DSID\n" in gone
    assert "**WARN**: 0 errors, 1 warning, 0 info" in gone


def test_info_only_cell_passes_without_a_note(run):
    _, out = run
    assert not (out / "issues" / f"{INFO_CELL}.md").exists()


def test_long_note_is_cut_after_max_listed(tmp_path):
    rows = [finding("C2", "warning", WARN_CELL, "DEPARE", f"S{i}", "Sliver.", SQUARE)
            for i in range(R.MAX_LISTED + 5)]
    rows.append(finding("C5", "info", WARN_CELL, "SOUNDG", "S", "Deeper.", Point(-82.5, 27.55)))
    gpkg, data_dir = setup_run(tmp_path, rows)
    R.make_report(gpkg, data_dir, RULES, tmp_path / "out", now=NOW)
    note = (tmp_path / "out" / "issues" / f"{WARN_CELL}.md").read_text(encoding="utf-8")
    assert note.count("\n### ") == R.MAX_LISTED
    assert "…and 5 more; see findings.csv." in note
    assert "## For information" in note
    assert '- C5 Soundings vs depth areas: 1 findings, e.g. "Deeper."' in note


def test_stale_notes_are_removed(tmp_path):
    gpkg, data_dir = setup_run(tmp_path, [])
    issues = tmp_path / "out" / "issues"
    issues.mkdir(parents=True)
    (issues / f"{CLEAN_CELL}.md").write_text("old", encoding="utf-8")
    result = R.make_report(gpkg, data_dir, RULES, tmp_path / "out", now=NOW)
    assert result.gate_passed
    assert result.notes == []
    assert not list(issues.glob("*.md"))
    text = (tmp_path / "out" / "summary.md").read_text(encoding="utf-8")
    assert "**Release gate: PASS**: 0 errors, 0 warnings, 0 info" in text
    assert len(pd.read_csv(tmp_path / "out" / "findings.csv")) == 0


def test_missing_findings_layer(tmp_path):
    gpkg = tmp_path / "enc.gpkg"
    write_gpkg({"DSID": pd.DataFrame({"cell": [FAIL_CELL], "DSID_EDTN": ["1"],
                                      "DSID_UPDN": ["0"]})}, gpkg)
    with pytest.raises(ValueError, match="enc-qc check"):
        R.make_report(gpkg, tmp_path, RULES, tmp_path / "out")


# --------------------------------------------------------------------------- CLI


def test_cli_report(tmp_path, capsys):
    gpkg, data_dir = setup_run(tmp_path, ROWS)
    args = ["report", "--gpkg", str(gpkg), "--data-dir", str(data_dir), "--rules", str(RULES),
            "--out-dir", str(tmp_path / "out")]
    assert main(args) == 0  # a failed gate is reported by `check`, not by `report`
    assert "Release gate FAIL" in capsys.readouterr().out
    assert (tmp_path / "out" / "summary.md").exists()


def test_cli_report_before_check(tmp_path, capsys):
    args = ["report", "--gpkg", str(tmp_path / "enc.gpkg"), "--out-dir", str(tmp_path / "out")]
    assert main(args) == 2
    assert "enc-qc check" in capsys.readouterr().err


# --------------------------------------------------------------------------- real data


def _has_real_findings() -> bool:
    gpkg = ROOT / "output" / "enc.gpkg"
    if not gpkg.exists() or not (ROOT / "data" / "manifest.csv").exists():
        return False
    import pyogrio

    return C.FINDINGS_LAYER in {n for n, _ in pyogrio.list_layers(gpkg)}


@pytest.mark.skipif(not _has_real_findings(), reason="run fetch, read and check first")
def test_real_data_report(tmp_path):
    result = R.make_report(ROOT / "output" / "enc.gpkg", ROOT / "data", RULES, tmp_path, now=NOW)
    findings = R.load_findings(ROOT / "output" / "enc.gpkg")
    assert result.gate_passed == C.release_gate_passed(findings)
    flagged = set(findings.loc[findings.severity != "info", "cell"])
    assert {p.stem for p in result.notes} == flagged
    csv = pd.read_csv(tmp_path / "findings.csv")
    assert len(csv) == len(findings)
    assert csv[["lon", "lat"]].notna().all().all()
