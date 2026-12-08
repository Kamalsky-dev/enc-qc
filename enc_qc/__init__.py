"""enc-qc: automated quality checks for IHO S-57 ENCs. Not for navigation."""

import os

# GDAL reads this when an S-57 file is opened, so it must be set before any read.
# UPDATES=APPLY merges .001, .002, ... update files found next to the .000 base cell.
# ADD_SOUNDG_DEPTH only works together with SPLIT_MULTIPOINT.
os.environ.setdefault(
    "OGR_S57_OPTIONS",
    "UPDATES=APPLY,SPLIT_MULTIPOINT=ON,ADD_SOUNDG_DEPTH=ON",
)

__version__ = "0.1.0"
