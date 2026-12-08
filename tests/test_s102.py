"""Optional S-102 step: tile names, the S3 listing, fetch, and check C8 on synthetic grids."""

from __future__ import annotations

from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import pyogrio
import pytest
import requests
from affine import Affine
from rasterio.crs import CRS
from shapely.geometry import Point, box

from enc_qc import checks as C
from enc_qc import s102 as S
from enc_qc.read import write_gpkg

ROOT = Path(__file__).resolve().parents[1]
RULES = ROOT / "config" / "rules.yaml"
CELL = "US5TESTA"
UTM = "EPSG:32617"
X0, Y0 = 330_000.0, 3_070_000.0  # top-left corner of the synthetic grid (UTM 17N, near Tampa)
PX = 4.0  # metres, like NOAA's band 5 tiles
N = 100  # pixels per side: 400 m x 400 m


@pytest.fixture
def rules():
    return C.Rules.from_yaml(RULES)


# --------------------------------------------------------------------------- names and listing


@pytest.mark.parametrize(
    "name, cell",
    [
        ("102US005TPAEF262287.h5", "US5TPAEF"),
        ("102US004FL1PQ2622F7.h5", "US4FL1PQ"),
        ("102us005tpaef262287.h5", "US5TPAEF"),
        ("README.html", None),
        ("102US005TPAEF262287.xml", None),
    ],
)
def test_tile_cell(name, cell):
    assert S.tile_cell(name) == cell


def listing(keys: list[tuple[str, int, str, str]], token: str | None = None) -> bytes:
    contents = "".join(
        f"<Contents><Key>{k}</Key><LastModified>{m}</LastModified><ETag>&quot;{e}&quot;</ETag>"
        f"<Size>{s}</Size></Contents>"
        for k, s, e, m in keys
    )
    more = (
        f"<IsTruncated>true</IsTruncated><NextContinuationToken>{token}</NextContinuationToken>"
        if token
        else "<IsTruncated>false</IsTruncated>"
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        f"<Name>noaa-s102-pds</Name>{more}{contents}</ListBucketResult>"
    ).encode()


def test_parse_listing_keeps_tiles_and_returns_the_continuation_token():
    xml = listing(
        [("ed3.0.0/X/102US005TPAEF262287.h5", 10, "abc", "2026-11-12T15:43:03.000Z"),
         ("ed3.0.0/X/index.html", 5, "def", "2026-11-12T15:43:03.000Z")],
        token="next-page",
    )
    tiles, token = S.parse_listing(xml)
    assert token == "next-page"
    assert [(t.name, t.cell, t.size, t.etag) for t in tiles] == [
        ("102US005TPAEF262287.h5", "US5TPAEF", 10, "abc")
    ]


def test_latest_per_cell_prefers_the_newest_upload():
    old = S.Tile("p/102US005TPAEF262247.h5", 1, "a", "2026-08-01T00:00:00.000Z")
    new = S.Tile("p/102US005TPAEF262287.h5", 1, "b", "2026-11-01T00:00:00.000Z")
    assert S.latest_per_cell([new, old])["US5TPAEF"] is new


# --------------------------------------------------------------------------- fetch


