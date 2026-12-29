"""Create made-up parcel data with deliberate errors. No real properties or owners."""
import csv
from pathlib import Path

import geopandas as gpd
from shapely.geometry import Polygon, box

HERE = Path(__file__).parent / "sample"


def records():
    """20 parcels in EPSG:2276 (Texas North Central, US feet). Records 1-12 are clean."""
    rows = []
    for i in range(20):
        x, y = 2_480_000 + (i % 5) * 120, 6_970_000 + (i // 5) * 160
        rows.append({"PARCEL_ID": f"P{i + 1:04d}", "OWNER": f"Sample Owner {i + 1}", "ACRES": "0.44",
                     "YEAR_BUILT": str(1990 + i), "geometry": box(x, y, x + 120, y + 160)})
    rows[12]["PARCEL_ID"] = "P0014"                       # 13: same ID as 14
    x, y = 2_480_000, 6_970_800
    rows[14]["geometry"] = Polygon([(x, y), (x + 100, y + 100), (x + 100, y), (x, y + 100)])  # 15: bow-tie
    rows[15]["geometry"] = None                           # 16: no geometry
    rows[16]["OWNER"] = "An Owner Name That Is Much Longer Than The Column Allows"  # 17: too long
    rows[17]["PARCEL_ID"] = ""                            # 18: required value blank
    rows[18]["YEAR_BUILT"] = "99999"                      # 19: too big for smallint
    rows[19]["ACRES"] = "123456.5"                        # 20: does not fit decimal(6,2)
    return rows


def main():
    HERE.mkdir(exist_ok=True)
    rows = records()
    with open(HERE / "parcels.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["PARCEL_ID", "OWNER", "ACRES", "YEAR_BUILT", "WKT"])
        for r in rows:
            writer.writerow([r["PARCEL_ID"], r["OWNER"], r["ACRES"], r["YEAR_BUILT"],
                             r["geometry"].wkt if r["geometry"] else ""])
    frame = gpd.GeoDataFrame(rows, geometry="geometry", crs=2276)
    frame["PARCEL_ID"] = frame["PARCEL_ID"].replace("", None)
    frame["ACRES"] = frame["ACRES"].astype(float)
    frame["YEAR_BUILT"] = frame["YEAR_BUILT"].astype(int)
    frame.to_file(HERE / "parcels.shp")


if __name__ == "__main__":
    main()
