#!/usr/bin/env python3
"""GIS preflight: find what will break before loading a shapefile or CSV into SQL Server.

The input file is only ever read. Results go to a separate output folder.
Exit codes: 0 = ready, 1 = problems found, 2 = could not run.
"""
import argparse
import csv
import html
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

import pyogrio
import shapely
from pyproj import CRS, Transformer
from pyproj.exceptions import CRSError

INT_RANGES = {
    "tinyint": (0, 255),
    "smallint": (-2**15, 2**15 - 1),
    "int": (-2**31, 2**31 - 1),
    "bigint": (-2**63, 2**63 - 1),
}
TYPE_RE = re.compile(r"^\s*(\w+)\s*(?:\(\s*(max|\d+)\s*(?:,\s*(\d+)\s*)?\))?\s*$", re.I)
KNOWN_TYPES = set(INT_RANGES) | {
    "nvarchar", "nchar", "varchar", "char", "decimal", "numeric",
    "float", "real", "bit", "date", "datetime", "datetime2",
}


class PreflightError(Exception):
    """The check could not run at all."""


# ---------- reading ----------

def is_blank(value):
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    try:
        return bool(value != value)  # NaN and NaT are not equal to themselves
    except (TypeError, ValueError):
        return False


def read_csv(path, args, notes):
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
        notes.append("The file is not UTF-8. It was read as Windows-1252; check accented characters.")
    reader = csv.reader(text.splitlines(keepends=True))
    header = next(reader, None)
    if not header:
        raise PreflightError("The CSV is empty.")
    header = [h.strip() for h in header]
    repeated = [h for h, n in Counter(header).items() if n > 1]
    if repeated:
        raise PreflightError(f"Repeated column names: {', '.join(repeated)}")

    rows, geoms, issues = [], [], defaultdict(list)
    for cells in reader:
        if not cells:
            continue
        i = len(rows)
        if len(cells) != len(header):
            issues[i].append(("column_count", "", f"has {len(cells)} columns, expected {len(header)}"))
        rows.append(dict(zip(header, cells + [""] * (len(header) - len(cells)))))

    for name in (args.wkt, args.x, args.y):
        if name and name not in header:
            raise PreflightError(f"Column '{name}' is not in the CSV.")
    if args.wkt:
        for i, row in enumerate(rows):
            value, geom = row[args.wkt], None
            if value.strip():
                try:
                    geom = shapely.from_wkt(value)
                except shapely.errors.ShapelyError:
                    issues[i].append(("bad_wkt", args.wkt, "geometry text could not be read"))
            geoms.append(geom)
    elif args.x and args.y:
        for i, row in enumerate(rows):
            geom = None
            if row[args.x].strip() or row[args.y].strip():
                try:
                    geom = shapely.Point(float(row[args.x]), float(row[args.y]))
                except ValueError:
                    issues[i].append(("bad_xy", f"{args.x}/{args.y}", "coordinates are not both numbers"))
            geoms.append(geom)
    else:
        geoms = None
        notes.append("No geometry columns were named, so only the table was checked.")
    return header, rows, geoms, None, issues


def read_shapefile(path, notes):
    missing = [ext for ext in (".shx", ".dbf")
               if not any(p.suffix.lower() == ext and p.stem == path.stem for p in path.parent.iterdir())]
    if missing:
        raise PreflightError(f"The shapefile is incomplete. Missing: {', '.join(missing)}")
    frame = pyogrio.read_dataframe(path)
    fields = [c for c in frame.columns if c != "geometry"]
    columns = [frame[c].astype(object).tolist() for c in fields]
    rows = [dict(zip(fields, values)) for values in zip(*columns)] if fields else [{} for _ in range(len(frame))]
    geoms = list(frame.geometry) if "geometry" in frame.columns else [None] * len(frame)
    return fields, rows, geoms, getattr(frame, "crs", None), defaultdict(list)


# ---------- value checks ----------

