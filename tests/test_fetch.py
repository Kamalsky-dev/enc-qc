"""Offline tests for enc_qc.fetch: a tiny fake catalog and fake zips, no network."""

import io
import zipfile

import pytest
import requests

from enc_qc import fetch as F

GMD = "http://www.isotc211.org/2005/gmd"
GCO = "http://www.isotc211.org/2005/gco"
GML = "http://www.opengis.net/gml/3.2"


def _cell_record(cell, title, edition, rings, scale=45000):
    polys = "".join(
        f"""<extent><EX_Extent><geographicElement><EX_BoundingPolygon><polygon>
        <gml:Polygon gml:id="{cell}_P{i}"><gml:exterior><gml:LinearRing>
        {"".join(f"<gml:pos>{lat} {lon}</gml:pos>" for lon, lat in ring)}
        </gml:LinearRing></gml:exterior></gml:Polygon>
        </polygon></EX_BoundingPolygon></geographicElement></EX_Extent></extent>"""
        for i, ring in enumerate(rings, 1)
    )
    return f"""
    <DS_DataSet><has><MD_Metadata>
      <identificationInfo><MD_DataIdentification>
        <citation><CI_Citation>
          <title><gco:CharacterString>{cell}</gco:CharacterString></title>
          <alternateTitle><gco:CharacterString>{title}</gco:CharacterString></alternateTitle>
          <date><CI_Date><date><gco:Date>2026-02-23</gco:Date></date>
            <dateType><CI_DateTypeCode codeListValue="revision">revision</CI_DateTypeCode></dateType></CI_Date></date>
          <date><CI_Date><date><gco:Date>2026-10-23</gco:Date></date>
            <dateType><CI_DateTypeCode codeListValue="publication">publication</CI_DateTypeCode></dateType></CI_Date></date>
          <edition><gco:CharacterString>{edition}</gco:CharacterString></edition>
        </CI_Citation></citation>
        <spatialResolution><MD_Resolution><equivalentScale><MD_RepresentativeFraction>
          <denominator><gco:Integer>{scale}</gco:Integer></denominator>
        </MD_RepresentativeFraction></equivalentScale></MD_Resolution></spatialResolution>
        {polys}
      </MD_DataIdentification></identificationInfo>
      <distributionInfo><MD_Distribution><transferOptions><MD_DigitalTransferOptions><onLine>
        <CI_OnlineResource><linkage><URL>https://www.charts.noaa.gov/ENCs/{cell}.zip</URL></linkage></CI_OnlineResource>
      </onLine></MD_DigitalTransferOptions></transferOptions></MD_Distribution></distributionInfo>
    </MD_Metadata></has></DS_DataSet>"""


TAMPA_RING = [(-82.8, 27.6), (-82.5, 27.6), (-82.5, 27.9), (-82.8, 27.9), (-82.8, 27.6)]
MIAMI_RINGS = [
    [(-80.2, 25.7), (-80.1, 25.7), (-80.1, 25.8), (-80.2, 25.8), (-80.2, 25.7)],
    [(-80.1, 25.7), (-80.0, 25.7), (-80.0, 25.8), (-80.1, 25.8), (-80.1, 25.7)],
]


