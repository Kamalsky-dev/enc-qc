"""web_export.py: the dashboard's data files, history and changes between runs."""

import json
from datetime import timedelta
from pathlib import Path

import numpy as np
import pytest
from test_report import (
    CLEAN_CELL,
    FAIL_CELL,
    GONE_CELL,
    NOW,
    READ_CELLS,
    ROWS,
    RULES,
    WARN_CELL,
    setup_run,
)

from enc_qc import web_export as W
from enc_qc.cli import main

ROOT = Path(__file__).resolve().parents[1]
REPO = "https://github.com/example/enc-qc"


def load(site: Path, name: str):
    return json.loads((site / "data" / name).read_text(encoding="utf-8"))


@pytest.fixture
def run(tmp_path):
    gpkg, data_dir = setup_run(tmp_path, ROWS)
    site = tmp_path / "site"

    def export(now=NOW):
        return W.export_web(gpkg, data_dir, RULES, site, area_path=None, repository=REPO, now=now)

    return export, site


# --------------------------------------------------------------------------- one run


def test_summary(run):
    export, site = run
    result = export()
    assert set(result.sizes) == set(W.FILES)
    s = load(site, "summary.json")
    assert s["generated"] == "2026-12-08T09:30:00Z"
    assert s["previous_run"] is None and s["updates"] == []
    assert s["repository"] == REPO
    assert s["gate"] == "FAIL"
    assert s["counts"] == {"error": 2, "warning": 3, "info": 1}
    assert s["cells"] == {"total": 5, "checked": 4, "FAIL": 1, "WARN": 2, "PASS": 2}
    assert s["checks"]["C6"] == "Skin of the earth"
    rows = {r["cell"]: r for r in s["cell_rows"]}
    fail = rows[FAIL_CELL]
    assert (fail["edition"], fail["update"], fail["issue_date"]) == (3, 1, "2026-06-01")
    assert (fail["result"], fail["error"], fail["read"]) == ("FAIL", 2, True)
    assert rows[WARN_CELL]["checks"] == "C2 1 warning, C6 1 warning"
    assert rows[GONE_CELL]["read"] is False and rows[GONE_CELL]["status"] == "cancelled"
    assert rows[CLEAN_CELL]["result"] == "PASS" and rows[CLEAN_CELL]["checks"] is None
    assert [b["band"] for b in s["bands"]] == [4, 5]
    assert "first run" in result.text()


def test_coverage_has_one_feature_per_cell(run):
    export, site = run
    export()
    features = {f["properties"]["cell"]: f for f in load(site, "coverage.geojson")["features"]}
    assert set(features) == set(READ_CELLS) | {GONE_CELL}
    assert features[FAIL_CELL]["properties"]["result"] == "FAIL"
    assert features[FAIL_CELL]["geometry"]["type"] == "Polygon"
    assert features[GONE_CELL]["geometry"] is None  # no catalog, no M_COVR, no cell file
    ring = features[FAIL_CELL]["geometry"]["coordinates"][0]
    assert all(len(str(v).split(".")[-1]) <= W.DECIMALS for xy in ring for v in xy)


def test_findings_are_points_with_positions(run):
    export, site = run
    export()
    features = load(site, "findings.geojson")["features"]
    assert len(features) == len(ROWS)
    by_ref = {f["properties"]["feature_ref"]: f for f in features}
    noval = by_ref["NOVAL"]
    assert noval["geometry"] == {"type": "Point", "coordinates": [-82.6131, 27.6872]}
    assert noval["properties"]["position"] == "27°41.232'N 082°36.786'W"
    assert noval["properties"]["band"] == 4
    assert None in by_ref  # the C6 gap has no feature reference
    assert all(f["geometry"]["type"] == "Point" for f in features)


# --------------------------------------------------------------------------- across runs


def test_history_appends_weekly_and_replaces_same_day(run):
    export, site = run
    export()
    export(NOW + timedelta(hours=3))  # manual re-run, same day
    assert [h["run"] for h in load(site, "history.json")] == ["2026-12-08T12:30:00Z"]
    result = export(NOW + timedelta(days=7))
    history = load(site, "history.json")
    assert [h["run"][:10] for h in history] == ["2026-12-08", "2026-12-15"]
    assert history[-1] == {"run": "2026-12-15T09:30:00Z", "gate": "FAIL", "error": 2,
                           "warning": 3, "info": 1, "cells_checked": 4, "fail": 1, "warn": 2,
                           "pass": 2, "updated": 0}
    assert load(site, "summary.json")["previous_run"] == "2026-12-08T12:30:00Z"
    assert "0 cells updated since 2026-12-08" in result.text()