def parse_type(text):
    match = TYPE_RE.match(str(text))
    if not match or match.group(1).lower() not in KNOWN_TYPES:
        raise PreflightError(f"Unsupported SQL type in schema: {text!r}")
    base, size, scale = match.group(1).lower(), match.group(2), match.group(3)
    if base in ("decimal", "numeric"):
        return base, int(size or 18), int(scale or 0)
    if base in ("nvarchar", "nchar", "varchar", "char"):
        return base, None if (size or "").lower() == "max" else int(size or 1), None
    return base, None, None


def to_decimal(value):
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def as_date(value):
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    try:
        return datetime.fromisoformat(str(value).strip()).replace(tzinfo=None)
    except ValueError:
        return None


def check_value(value, sql_type):
    """Return (code, message, is_error), or None when the value fits."""
    base, size, scale = sql_type
    if base in ("nvarchar", "nchar", "varchar", "char"):
        text = str(value)
        # nvarchar(n) counts UTF-16 units; varchar(n) counts bytes in the column's code page
        length = (len(text.encode("utf-16-le")) // 2 if base.startswith("n")
                  else len(text.encode("cp1252", errors="replace")))
        if size is not None and length > size:
            return "too_long", f"is {length} long, limit is {size}", True
        if not base.startswith("n") and text.encode("cp1252", errors="replace").decode("cp1252", errors="replace") != text:
            return "lost_characters", f"has characters {base} may not store", False
        return None
    if base == "bit":
        ok = str(value).strip().lower() in ("0", "1", "true", "false", "0.0", "1.0")
        return None if ok else ("wrong_type", "is not a bit (0/1)", True)
    if base in ("date", "datetime", "datetime2"):
        parsed = as_date(value)
        if parsed is None:
            return "wrong_type", "is not a YYYY-MM-DD date", True
        if base == "datetime" and parsed.year < 1753:
            return "out_of_range", "is before 1753, the earliest datetime", True
        return None
    number = to_decimal(value)
    if number is None:
        return "wrong_type", f"is not a number ({base})", True
    if base in INT_RANGES:
        if number != number.to_integral_value():
            return "wrong_type", f"is not a whole number ({base})", True
        low, high = INT_RANGES[base]
        return None if low <= number <= high else ("out_of_range", f"is outside the {base} range", True)
    if base in ("decimal", "numeric"):
        try:
            rounded = round(number, scale)
        except InvalidOperation:
            return "out_of_range", f"does not fit {base}({size},{scale})", True
        if abs(rounded) >= Decimal(10) ** (size - scale):
            return "out_of_range", f"does not fit {base}({size},{scale})", True
        if rounded != number:
            return "rounded", f"will be rounded to {scale} decimal places", False
    return None