def make_catalog(tampa_edition="27.3", miami_edition="5", include_miami=True) -> bytes:
    series = """<DS_DataSet><has><MD_Metadata><identificationInfo><MD_DataIdentification>
        <citation><CI_Citation><title><gco:CharacterString>NOAA ENC Product Catalog FL</gco:CharacterString></title>
        </CI_Citation></citation></MD_DataIdentification></identificationInfo></MD_Metadata></has></DS_DataSet>"""
    cells = _cell_record("US4FL1PQ", "Tampa Bay", tampa_edition, [TAMPA_RING])
    if include_miami:
        cells += _cell_record("US5MIA01", "Miami Harbor", miami_edition, MIAMI_RINGS, 12000)
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <DS_Series xmlns="{GMD}" xmlns:gco="{GCO}" xmlns:gml="{GML}">
      <composedOf>{series}{cells}</composedOf></DS_Series>"""
    return xml.encode()


def make_zip(cell: str, updates: int, extra: dict[str, bytes] | None = None, edition=1) -> bytes:
    """A NOAA-shaped zip. The fake base cell holds its (final) DSID edition as text."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("ENC_ROOT/CATALOG.031", b"catalog")
        zf.writestr("ENC_ROOT/README.TXT", b"readme")
        zf.writestr(f"ENC_ROOT/{cell}/{cell}.000", str(edition).encode())
        for n in range(1, updates + 1):
            zf.writestr(f"ENC_ROOT/{cell}/{cell}.{n:03d}", b"update")
        zf.writestr(f"ENC_ROOT/{cell}/US1TXT01.TXT", b"text referenced by TXTDSC")
        for name, data in (extra or {}).items():
            zf.writestr(name, data)
    return buf.getvalue()


class FakeResponse:
    def __init__(self, content: bytes):
        self.content = content

    def raise_for_status(self):
        pass


class FakeSession:
    def __init__(self, routes: dict[str, bytes]):
        self.routes = routes
        self.calls: list[str] = []

    def get(self, url, timeout=None):
        self.calls.append(url)
        if url not in self.routes:
            raise requests.HTTPError(f"404 for {url}")
        return FakeResponse(self.routes[url])


CATALOG_URL = F.CATALOG_URL.format(name="FL")
TAMPA_ZIP = "https://www.charts.noaa.gov/ENCs/US4FL1PQ.zip"
MIAMI_ZIP = "https://www.charts.noaa.gov/ENCs/US5MIA01.zip"


def routes(catalog=None, tampa_updates=3, tampa_edition=27):
    return {
        CATALOG_URL: catalog or make_catalog(),
        TAMPA_ZIP: make_zip("US4FL1PQ", tampa_updates, edition=tampa_edition),
        MIAMI_ZIP: make_zip("US5MIA01", 0, edition=5),
    }


@pytest.fixture(autouse=True)
def fake_dsid(monkeypatch):
    """Fake cells are not real S-57: read the edition from the fake base file instead of GDAL."""

    def read_dsid(base_cell):
        return int(base_cell.read_text()), max(F.update_numbers(base_cell.parent, base_cell.stem))

    monkeypatch.setattr(F, "read_dsid", read_dsid)


# --------------------------------------------------------------------------- parsing


@pytest.mark.parametrize(
    "text, expected",
    [("27.3", (27, 3)), ("5", (5, 0)), ("16.12", (16, 12)), (" 2.0 ", (2, 0))],
)
def test_parse_edition(text, expected):
    assert F.parse_edition(text) == expected


@pytest.mark.parametrize("text", ["", None, "abc", "1.2.3", "-1"])
def test_parse_edition_rejects_garbage(text):
    with pytest.raises(ValueError):
        F.parse_edition(text)


def test_parse_catalog_reads_cells_and_skips_series_record():
    entries = {e.cell: e for e in F.parse_catalog(make_catalog())}
    assert set(entries) == {"US4FL1PQ", "US5MIA01"}

    t = entries["US4FL1PQ"]
    assert (t.title, t.edition, t.update, t.band, t.scale) == ("Tampa Bay", 27, 3, 4, 45000)
    assert (t.edition_date, t.issue_date) == ("2026-02-23", "2026-10-23")
    assert t.zip_url == TAMPA_ZIP
    # GML lists "lat lon"; the extent must come out as lon/lat
    assert t.extent.bounds == pytest.approx((-82.8, 27.6, -82.5, 27.9))

    m = entries["US5MIA01"]
    assert (m.edition, m.update, m.band) == (5, 0, 5)
    assert m.extent.area == pytest.approx(0.02)  # two panels merged


