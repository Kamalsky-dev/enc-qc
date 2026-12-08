"""Step 1: parse the NOAA ENC Product Catalog, download changed cells, write manifest.csv.

Catalog: linked from https://charts.noaa.gov/ENCs/ENCs.shtml
Cell zips: https://www.charts.noaa.gov/ENCs/<CELL>.zip
Keep each cell's .000 and update files in one folder so GDAL applies the updates.
"""
