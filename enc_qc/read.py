"""Step 2: read S-57 cells (updates applied) into GeoDataFrames and write output/enc.gpkg.

One layer per object class, plus a `cell` column. Data is WGS 84 lon/lat; reproject with
gdf.estimate_utm_crs() before measuring areas or applying metric tolerances.
"""

import enc_qc  # noqa: F401  (sets OGR_S57_OPTIONS before any S-57 file is opened)