def test_select_filters():
    entries = F.parse_catalog(make_catalog())
    cells = lambda cfg: [e.cell for e in F.select(entries, cfg)]  # noqa: E731
    assert cells(F.AreaConfig(title_regex="tampa")) == ["US4FL1PQ"]
    assert cells(F.AreaConfig(bands=[5])) == ["US5MIA01"]
    assert cells(F.AreaConfig(bbox=[-80.05, 25.75, -79.0, 26.0])) == ["US5MIA01"]
    assert cells(F.AreaConfig()) == ["US4FL1PQ", "US5MIA01"]
    assert cells(F.AreaConfig(title_regex="tampa", bands=[5])) == []


def test_area_config_rejects_unknown_keys(tmp_path):
    p = tmp_path / "area.yaml"
    p.write_text("catalog: FL\ntitel_regex: Tampa\n")
    with pytest.raises(ValueError, match="unknown keys"):
        F.AreaConfig.from_yaml(p)


# --------------------------------------------------------------------------- extraction


def test_extract_flattens_cell_folder_and_skips_root_files(tmp_path):
    dest = tmp_path / "cells" / "US4FL1PQ"
    numbers = F.extract_cell(make_zip("US4FL1PQ", 3), "US4FL1PQ", dest)
    assert numbers == [0, 1, 2, 3]
    names = sorted(p.name for p in dest.iterdir())
    assert names == ["US1TXT01.TXT", "US4FL1PQ.000", "US4FL1PQ.001", "US4FL1PQ.002", "US4FL1PQ.003"]


def test_extract_new_edition_removes_stale_update_files(tmp_path):
    dest = tmp_path / "cells" / "US4FL1PQ"
    F.extract_cell(make_zip("US4FL1PQ", 4), "US4FL1PQ", dest)
    # New edition: base only. The old .001-.004 must not be applied to the new base.
    assert F.extract_cell(make_zip("US4FL1PQ", 0), "US4FL1PQ", dest) == [0]
    assert not (dest / "US4FL1PQ.004").exists()


def test_extract_rejects_path_traversal(tmp_path):
    bad = make_zip("US4FL1PQ", 0, {"ENC_ROOT/US4FL1PQ/../../evil.txt": b"x"})
    with pytest.raises(ValueError, match="unsafe path"):
        F.extract_cell(bad, "US4FL1PQ", tmp_path / "cells" / "US4FL1PQ")
    assert not (tmp_path / "evil.txt").exists()
    assert not (tmp_path / "cells" / "US4FL1PQ").exists()