def compare_key(value):
    """Match values as SQL Server's default collation usually does (case and trailing spaces ignored)."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).rstrip(" ").casefold()


# ---------- main check ----------

def load_schema(path):
    if not path:
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        fields = data["fields"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise PreflightError(f"Could not read the schema file: {exc}")
    return {name: {"source": spec.get("source", name), "type": parse_type(spec["type"]),
                   "label": spec["type"], "nullable": spec.get("nullable", True),
                   "unique": spec.get("unique", False)}
            for name, spec in fields.items()}


def resolve_crs(file_crs, args, blockers, warnings):
    if file_crs is None and args.source_srid:
        file_crs = CRS.from_epsg(args.source_srid)
        warnings.append(f"The coordinate system was not in the file. EPSG:{args.source_srid} came from you.")
    elif file_crs is not None and args.source_srid:
        warnings.append("The file has its own coordinate system, so --source-srid was ignored.")
    if file_crs is None:
        blockers.append("No coordinate system. Find out what the data uses; do not guess. Then pass --source-srid.")
        return None
    crs = CRS.from_user_input(file_crs)
    if args.expect_srid:
        wanted = CRS.from_epsg(args.expect_srid)
        if crs.to_epsg() != args.expect_srid and not crs.equals(wanted, ignore_axis_order=True):
            if crs.to_epsg(min_confidence=20) == args.expect_srid:
                warnings.append(f"The coordinate system '{crs.name}' looks like EPSG:{args.expect_srid}, "
                                "but is not an exact match. Confirm it.")
            else:
                blockers.append(f"Coordinate system is '{crs.name}', but EPSG:{args.expect_srid} is expected. "
                                "Reproject the data; relabeling it is not enough.")
    return crs


def expected_area(crs):
    """Rough bounds where this coordinate system is meant to be used, padded by 10%."""
    area = crs.area_of_use if crs else None
    if area is None or area.west > area.east:
        return None
    try:
        west, south, east, north = Transformer.from_crs(4326, crs, always_xy=True).transform_bounds(*area.bounds)
    except Exception:
        return None
    if not all(abs(v) < float("inf") for v in (west, south, east, north)):
        return None
    px, py = (east - west) * 0.1, (north - south) * 0.1
    return shapely.box(west - px, south - py, east + px, north + py)


def check_geometry(geoms, crs, issues, warned):
    kinds, seen = Counter(), defaultdict(list)
    area = expected_area(crs)
    for i, geom in enumerate(geoms):
        if any(code in ("bad_wkt", "bad_xy") for code, _, _ in issues[i]):
            continue
        if geom is None or geom.is_empty:
            issues[i].append(("no_geometry", "geometry", "is missing or empty"))
            continue
        kinds[geom.geom_type.replace("Multi", "")] += 1
        if not all(abs(v) < float("inf") for v in geom.bounds):
            issues[i].append(("bad_coordinates", "geometry", "has coordinates that are not real numbers"))
            continue
        if not geom.is_valid:
            issues[i].append(("invalid_geometry", "geometry", shapely.is_valid_reason(geom)))
        x1, y1, x2, y2 = geom.bounds
        if crs and crs.is_geographic and crs.axis_info and crs.axis_info[0].unit_name == "degree" and (
                x1 < -180 or x2 > 180 or y1 < -90 or y2 > 90):
            issues[i].append(("bad_coordinates", "geometry", "is outside valid longitude/latitude"))
        elif area is not None and geom.is_valid and not geom.intersects(area):
            warned[i].append(("outside_area", "geometry", "is far outside where this coordinate system is used"))
        seen[shapely.normalize(geom).wkb].append(i)
    for group in seen.values():
        if len(group) > 1:
            for i in group:
                warned[i].append(("same_shape", "geometry", f"{len(group)} records share this exact shape"))
    return kinds


def check_unique(rows, column, label, issues):
    groups, blanks = defaultdict(list), []
    for i, row in enumerate(rows):
        if is_blank(row[column]):
            blanks.append(i)
        else:
            groups[compare_key(row[column])].append(i)
    for group in groups.values():
        if len(group) > 1:
            numbers = ", ".join(str(i + 1) for i in group[:5]) + ("..." if len(group) > 5 else "")
            for i in group:
                issues[i].append(("duplicate", label, f"'{rows[i][column]}' is repeated in records {numbers}"))
    return blanks


def run(args):
    path = Path(args.input)
    if not path.is_file():
        raise PreflightError(f"File not found: {path}")
    if bool(args.x) != bool(args.y):
        raise PreflightError("Use --x and --y together.")
    if args.wkt and args.x:
        raise PreflightError("Use either --wkt or --x/--y, not both.")
    schema = load_schema(args.schema)
    blockers, warnings = [], []
    kind = path.suffix.lower()
    if kind == ".csv":
        columns, rows, geoms, crs, issues = read_csv(path, args, warnings)
    elif kind == ".shp":
        columns, rows, geoms, crs, issues = read_shapefile(path, warnings)
    else:
        raise PreflightError("Only .shp and .csv files are supported.")
    warned = defaultdict(list)
    if not rows:
        blockers.append("The file has no records.")

    kinds = Counter()
    if geoms is not None:
        crs = resolve_crs(crs, args, blockers, warnings)
        kinds = check_geometry(geoms, crs, issues, warned)
        if len(kinds) > 1:
            warnings.append("Mixed geometry types: " + ", ".join(f"{k} ({n})" for k, n in kinds.items()))

    unique_done = set()
    for target, spec in schema.items():
        source = spec["source"]
        if source not in columns:
            hint = next((c for c in columns if c.casefold() == source[:10].casefold()
                         or c.casefold() == source.casefold()), None)
            message = f"Column '{source}' (for {target}) is not in the file."
            if hint:
                message += f" Did you mean '{hint}'? Shapefiles cut names to 10 characters."
            (warnings if spec["nullable"] and not spec["unique"] else blockers).append(message)
            continue
        for i, row in enumerate(rows):
            if any(code == "column_count" for code, _, _ in issues[i]):
                continue  # its values may be in the wrong columns
            value = row[source]
            if is_blank(value):
                if not spec["nullable"]:
                    issues[i].append(("missing_value", target, "is blank but required"))
                continue
            found = check_value(value, spec["type"])
            if found:
                code, message, is_error = found
                shown = str(value) if len(str(value)) <= 40 else str(value)[:37] + "..."
                (issues if is_error else warned)[i].append((code, target, f"'{shown}' {message}"))
        if spec["unique"]:
            unique_done.add(source)
            blanks = check_unique(rows, source, target, issues)
            if spec["nullable"] and len(blanks) > 1:
                for i in blanks:
                    issues[i].append(("duplicate", target, "is blank; a UNIQUE column allows only one blank"))

    if args.id_field:
        if args.id_field not in columns:
            raise PreflightError(f"ID column '{args.id_field}' is not in the file. Columns: {', '.join(columns)}")
        if args.id_field not in unique_done:
            for i in check_unique(rows, args.id_field, args.id_field, issues):
                issues[i].append(("missing_value", args.id_field, "is blank but identifies the record"))
    if not schema:
        warnings.append("No schema was given, so text lengths, data types, and required fields were not checked.")

    held = sorted(i for i in range(len(rows)) if issues[i])
    return {"file": path.name, "rows": rows, "columns": columns, "total": len(rows), "held": held,
            "passing": len(rows) - len(held), "issues": issues, "warned": warned, "blockers": blockers,
            "warnings": warnings, "kinds": kinds, "crs": crs.name if geoms is not None and crs else None,
            "id_field": args.id_field, "ready": not blockers and not held}


# ---------- output ----------

LABELS = {
    "column_count": "Wrong number of columns", "bad_wkt": "Unreadable geometry text",
    "bad_xy": "Unreadable coordinates", "no_geometry": "Missing or empty geometry",
    "bad_coordinates": "Impossible coordinates", "invalid_geometry": "Invalid geometry",
    "outside_area": "Far outside the expected area", "same_shape": "Identical shapes",
    "missing_value": "Required value is blank", "duplicate": "Duplicate value",
    "too_long": "Text too long", "wrong_type": "Wrong data type", "out_of_range": "Number or date out of range",
    "rounded": "Will be rounded", "lost_characters": "Characters may be lost",
}


def count_codes(found):
    counts = Counter()
    for items in found.values():
        counts.update({code for code, _, _ in items})
    return counts


def verdict(result):
    if result["blockers"]:
        return "Not ready: fix the whole-file problems first"
    if result["held"]:
        return f"{result['passing']:,} of {result['total']:,} records passed; {len(result['held']):,} need attention"
    return f"All {result['total']:,} records passed"


def write_outputs(result, folder):
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / "held_records.csv", "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(["record", "reasons"] + result["columns"])
        for i in result["held"]:
            reasons = "; ".join(f"{LABELS[c]}: {f} {m}".replace("  ", " ") for c, f, m in result["issues"][i])
            writer.writerow([i + 1, reasons] + ["" if is_blank(result["rows"][i][c]) else result["rows"][i][c]
                                                for c in result["columns"]])

    esc = lambda value: html.escape(str(value))

    def table(head, body):
        if not body:
            return "<p>None found.</p>"
        cells = "".join("<tr>" + "".join(f"<td>{esc(c)}</td>" for c in row) + "</tr>" for row in body)
        return ("<div class=scroll><table><thead><tr>" + "".join(f"<th>{esc(h)}</th>" for h in head)
                + f"</tr></thead><tbody>{cells}</tbody></table></div>")

    def bullets(items):
        return "<ul>" + "".join(f"<li>{esc(x)}</li>" for x in items) + "</ul>" if items else "<p>None found.</p>"

    def details(found, limit=200):
        body, extra = [], 0
        for i in sorted(found):
            for code, field, message in found[i]:
                if len(body) >= limit:
                    extra += 1
                    continue
                ident = result["rows"][i].get(result["id_field"], "") if result["id_field"] else ""
                body.append([i + 1, "" if is_blank(ident) else ident, LABELS[code], field, message])
        note = f"<p>{extra:,} more not shown here.</p>" if extra else ""
        return table(["Record", "ID", "Problem", "Field", "Detail"], body) + note

    summary = lambda found: table(["Problem", "Records"],
                                  [[LABELS[c], f"{n:,}"] for c, n in count_codes(found).most_common()])
    state = "ok" if result["ready"] else "bad"
    page = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Preflight report: {esc(result['file'])}</title>
<style>
body{{font:16px/1.5 system-ui,sans-serif;color:#1d2733;background:#fff;max-width:900px;margin:0 auto;padding:32px 20px}}
h1{{font-size:1.6rem;margin:0 0 4px}} h2{{font-size:1.15rem;margin:32px 0 8px}}
.verdict{{padding:14px 16px;border-left:5px solid;font-weight:600;margin:20px 0}}
.ok{{border-color:#1b7f4b;background:#eaf6ef}} .bad{{border-color:#b3401f;background:#fcf0eb}}
.scroll{{overflow-x:auto}} table{{border-collapse:collapse;width:100%;font-size:.93rem}}
th,td{{text-align:left;padding:7px 10px;border-bottom:1px solid #dde3e9;vertical-align:top}} th{{background:#f3f6f8}}
</style></head><body>
<h1>Preflight report</h1>
<div>{esc(result['file'])} &middot; checked {date.today().isoformat()}</div>
<div class="verdict {state}">{esc(verdict(result))}</div>
{table(["Records", "Passed", "Need attention", "Coordinate system"],
       [[f"{result['total']:,}", f"{result['passing']:,}", f"{len(result['held']):,}", result['crs'] or 'None']])}
<h2>Whole-file problems</h2>{bullets(result['blockers'])}
<h2>Why records need attention</h2>{summary(result['issues'])}
<p>A record can have more than one problem, so these can add up to more than the total.</p>
<h2>Worth a look</h2>{bullets(result['warnings'])}{summary(result['warned']) if any(result['warned'].values()) else ''}
<h2>Record details</h2>{details(result['issues'])}
<h2>Warning details</h2>{details(result['warned'])}
<p>The source file was not changed. This report checks the listed rules only; a test load into SQL Server is still needed.</p>
</body></html>"""
    (folder / "report.html").write_text(page, encoding="utf-8")


