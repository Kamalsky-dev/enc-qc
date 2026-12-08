"""Load enc-qc results into QGIS.

Chart layers from output/enc.gpkg are grouped by usage band, most detailed band on top (as an
ECDIS shows the best-scale cell), and styled like a simplified chart: depth areas shaded by
DRVAL1, land, coastline, cell limits, soundings when zoomed in. The QC findings go on top,
coloured by severity. Area findings also get a marker, so a 5 m² sliver stays visible at any
scale. Use Identify (or map tips) on a finding to see its check and message.

In QGIS: Plugins > Python Console > Show Editor, open this file and press Run. It loads
output/enc.gpkg from the repository this file is in, or asks for a GeoPackage. Running it again
replaces the `enc-qc` group.

Without opening QGIS, build a project and a map image (Windows example):

    "C:\\Program Files\\QGIS 3.44.16\\bin\\python-qgis-ltr.bat" qgis/load_results.py

writes output/enc_qc.qgz (double-click to open in QGIS) and output/enc_qc_map.png.

Not for navigation. Chart data: NOAA Office of Coast Survey.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from qgis.core import (
    Qgis,
    QgsApplication,
    QgsCentroidFillSymbolLayer,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsFeatureRequest,
    QgsFillSymbol,
    QgsLayerTreeGroup,
    QgsLayoutExporter,
    QgsLayoutItemLabel,
    QgsLayoutItemLegend,
    QgsLayoutItemMap,
    QgsLayoutItemMapGrid,
    QgsLayoutItemPage,
    QgsLayoutItemScaleBar,
    QgsLayoutPoint,
    QgsLayoutSize,
    QgsLineSymbol,
    QgsMarkerSymbol,
    QgsNullSymbolRenderer,
    QgsPalLayerSettings,
    QgsPrintLayout,
    QgsProject,
    QgsRectangle,
    QgsReferencedRectangle,
    QgsRuleBasedRenderer,
    QgsSingleSymbolRenderer,
    QgsTextBufferSettings,
    QgsTextFormat,
    QgsVectorLayer,
    QgsVectorLayerSimpleLabeling,
)
from qgis.PyQt.QtGui import QColor, QFont

GROUP = "enc-qc"
CHART_CRS = "EPSG:3395"  # World Mercator, as on a paper chart
FONT = "Arial"

SEVERITIES = {  # colour, marker size (mm); drawn bottom to top
    "info": ("#4f81bd", 1.4),
    "warning": ("#f28e2b", 3.2),
    "error": ("#d7191c", 3.8),
}
DEPTH_SHADES = [  # DRVAL1 filter, legend label, colour (after the S-52 day palette)
    ('"DRVAL1" < 0', "Drying", "#a8c8a0"),
    ('"DRVAL1" >= 0 AND "DRVAL1" < 2', "0–2 m", "#74b4ec"),
    ('"DRVAL1" >= 2 AND "DRVAL1" < 5', "2–5 m", "#a0c8f0"),
    ('"DRVAL1" >= 5 AND "DRVAL1" < 10', "5–10 m", "#c4dbe6"),
    ('"DRVAL1" >= 10', "10 m and deeper", "#e2f0f2"),
]
LAND, LAND_EDGE, COAST = "#ead9a4", "#a08c50", "#5a4a20"
CELL_LIMIT = "#7b3294"
BAND_NAMES = {1: "Overview", 2: "General", 3: "Coastal", 4: "Approach", 5: "Harbour",
              6: "Berthing"}
SOUNDINGS_FROM = 30_000  # soundings are labelled at 1:30,000 and larger
NOT_IN_LEGEND = {"Dredged areas", "Soundings"}
CELL_LABELS_FROM = 250_000


# --------------------------------------------------------------------------- layers


def vector(gpkg: Path, name: str, title: str, geometry: str | None = None,
           subset: str | None = None) -> QgsVectorLayer | None:
    """A layer of the GeoPackage, or None if it is missing or has no features.

    `geometry` picks one geometry type out of a mixed layer (findings, LNDARE, ...).
    Layers are read-only: the GeoPackage is pipeline output, and in update mode QGIS's
    GeoPackage connection failed on attribute filters ("unable to open database file").
    """
    uri = f"{gpkg}|layername={name}"
    if geometry:
        uri += f"|geometrytype={geometry}"
    options = QgsVectorLayer.LayerOptions()
    options.forceReadOnly = True
    layer = QgsVectorLayer(uri, title, "ogr", options)
    if not layer.isValid():
        return None
    if subset:
        layer.setSubsetString(subset)
    return layer if layer.featureCount() > 0 else None


def text_format(size: float, colour: str = "#222222", bold: bool = False,
                buffer: bool = True) -> QgsTextFormat:
    fmt = QgsTextFormat()
    font = QFont(FONT)
    font.setBold(bold)
    fmt.setFont(font)
    fmt.setSize(size)
    fmt.setColor(QColor(colour))
    if buffer:
        buf = QgsTextBufferSettings()
        buf.setEnabled(True)
        buf.setSize(0.7)
        buf.setColor(QColor("white"))
        fmt.setBuffer(buf)
    return fmt


def label(layer: QgsVectorLayer, expression: str, fmt: QgsTextFormat,
          placement=None, min_scale: float | None = None) -> None:
    s = QgsPalLayerSettings()
    s.fieldName = expression
    s.isExpression = True
    s.setFormat(fmt)
    if placement is not None:
        s.placement = placement
    s.centroidInside = True
    if min_scale:
        s.scaleVisibility = True
        s.minimumScale = min_scale
    layer.setLabeling(QgsVectorLayerSimpleLabeling(s))
    layer.setLabelsEnabled(True)


def rules(items) -> QgsRuleBasedRenderer:
    """items: (legend label, filter expression, symbol)"""
    root = QgsRuleBasedRenderer.Rule(None)
    for text, expression, symbol in items:
        root.appendChild(QgsRuleBasedRenderer.Rule(symbol, 0, 0, expression, text))
    return QgsRuleBasedRenderer(root)


def style_depth_areas(layer: QgsVectorLayer, dredged: bool = False) -> None:
    outline = ({"outline_color": "#7a7a7a", "outline_width": "0.15", "outline_style": "dash"}
               if dredged else {"outline_style": "no"})
    layer.setRenderer(rules(
        (text, expr, QgsFillSymbol.createSimple({"color": colour, **outline}))
        for expr, text, colour in DEPTH_SHADES
    ))


def style_findings(layer: QgsVectorLayer, geometry: str) -> None:
    items = []
    for severity, (colour, size) in SEVERITIES.items():
        marker = QgsMarkerSymbol.createSimple({
            "name": "circle" if severity == "info" else "diamond", "color": colour,
            "outline_color": "white", "outline_width": "0.25", "size": str(size),
        })
        if geometry == "Point":
            symbol = marker
        elif geometry == "LineString":
            symbol = QgsLineSymbol.createSimple({"line_color": colour, "line_width": "0.8"})
        else:  # outline plus a marker inside the polygon
            symbol = QgsFillSymbol.createSimple(
                {"style": "no", "outline_color": colour, "outline_width": "0.6"}
            )
            centre = QgsCentroidFillSymbolLayer()
            centre.setPointOnSurface(True)
            centre.setSubSymbol(marker)
            symbol.appendSymbolLayer(centre)
        items.append((severity, f"\"severity\" = '{severity}'", symbol))
    renderer = rules(items)
    renderer.setOrderBy(QgsFeatureRequest.OrderBy([QgsFeatureRequest.OrderByClause(
        "CASE \"severity\" WHEN 'error' THEN 3 WHEN 'warning' THEN 2 ELSE 1 END", True)]))
    renderer.setOrderByEnabled(True)  # errors on top
    layer.setRenderer(renderer)
    label(layer, "CASE WHEN \"severity\" <> 'info' THEN \"check_id\" END",
          text_format(8, "#222222", bold=True))
    layer.setDisplayExpression("\"check_id\" || ' ' || \"severity\" || ': ' || \"message\"")
    layer.setMapTipTemplate(
        "<b>[% \"check_id\" %] [% \"severity\" %]</b>, [% \"cell\" %] [% \"object_class\" %] "
        "[% \"feature_ref\" %]<br>[% \"message\" %]"
    )


def band_layers(gpkg: Path, band: int) -> list[QgsVectorLayer]:
    """Chart layers of one usage band, top to bottom."""
    where = f'"band" = {band}'
    layers = []

    limits = vector(gpkg, "M_COVR", "Cell limits", subset=f'{where} AND "CATCOV" = 1')
    if limits:
        limits.setRenderer(QgsSingleSymbolRenderer(QgsFillSymbol.createSimple(
            {"style": "no", "outline_color": CELL_LIMIT, "outline_width": "0.4",
             "outline_style": "dash"})))
        label(limits, '"cell"', text_format(7, CELL_LIMIT), min_scale=CELL_LABELS_FROM)
        layers.append(limits)

    soundings = vector(gpkg, "SOUNDG", "Soundings", subset=where)
    if soundings:
        soundings.setRenderer(QgsNullSymbolRenderer())
        label(soundings, 'round("DEPTH", 1)', text_format(6.5, "#3c3c3c"),
              placement=Qgis.LabelPlacement.OverPoint)
        soundings.setScaleBasedVisibility(True)
        soundings.setMinimumScale(SOUNDINGS_FROM)
        layers.append(soundings)

    coast = vector(gpkg, "COALNE", "Coastline", subset=where)
    if coast:
        coast.setRenderer(QgsSingleSymbolRenderer(
            QgsLineSymbol.createSimple({"line_color": COAST, "line_width": "0.3"})))
        layers.append(coast)

    land = vector(gpkg, "LNDARE", "Land", geometry="Polygon", subset=where)
    if land:
        land.setRenderer(QgsSingleSymbolRenderer(QgsFillSymbol.createSimple(
            {"color": LAND, "outline_color": LAND_EDGE, "outline_width": "0.15"})))
        layers.append(land)

    for name, title in (("DRGARE", "Dredged areas"), ("DEPARE", "Depth areas")):
        layer = vector(gpkg, name, title, subset=where)
        if layer:
            style_depth_areas(layer, dredged=name == "DRGARE")
            layers.append(layer)
    return layers


def bands(gpkg: Path) -> list[int]:
    covr = vector(gpkg, "M_COVR", "M_COVR")
    if covr is None:
        return []
    return sorted({int(v) for v in covr.uniqueValues(covr.fields().indexOf("band"))},
                  reverse=True)


def build(project: QgsProject, parent: QgsLayerTreeGroup, gpkg: Path) -> dict:
    """Add the findings and one group per usage band under `parent`, top to bottom."""
    added = {"findings": [], "legend": []}
    group = parent.addGroup("QC findings")
    for geometry, title in (("Point", "Findings (points)"), ("LineString", "Findings (lines)"),
                            ("Polygon", "Findings (areas)")):
        layer = vector(gpkg, "findings", title, geometry=geometry)
        if layer:
            style_findings(layer, geometry)
            project.addMapLayer(layer, False)
            group.addLayer(layer)
            added["findings"].append(layer)
    added["legend"] += added["findings"]

    for band in bands(gpkg):
        group = parent.addGroup(f"Band {band} {BAND_NAMES.get(band, '')}".strip())
        group.setExpanded(False)
        for layer in band_layers(gpkg, band):
            project.addMapLayer(layer, False)
            group.addLayer(layer)
            # dredged areas share the depth shades; soundings are labels only
            if layer.name() not in {l.name() for l in added["legend"]} | NOT_IN_LEGEND:
                added["legend"].append(layer)
    return added


def focus_extent(gpkg: Path, crs: QgsCoordinateReferenceSystem,
                 project: QgsProject) -> QgsRectangle:
    """Extent of the most detailed band's cells, in `crs`."""
    found = bands(gpkg)
    covr = vector(gpkg, "M_COVR", "M_COVR", subset=f'"band" = {found[0]}' if found else None)
    if covr is None:
        return QgsRectangle()
    rect = QgsCoordinateTransform(covr.crs(), crs, project).transformBoundingBox(covr.extent())
    rect.scale(1.04)
    return rect