def test_extract_requires_base_cell(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("ENC_ROOT/README.TXT", b"readme")
    with pytest.raises(ValueError, match="no ENC_ROOT"):
        F.extract_cell(buf.getvalue(), "US4FL1PQ", tmp_path / "US4FL1PQ")


# --------------------------------------------------------------------------- end to end


def test_fetch_downloads_then_skips_unchanged(tmp_path):
    cfg = F.AreaConfig()
    session = FakeSession(routes())

    first = F.fetch(cfg, tmp_path, session=session)
    assert first.count(F.NEW) == 2 and not first.failed
    assert (tmp_path / "cells" / "US4FL1PQ" / "US4FL1PQ.003").exists()
    assert (tmp_path / "catalog" / "FL_ENCProdCat_19115.xml").exists()
    manifest = F.read_manifest(tmp_path / "manifest.csv")
    assert manifest["US4FL1PQ"]["edition"] == "27"
    assert manifest["US4FL1PQ"]["update"] == "3"
    assert manifest["US4FL1PQ"]["local_path"] == "cells/US4FL1PQ/US4FL1PQ.000"
    assert len(manifest["US4FL1PQ"]["zip_sha256"]) == 64

    session.calls.clear()
    second = F.fetch(cfg, tmp_path, session=session)
    assert second.count(F.UNCHANGED) == 2
    assert session.calls == [CATALOG_URL]  # no zip downloaded


def test_fetch_detects_new_update_new_edition_and_removal(tmp_path):
    cfg = F.AreaConfig()
    F.fetch(cfg, tmp_path, session=FakeSession(routes()))

    r = F.fetch(cfg, tmp_path, session=FakeSession(routes(make_catalog("27.4"), tampa_updates=4)))
    assert [c.reason for c in r.changes if c.cell == "US4FL1PQ"] == [F.NEW_UPDATE]

    r = F.fetch(
        cfg,
        tmp_path,
        session=FakeSession(routes(make_catalog("28"), tampa_updates=0, tampa_edition=28)),
    )
    assert [c.reason for c in r.changes if c.cell == "US4FL1PQ"] == [F.NEW_EDITION]
    assert F.update_numbers(tmp_path / "cells" / "US4FL1PQ", "US4FL1PQ") == [0]

    r = F.fetch(cfg, tmp_path, session=FakeSession(routes(make_catalog("28", include_miami=False))))
    assert [c.reason for c in r.changes if c.cell == "US5MIA01"] == [F.REMOVED]
    assert not (tmp_path / "cells" / "US5MIA01").exists()
    assert "US5MIA01" not in F.read_manifest(tmp_path / "manifest.csv")


def test_fetch_marks_cancelled_cells(tmp_path):
    r = routes(make_catalog(miami_edition="5.1"))
    # A cancellation is an update that sets the DSID edition to 0
    r[MIAMI_ZIP] = make_zip("US5MIA01", 1, edition=0)
    result = F.fetch(F.AreaConfig(), tmp_path, session=FakeSession(r))
    assert result.cancelled == ["US5MIA01"]
    manifest = F.read_manifest(tmp_path / "manifest.csv")
    assert manifest["US5MIA01"]["status"] == F.CANCELLED
    assert manifest["US4FL1PQ"]["status"] == F.ACTIVE
    assert "cancelled by producer: US5MIA01" in result.summary()


def test_fetch_backfills_status_for_old_manifest_rows(tmp_path):
    F.fetch(F.AreaConfig(), tmp_path, session=FakeSession(routes()))
    path = tmp_path / "manifest.csv"
    rows = F.read_manifest(path)
    for row in rows.values():
        row["status"] = ""
    F.write_manifest(path, rows)
    F.fetch(F.AreaConfig(), tmp_path, session=FakeSession(routes()))
    assert {row["status"] for row in F.read_manifest(path).values()} == {F.ACTIVE}


def test_fetch_redownloads_missing_cell(tmp_path):
    cfg = F.AreaConfig()
    F.fetch(cfg, tmp_path, session=FakeSession(routes()))
    (tmp_path / "cells" / "US4FL1PQ" / "US4FL1PQ.000").unlink()
    r = F.fetch(cfg, tmp_path, session=FakeSession(routes()))
    assert [c.reason for c in r.changes if c.cell == "US4FL1PQ"] == [F.MISSING]
    assert (tmp_path / "cells" / "US4FL1PQ" / "US4FL1PQ.000").exists()


def test_fetch_failed_download_keeps_old_manifest_row(tmp_path):
    cfg = F.AreaConfig()
    F.fetch(cfg, tmp_path, session=FakeSession(routes()))
    broken = routes(make_catalog("27.4"))
    broken[TAMPA_ZIP] = b"not a zip"
    r = F.fetch(cfg, tmp_path, session=FakeSession(broken))
    assert r.failed == ["US4FL1PQ"]
    assert F.read_manifest(tmp_path / "manifest.csv")["US4FL1PQ"]["update"] == "3"
    assert (tmp_path / "cells" / "US4FL1PQ" / "US4FL1PQ.003").exists()


def test_fetch_empty_selection_changes_nothing(tmp_path):
    F.fetch(F.AreaConfig(), tmp_path, session=FakeSession(routes()))
    with pytest.raises(ValueError, match="no cells match"):
        F.fetch(F.AreaConfig(title_regex="Atlantis"), tmp_path, session=FakeSession(routes()))
    assert (tmp_path / "cells" / "US4FL1PQ").exists()


def test_dry_run_downloads_nothing(tmp_path):
    session = FakeSession(routes())
    r = F.fetch(F.AreaConfig(), tmp_path, session=session, dry_run=True)
    assert r.count(F.NEW) == 2
    assert session.calls == [CATALOG_URL]
    assert not (tmp_path / "manifest.csv").exists()