def build_parser():
    p = argparse.ArgumentParser(description="Check a shapefile or CSV before loading it into SQL Server.")
    p.add_argument("input", help="path to a .shp or .csv file")
    p.add_argument("--schema", help="JSON file describing the target table")
    p.add_argument("--id-field", help="column that must be filled in and unique")
    p.add_argument("--expect-srid", type=int, help="EPSG code the target table uses, such as 2276")
    p.add_argument("--source-srid", type=int, help="EPSG code of the data, if the file does not say")
    p.add_argument("--x", help="CSV column with X or longitude")
    p.add_argument("--y", help="CSV column with Y or latitude")
    p.add_argument("--wkt", help="CSV column with WKT geometry")
    p.add_argument("--out", default="preflight_output", help="output folder (default: preflight_output)")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        result = run(args)
        write_outputs(result, Path(args.out))
    except (PreflightError, CRSError, OSError, csv.Error, pyogrio.errors.DataSourceError) as exc:
        print(f"Could not run: {exc}", file=sys.stderr)
        return 2
    print(verdict(result))
    for item in result["blockers"]:
        print(f"  STOP  {item}")
    for code, n in count_codes(result["issues"]).most_common():
        print(f"  {n:>6,}  {LABELS[code]}")
    for item in result["warnings"]:
        print(f"  NOTE  {item}")
    print(f"Report: {Path(args.out) / 'report.html'}")
    return 0 if result["ready"] else 1


if __name__ == "__main__":
    sys.exit(main())