def finding_counts(gpkg: Path) -> Counter:
    layer = vector(gpkg, "findings", "findings")
    if layer is None:
        return Counter()
    request = QgsFeatureRequest().setFlags(QgsFeatureRequest.NoGeometry)
    return Counter(f["severity"] for f in layer.getFeatures(request))


# --------------------------------------------------------------------------- print layout


def grid_step(width_deg: float) -> float:
    """A round lat/lon interval giving about five grid lines."""
    for minutes in (1, 2, 5, 10, 15, 20, 30, 60, 120, 300, 600):
        if width_deg * 60 / minutes <= 6:
            return minutes / 60
    return 10.0


def add_layout(project: QgsProject, gpkg: Path, extent: QgsRectangle, legend_layers: list,
               title: str) -> QgsPrintLayout:
    layout = QgsPrintLayout(project)
    layout.initializeDefaults()
    layout.setName("ENC QC map")
    layout.pageCollection().page(0).setPageSize("A4", QgsLayoutItemPage.Orientation.Landscape)

    counts = finding_counts(gpkg)
    cells = vector(gpkg, "M_COVR", "M_COVR")
    n_cells = len(cells.uniqueValues(cells.fields().indexOf("cell"))) if cells else 0
    totals = ", ".join(
        f"{n} {s}" if n == 1 or s == "info" else f"{n} {s}s"
        for s, n in ((s, counts.get(s, 0)) for s in ("error", "warning", "info"))
    )
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def text(value: str, fmt: QgsTextFormat, x: float, y: float, w: float, h: float):
        item = QgsLayoutItemLabel(layout)
        item.setText(value)
        item.setTextFormat(fmt)
        layout.addLayoutItem(item)
        item.attemptMove(QgsLayoutPoint(x, y))
        item.attemptResize(QgsLayoutSize(w, h))
        return item

    text(title, text_format(16, bold=True, buffer=False), 10, 6, 200, 9)
    text(f"{n_cells} cells read · findings: {totals} · {today}",
         text_format(9, "#444444", buffer=False), 10, 15, 200, 6)

    item = QgsLayoutItemMap(layout)
    item.setCrs(project.crs())
    layout.addLayoutItem(item)
    item.attemptMove(QgsLayoutPoint(14, 24))
    item.attemptResize(QgsLayoutSize(204, 166))
    item.zoomToExtent(extent)
    item.setFrameEnabled(True)

    to_wgs84 = QgsCoordinateTransform(project.crs(), QgsCoordinateReferenceSystem("EPSG:4326"),
                                      project)
    step = grid_step(to_wgs84.transformBoundingBox(item.extent()).width())
    grid = QgsLayoutItemMapGrid("Latitude / longitude", item)
    grid.setCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
    grid.setIntervalX(step)
    grid.setIntervalY(step)
    grid.setGridLineColor(QColor(60, 60, 60, 70))
    grid.setGridLineWidth(0.1)
    grid.setFrameStyle(QgsLayoutItemMapGrid.FrameStyle.Zebra)
    grid.setFrameWidth(1.2)
    grid.setAnnotationEnabled(True)
    grid.setAnnotationFormat(QgsLayoutItemMapGrid.AnnotationFormat.DegreeMinute)
    grid.setAnnotationPrecision(0)
    grid.setAnnotationTextFormat(text_format(6.5, "#333333", buffer=False))
    for side in (QgsLayoutItemMapGrid.BorderSide.Right, QgsLayoutItemMapGrid.BorderSide.Top):
        grid.setAnnotationDisplay(QgsLayoutItemMapGrid.DisplayMode.HideAll, side)
    grid.setAnnotationDirection(QgsLayoutItemMapGrid.AnnotationDirection.Vertical,
                                QgsLayoutItemMapGrid.BorderSide.Left)
    item.grids().addGrid(grid)

    legend = QgsLayoutItemLegend(layout)
    legend.setTitle("Legend")
    legend.setLinkedMap(item)
    legend.setAutoUpdateModel(False)
    root = legend.model().rootGroup()
    root.removeAllChildren()
    for layer in legend_layers:
        root.addLayer(layer)
    layout.addLayoutItem(legend)
    legend.attemptMove(QgsLayoutPoint(226, 24))
    legend.adjustBoxSize()

    bar = QgsLayoutItemScaleBar(layout)
    bar.setLinkedMap(item)
    bar.setStyle("Single Box")
    bar.applyDefaultSize(Qgis.DistanceUnit.NauticalMiles)
    bar.setUnitLabel("NM")
    bar.setTextFormat(text_format(7, buffer=False))
    layout.addLayoutItem(bar)
    bar.attemptMove(QgsLayoutPoint(14, 194))

    text("Most detailed usage band drawn on top. Depth areas shaded by DRVAL1; dredged "
         "areas use the same shades with a dashed outline. Area findings are marked at a "
         "point inside the area.\n\n"
         "Not for navigation. Chart data: NOAA Office of Coast Survey. Map: enc-qc + QGIS.",
         text_format(7, "#444444", buffer=False), 226, 168, 64, 30)

    project.layoutManager().addLayout(layout)
    return layout