class FakeResponse:
    def __init__(self, content: bytes):
        self.content = content

    def raise_for_status(self):
        pass

    def iter_content(self, size):
        for i in range(0, len(self.content), size):
            yield self.content[i:i + size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeBucket:
    """The S3 listing plus the tile files, as requests.Session.get sees them."""

    def __init__(self, files: dict[str, bytes], page_size: int = 2):
        self.files = files
        self.page_size = page_size
        self.downloads: list[str] = []

    def get(self, url, params=None, timeout=None, stream=False):
        if params is not None:  # ListObjectsV2
            keys = sorted(k for k in self.files if k.startswith(params["prefix"]))
            start = int(params.get("continuation-token", 0))
            page = keys[start:start + self.page_size]
            more = start + self.page_size < len(keys)
            return FakeResponse(listing(
                [(k, len(self.files[k]), f"etag-{len(self.files[k])}-{k[-9:]}",
                  "2026-11-12T15:43:03.000Z") for k in page],
                token=str(start + self.page_size) if more else None,
            ))
        key = url.removeprefix(S.BUCKET_URL)
        if key not in self.files:
            raise requests.HTTPError(f"404 for {url}")
        self.downloads.append(key)
        return FakeResponse(self.files[key])


def test_fetch_s102_downloads_tiles_for_the_manifest_cells_only(tmp_path):
    prefix = "ed3.0.0/South_Florida/"
    bucket = FakeBucket({
        prefix + "Tampa/102US005TPAEF262287.h5": b"x" * 10,
        prefix + "Tampa/102US005TPAEG262277.h5": b"y" * 20,
        prefix + "Tampa/102US005ZZZZZ262277.h5": b"z" * 5,  # not one of our cells
    })
    cells = ["US5TPAEF", "US5TPAEG", "US3FL1DE"]
    r = S.fetch_s102(prefix, tmp_path, cells=cells, session=bucket)
    assert r.listed == 3 and r.matched == ["US5TPAEF", "US5TPAEG"]
    assert r.downloaded == ["US5TPAEF", "US5TPAEG"] and r.no_tile == ["US3FL1DE"]
    assert (tmp_path / "s102" / "102US005TPAEG262277.h5").read_bytes() == b"y" * 20
    assert set(S.tile_paths(tmp_path)) == {"US5TPAEF", "US5TPAEG"}

    bucket.downloads.clear()
    again = S.fetch_s102(prefix, tmp_path, cells=cells, session=bucket)
    assert again.unchanged == ["US5TPAEF", "US5TPAEG"] and bucket.downloads == []
    assert "2 match a cell: 0 downloaded, 2 unchanged" in again.summary()


def test_fetch_s102_replaces_a_new_version_and_drops_a_vanished_tile(tmp_path):
    prefix = "ed3.0.0/South_Florida/"
    files = {
        prefix + "Tampa/102US005TPAEF262287.h5": b"old",
        prefix + "Tampa/102US005TPAEG262277.h5": b"keep",
    }
    S.fetch_s102(prefix, tmp_path, cells=["US5TPAEF", "US5TPAEG"], session=FakeBucket(files))
    files.pop(prefix + "Tampa/102US005TPAEF262287.h5")
    files[prefix + "Tampa/102US005TPAEF262297.h5"] = b"newer"
    files.pop(prefix + "Tampa/102US005TPAEG262277.h5")
    r = S.fetch_s102(prefix, tmp_path, cells=["US5TPAEF", "US5TPAEG"], session=FakeBucket(files))
    assert r.downloaded == ["US5TPAEF"] and r.removed == ["US5TPAEG"]
    assert sorted(p.name for p in (tmp_path / "s102").glob("*.h5")) == ["102US005TPAEF262297.h5"]
    assert S.tile_paths(tmp_path)["US5TPAEF"].read_bytes() == b"newer"


def test_fetch_s102_dry_run_downloads_nothing(tmp_path):
    prefix = "p/"
    bucket = FakeBucket({prefix + "102US005TPAEF262287.h5": b"x"})
    r = S.fetch_s102(prefix, tmp_path, cells=["US5TPAEF"], dry_run=True, session=bucket)
    assert r.downloaded == ["US5TPAEF"] and bucket.downloads == []
    assert not (tmp_path / "s102").exists()


def test_cli_fetch_s102_needs_a_prefix(tmp_path, capsys):
    from enc_qc.cli import main

    cfg = tmp_path / "area.yaml"
    cfg.write_text("catalog: FL\n", encoding="utf-8")
    assert main(["fetch-s102", "--config", str(cfg), "--data-dir", str(tmp_path)]) == 2
    assert "set s102_prefix" in capsys.readouterr().err


def test_fetch_s102_needs_cells(tmp_path):
    with pytest.raises(ValueError, match="run `enc-qc fetch` first"):
        S.fetch_s102("p/", tmp_path, session=FakeBucket({}))


# --------------------------------------------------------------------------- compare


def utm_box(x0, y0, x1, y1):
    """A WGS 84 polygon from a UTM 17N box (the checks keep vectors in WGS 84)."""
    return gpd.GeoSeries([box(x0, y0, x1, y1)], crs=UTM).to_crs(C.WGS84).iloc[0]


def utm_point(x, y):
    return gpd.GeoSeries([Point(x, y)], crs=UTM).to_crs(C.WGS84).iloc[0]


def make_grid(datum: str = "MLLW") -> S.Grid:
    """400 m x 400 m at 4 m: 7 m deep, with a 128 m x 128 m shoal (3 m), a small 2 m patch
    (too small to report) and a 80 m x 80 m hole (15 m)."""
    depth = np.full((N, N), 7.0, dtype="float32")
    depth[16:48, 16:48] = 3.0  # 32 x 32 px, exactly 4 x 4 blocks of 32 m
    depth[66:71, 66:71] = 2.0  # 5 x 5 px inside one block: under half of it
    depth[72:92, 8:28] = 15.0
    depth[0:4, :] = np.nan  # a strip without data
    return S.Grid(
        name="102US005TESTA262287.h5",
        depth=depth,
        uncertainty=np.full((N, N), 0.2, dtype="float32"),
        transform=Affine(PX, 0, X0, 0, -PX, Y0),
        crs=CRS.from_string(UTM),
        vertical_datum=datum,
        issue_date="2026-11-11",
    )


def depth_areas() -> gpd.GeoDataFrame:
    """One DEPARE 5-10 m covering the grid, a bit larger so the reprojection still covers it."""
    return gpd.GeoDataFrame(
        {"cell": [CELL], "LNAM": ["0226AAAA00000001"], "DRVAL1": [5.0], "DRVAL2": [10.0],
         "object_class": ["DEPARE"]},
        geometry=[utm_box(X0 - 20, Y0 - N * PX - 20, X0 + N * PX + 20, Y0 + 20)],
        crs=C.WGS84,
    )


def soundings() -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(
        {"cell": [CELL] * 3, "LNAM": ["s1", "s2", "s3"], "DEPTH": [7.1, 5.5, 4.0]},
        geometry=[
            utm_point(X0 + 60 * PX + 2, Y0 - 60 * PX - 2),  # 7 m pixel, charted 7.1: agrees
            utm_point(X0 + 20 * PX + 2, Y0 - 20 * PX - 2),  # in the shoal: S-102 3 m vs 5.5 m
            utm_point(X0 - 500, Y0 + 500),  # outside the grid: ignored
        ],
        crs=C.WGS84,
    )


def test_compare_cell_counts_pixels_and_finds_the_shoal_area():
    res = S.compare_cell(make_grid(), CELL, depth_areas(), soundings(),
                         tolerance_m=0.3, min_area_m2=10_000)
    assert res.compared and res.note == ""
    assert res.pixels == N * N - 4 * N
    assert res.shoaler == 32 * 32 + 5 * 5
    assert res.deeper == 20 * 20
    assert res.within == res.pixels - res.shoaler - res.deeper

    shoal = res.shoal_areas
    assert len(shoal) == 1  # the 5 x 5 patch is under half a block, so it is not an area
    row = shoal.iloc[0]
    assert row["area_m2"] == pytest.approx(128 * 128)
    assert row["max_diff_m"] == pytest.approx(2.0)
    assert row["s102_min_m"] == pytest.approx(3.0)
    assert row["LNAM"] == "0226AAAA00000001"
    expected = utm_box(X0 + 64, Y0 - 192, X0 + 192, Y0 - 64)
    assert shoal.crs.to_epsg() == 4326
    assert shoal.geometry.iloc[0].symmetric_difference(expected).area < 0.01 * expected.area

    assert res.soundings == 2 and res.soundings_within == 1 and res.soundings_shoaler == 1
    assert res.sounding_median_diff_m == pytest.approx(((7.0 - 7.1) + (3.0 - 5.5)) / 2, abs=1e-6)

    areas = res.areas.set_index("LNAM").loc["0226AAAA00000001"]
    assert areas["shoaler_pct"] == pytest.approx(100 * res.shoaler / res.pixels, abs=0.05)
    assert areas["s102_min_m"] == pytest.approx(2.0)


def test_compare_cell_uses_the_pixel_uncertainty():
    grid = make_grid()
    grid.uncertainty[:] = 2.5  # 3 m vs DRVAL1 5 m is within 0.3 + 2.5 m
    res = S.compare_cell(grid, CELL, depth_areas(), None)
    assert res.shoaler == 5 * 5  # only the 2 m patch is still shallower
    assert res.shoal_areas.empty


def test_compare_cell_skips_a_different_vertical_datum():
    res = S.compare_cell(make_grid(datum="LAT"), CELL, depth_areas(), soundings())
    assert not res.compared and res.pixels == 0
    assert "vertical datum differs (chart MLLW, S-102 LAT)" in res.note
    assert res.row()["within_pct"] is None


def test_shoal_message_says_when_s102_dries():
    r = {"DRVAL1": 0.0, "DRVAL2": 0.9, "object_class": "DEPARE", "LNAM": "X", "area_m2": 12288,
         "max_diff_m": 1.9, "s102_min_m": -1.9}
    msg = S.shoal_message(r, "t.h5", "2026-11-11")
    assert "up to 1.9 m shallower than the DEPARE it lies in (0–0.9 m, LNAM X)" in msg
    assert "S-102 dries 1.9 m above chart datum here" in msg and "12,288 m²" in msg
    assert "least S-102 depth 3.0 m" in S.shoal_message({**r, "s102_min_m": 3.0}, "t.h5", "")


# --------------------------------------------------------------------------- C8 in the checks


def c8_context(tmp_path, rules, monkeypatch, *, with_tile=True, sdat=12):
    gpkg = tmp_path / "enc.gpkg"
    areas = depth_areas().drop(columns="object_class").assign(band=5)
    write_gpkg({
        "DEPARE": areas,
        "SOUNDG": soundings().assign(band=5),
        "DSID": pd.DataFrame({"cell": [CELL], "band": [5], "DSID_EDTN": [1], "DSID_UPDN": [0],
                              "DSID_ISDT": ["20261111"], "DSPM_SDAT": [sdat], "DSPM_DUNI": [1]}),
    }, gpkg)
    data = tmp_path / "data"
    if with_tile:
        tile = data / "s102" / "102US005TESTA262287.h5"
        tile.parent.mkdir(parents=True)
        tile.write_bytes(b"not read: read_grid is patched")
        S.write_tile_manifest(data / "s102" / "manifest.csv", {
            CELL: {"cell": CELL, "tile": tile.name, "local_path": f"s102/{tile.name}"}})
    monkeypatch.setattr(S, "read_grid", lambda path: make_grid())
    return C.Context(gpkg, rules, data)


def test_c8_reports_the_shoal_area_as_info_and_keeps_its_statistics(tmp_path, rules, monkeypatch):
    ctx = c8_context(tmp_path, rules, monkeypatch)
    f = C.check_c8_s102(ctx)
    assert list(f.columns) == C.FINDING_COLUMNS
    assert f[["check_id", "severity", "cell", "object_class", "feature_ref"]].values.tolist() == [
        ["C8", "info", CELL, "DEPARE", "0226AAAA00000001"]]
    assert f.geometry.iloc[0].geom_type == "Polygon"
    assert "up to 2.0 m shallower" in f["message"].iloc[0]

    cells = ctx.tables[S.CELLS_TABLE]
    assert cells[["cell", "compared", "shoal_areas", "soundings"]].values.tolist() == [
        [CELL, True, 1, 2]]
    assert len(ctx.tables[S.AREAS_TABLE]) == 1

    C.write_tables(ctx.tables, ctx.gpkg)
    stored = pyogrio.read_dataframe(ctx.gpkg, layer=S.CELLS_TABLE, read_geometry=False)
    assert stored["shoal_areas"].tolist() == [1]


def test_c8_without_tiles_finds_nothing_and_removes_stale_tables(tmp_path, rules, monkeypatch):
    ctx = c8_context(tmp_path, rules, monkeypatch)
    C.check_c8_s102(ctx)
    C.write_tables(ctx.tables, ctx.gpkg)

    (tmp_path / "data" / "s102" / "manifest.csv").unlink()
    again = C.Context(ctx.gpkg, rules, tmp_path / "data")
    assert C.check_c8_s102(again).empty
    C.write_tables(again.tables, again.gpkg)
    names = {n for n, _ in pyogrio.list_layers(ctx.gpkg)}
    assert S.CELLS_TABLE not in names and S.AREAS_TABLE not in names


def test_c8_does_not_compare_a_chart_on_another_sounding_datum(tmp_path, rules, monkeypatch):
    ctx = c8_context(tmp_path, rules, monkeypatch, sdat=23)  # LAT
    assert C.check_c8_s102(ctx).empty
    note = ctx.tables[S.CELLS_TABLE]["note"].iloc[0]
    assert "vertical datum differs (chart LAT, S-102 MLLW)" in note


# --------------------------------------------------------------------------- report and web


def test_report_and_dashboard_include_c8(tmp_path, rules, monkeypatch):
    from enc_qc.report import make_report
    from enc_qc.web_export import export_web

    ctx = c8_context(tmp_path, rules, monkeypatch)
    findings = C.run_checks(ctx, only=["C8"])
    C.write_findings(findings, ctx.gpkg)
    C.write_tables(ctx.tables, ctx.gpkg)

    out = tmp_path / "output"
    make_report(ctx.gpkg, tmp_path / "data", RULES, out)
    summary = (out / "summary.md").read_text(encoding="utf-8")
    assert "## Chart vs S-102 bathymetry (C8)" in summary
    assert "| US5TESTA | 102US005TESTA262287.h5 | 2026-11-11 | 4 |" in summary
    assert (out / "s102_areas.csv").exists()

    export_web(ctx.gpkg, tmp_path / "data", RULES, tmp_path / "site", area_path=None,
               repository="")
    import json

    site = tmp_path / "site" / "data"
    s102 = json.loads((site / "summary.json").read_text(encoding="utf-8"))["s102"]
    assert s102["min_area_m2"] == 10_000 and s102["cells"][0]["shoal_areas"] == 1
    assert s102["cells"][0]["band"] == 5 and s102["cells"][0]["compared"] is True
    shoals = json.loads((site / "s102.geojson").read_text(encoding="utf-8"))["features"]
    assert len(shoals) == 1 and shoals[0]["geometry"]["type"] == "Polygon"
    assert shoals[0]["properties"]["band"] == 5


# --------------------------------------------------------------------------- real tiles


REAL = ROOT / "data" / S.S102_DIR / "manifest.csv"


@pytest.mark.skipif(not REAL.exists(), reason="run `enc-qc fetch-s102` first")
def test_real_tiles_open_with_gdal_in_utm_and_mllw():
    path = sorted(S.tile_paths(ROOT / "data").values())[0]
    grid = S.read_grid(path)
    assert grid.crs.to_epsg() // 100 == 326  # WGS 84 / UTM north
    assert grid.vertical_datum == "MLLW"
    assert grid.pixel_m in (4.0, 8.0, 16.0)
    assert np.isfinite(grid.depth).any() and len(grid.issue_date) == 10