def test_corrupt_previous_files_are_ignored(run):
    export, site = run
    (site / "data").mkdir(parents=True)
    (site / "data" / "history.json").write_text("{not json", encoding="utf-8")
    (site / "data" / "summary.json").write_text("[]", encoding="utf-8")
    export()
    assert len(load(site, "history.json")) == 1
    assert load(site, "summary.json")["previous_run"] is None


def test_history_is_capped():
    history = [{"run": f"2020-01-{d:02d}T00:00:00Z"} for d in range(1, 29)] * 6
    out = W.append_history(history, {"run": "2026-12-08T00:00:00Z"})
    assert len(out) == W.HISTORY_MAX and out[-1]["run"] == "2026-12-08T00:00:00Z"


def row(cell, edition, update, status="active"):
    return {"cell": cell, "edition": edition, "update": update, "status": status}


def test_changes_since_previous_run():
    before = [row("US5A", 3, 1), row("US5B", 2, 0), row("US5C", 7, 2), row("US5D", 1, 0)]
    now = [row("US5A", 3, 2), row("US5B", 3, 0), row("US5C", 7, 2, "cancelled"),
           row("US5E", 1, 0)]
    assert W.changes_since(before, now) == [
        {"cell": "US5A", "change": "new update", "from": "3.1", "to": "3.2"},
        {"cell": "US5B", "change": "new edition", "from": "2.0", "to": "3.0"},
        {"cell": "US5C", "change": "cancelled", "from": "7.2", "to": "7.2"},
        {"cell": "US5D", "change": "removed", "from": "1.0", "to": None},
        {"cell": "US5E", "change": "new cell", "from": None, "to": "1.0"},
    ]
    assert W.changes_since(None, now) == []
    assert W.changes_since(now, now) == []


def test_clean():
    assert W.clean(np.int64(3)) == 3 and type(W.clean(np.int64(3))) is int
    assert W.clean(float("nan")) is None and W.clean("") is None
    assert W.as_int("27") == 27 and W.as_int(None) is None and W.as_int("x") is None


def test_repository_from_env(monkeypatch):
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    assert W.repository_from_env() is None
    monkeypatch.setenv("GITHUB_REPOSITORY", "someone/enc-qc")
    assert W.repository_from_env() == "https://github.com/someone/enc-qc"


# --------------------------------------------------------------------------- CLI


def test_cli_export_web(tmp_path, capsys):
    gpkg, data_dir = setup_run(tmp_path, ROWS)
    args = ["export-web", "--gpkg", str(gpkg), "--data-dir", str(data_dir), "--rules",
            str(RULES), "--config", str(tmp_path / "none.yaml"), "--site-dir",
            str(tmp_path / "site")]
    assert main(args) == 0
    assert "summary.json" in capsys.readouterr().out
    assert (tmp_path / "site" / "data" / "findings.geojson").exists()


def test_cli_export_web_before_check(tmp_path, capsys):
    args = ["export-web", "--gpkg", str(tmp_path / "enc.gpkg"), "--site-dir",
            str(tmp_path / "site")]
    assert main(args) == 2
    assert "enc-qc check" in capsys.readouterr().err


# --------------------------------------------------------------------------- real data


@pytest.mark.skipif(
    not (ROOT / "output" / "enc.gpkg").exists() or not (ROOT / "data" / "manifest.csv").exists(),
    reason="run fetch, read and check first",
)
def test_real_data_export(tmp_path):
    from enc_qc.report import load_findings

    result = W.export_web(ROOT / "output" / "enc.gpkg", ROOT / "data", RULES, tmp_path,
                          area_path=ROOT / "config" / "area.yaml", now=NOW)
    assert sum(result.sizes.values()) < 2_000_000  # small enough for a quick page load
    s = load(tmp_path, "summary.json")
    assert s["area"] == "Tampa Bay"
    assert sum(s["counts"].values()) == len(load_findings(ROOT / "output" / "enc.gpkg"))
    coverage = load(tmp_path, "coverage.geojson")["features"]
    assert len(coverage) == s["cells"]["total"]
    assert all(f["geometry"] is not None for f in coverage)  # incl. the cancelled cell