# --------------------------------------------------------------------------- entry points


def load_in_qgis(gpkg: Path | None = None) -> None:
    """Inside QGIS: add (or replace) the `enc-qc` group in the open project and zoom to it."""
    from qgis.PyQt.QtWidgets import QFileDialog
    from qgis.utils import iface

    if gpkg is None:
        here = globals().get("__file__")
        candidate = Path(here).resolve().parents[1] / "output" / "enc.gpkg" if here else None
        if candidate and candidate.exists():
            gpkg = candidate
        else:
            chosen, _ = QFileDialog.getOpenFileName(
                iface.mainWindow(), "Open the enc-qc GeoPackage", "", "GeoPackage (*.gpkg)")
            if not chosen:
                return
            gpkg = Path(chosen)

    project = QgsProject.instance()
    root = project.layerTreeRoot()
    old = root.findGroup(GROUP)
    if old is not None:
        project.removeMapLayers([node.layerId() for node in old.findLayers()])
        root.removeChildNode(old)
    if not project.mapLayers():
        project.setCrs(QgsCoordinateReferenceSystem(CHART_CRS))
    build(project, root.insertGroup(0, GROUP), gpkg)

    canvas = iface.mapCanvas()
    canvas.setExtent(focus_extent(gpkg, canvas.mapSettings().destinationCrs(), project))
    canvas.refresh()
    iface.messageBar().pushInfo(GROUP, f"Loaded {gpkg.name}. Not for navigation.")


