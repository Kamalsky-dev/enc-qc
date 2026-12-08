"""Step 3: QC checks C1-C7. One function per check.

Every check returns a GeoDataFrame with FINDING_COLUMNS.
"""

FINDING_COLUMNS = [
    "check_id",
    "severity",
    "cell",
    "object_class",
    "feature_ref",
    "message",
    "geometry",
]

SEVERITIES = ("error", "warning", "info")