def main(argv: list[str] | None = None) -> int:
    """Outside QGIS: write a .qgz project and a PNG map from the GeoPackage."""
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--gpkg", type=Path, default=root / "output" / "enc.gpkg")
    parser.add_argument("--project", type=Path, default=root / "output" / "enc_qc.qgz")
    parser.add_argument("--png", type=Path, default=root / "output" / "enc_qc_map.png",
                        help="map image; pass an empty string to skip")
    parser.add_argument("--dpi", type=int, default=110)
    parser.add_argument("--title", default="ENC QC findings")
    args = parser.parse_args(argv)
    if not args.gpkg.exists():
        print(f"{args.gpkg} not found; run `enc-qc read` and `enc-qc check` first",
              file=sys.stderr)
        return 2

    if sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")  # e.g. CI; Windows needs no flag
    if os.environ.get("QGIS_PREFIX_PATH"):
        QgsApplication.setPrefixPath(os.environ["QGIS_PREFIX_PATH"], True)
    app = QgsApplication([], False)
    app.initQgis()
    project = QgsProject.instance()
    try:
        gpkg = args.gpkg.resolve()
        project.setTitle(args.title)
        project.setCrs(QgsCoordinateReferenceSystem(CHART_CRS))
        added = build(project, project.layerTreeRoot(), gpkg)
        if not added["findings"]:
            print(f"no findings layer in {gpkg}; run `enc-qc check` first", file=sys.stderr)
        extent = focus_extent(gpkg, project.crs(), project)
        project.viewSettings().setDefaultViewExtent(
            QgsReferencedRectangle(extent, project.crs()))
        layout = add_layout(project, gpkg, extent, added["legend"], args.title)

        args.project.parent.mkdir(parents=True, exist_ok=True)
        if not project.write(str(args.project.resolve())):
            print(f"could not write {args.project}: {project.error()}", file=sys.stderr)
            return 1
        print(f"{args.project} ({len(project.mapLayers())} layers)")
        if str(args.png) not in ("", "."):
            settings = QgsLayoutExporter.ImageExportSettings()
            settings.dpi = args.dpi
            settings.exportMetadata = False
            result = QgsLayoutExporter(layout).exportToImage(str(args.png.resolve()), settings)
            if result != QgsLayoutExporter.ExportResult.Success:
                print(f"could not write {args.png} (result {result})", file=sys.stderr)
                return 1
            print(args.png)
        return 0
    finally:
        project.clear()
        app.exitQgis()


if __name__ == "__main__":
    sys.exit(main())
elif __name__ == "__console__":  # QGIS Python console, "Run Script"
    load_in_qgis()
