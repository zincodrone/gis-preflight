import hashlib
from pathlib import Path

import pytest

import make_sample
import preflight

HERE = Path(__file__).parent
SCHEMA = str(HERE / "sample" / "schema.json")
EXPECTED = {13: "duplicate", 14: "duplicate", 15: "invalid_geometry", 16: "no_geometry",
            17: "too_long", 18: "missing_value", 19: "out_of_range", 20: "out_of_range"}


@pytest.fixture(scope="module", autouse=True)
def sample():
    make_sample.main()


def check(*argv):
    return preflight.run(preflight.build_parser().parse_args([str(a) for a in argv]))


def found(result):
    return {i + 1: result["issues"][i][0][0] for i in result["held"]}


def test_shapefile_finds_exactly_the_planted_errors():
    result = check(HERE / "sample/parcels.shp", "--schema", SCHEMA, "--expect-srid", 2276)
    assert found(result) == EXPECTED
    assert all(len(result["issues"][i]) == 1 for i in result["held"])
    assert result["passing"] == 12 and not result["blockers"]


def test_csv_finds_exactly_the_planted_errors():
    result = check(HERE / "sample/parcels.csv", "--wkt", "WKT", "--source-srid", 2276,
                   "--expect-srid", 2276, "--schema", SCHEMA)
    assert found(result) == EXPECTED and not result["blockers"]


def test_wrong_and_missing_coordinate_systems_stop_the_load(tmp_path):
    assert "Reproject" in check(HERE / "sample/parcels.shp", "--expect-srid", 3857)["blockers"][0]
    for part in ("shp", "shx", "dbf"):
        (tmp_path / f"p.{part}").write_bytes((HERE / f"sample/parcels.{part}").read_bytes())
    assert "No coordinate system" in check(tmp_path / "p.shp")["blockers"][0]


def test_incomplete_shapefile(tmp_path):
    (tmp_path / "p.shp").write_bytes((HERE / "sample/parcels.shp").read_bytes())
    with pytest.raises(preflight.PreflightError, match="incomplete"):
        check(tmp_path / "p.shp")


def test_messy_csv(tmp_path):
    f = tmp_path / "m.csv"
    f.write_text('ID,X,Y\nA1,-97,32\na1 ,-97.1,32\nB,200,32\nC,abc,32\nD,-97\n"E\nE",-97.2,32\nF,,\n')
    result = check(f, "--id-field", "ID", "--x", "X", "--y", "Y", "--source-srid", 4326)
    codes = {i + 1: {c for c, _, _ in result["issues"][i]} for i in result["held"]}
    assert codes[1] == codes[2] == {"duplicate"}
    assert codes[3] == {"bad_coordinates"} and codes[4] == {"bad_xy"}
    assert "column_count" in codes[5] and codes[7] == {"no_geometry"}
    assert 6 not in codes and result["total"] == 7


def test_wrong_place_is_a_warning(tmp_path):
    f = tmp_path / "w.csv"
    f.write_text("ID,X,Y\n1,-97,32\n")  # degrees labeled as Texas feet
    result = check(f, "--x", "X", "--y", "Y", "--source-srid", 2276)
    assert result["warned"][0][0][0] == "outside_area"


@pytest.mark.parametrize("value,sql,code", [
    ("5", "int", None), (5.0, "int", None), ("5.5", "int", "wrong_type"), ("abc", "float", "wrong_type"),
    ("2147483648", "int", "out_of_range"), ("nan", "float", "wrong_type"),
    ("999.999", "decimal(5,2)", "out_of_range"), ("1.239", "decimal(5,2)", "rounded"),
    ("9" * 40, "decimal(38,2)", "out_of_range"),
    ("é" * 5, "nvarchar(5)", None), ("😀", "nvarchar(1)", "too_long"), ("x" * 9999, "nvarchar(max)", None),
    ("Ж", "varchar(5)", "lost_characters"), ("1700-01-01", "datetime", "out_of_range"),
    ("1700-01-01", "date", None), ("13/45/2020", "date", "wrong_type"), ("yes", "bit", "wrong_type"),
])
def test_values(value, sql, code):
    result = preflight.check_value(value, preflight.parse_type(sql))
    assert (result[0] if result else None) == code


def test_source_unchanged_and_report_is_escaped(tmp_path):
    f = tmp_path / "x.csv"
    f.write_text("ID\n<script>alert(1)</script>\n<script>alert(1)</script>\n")
    before = hashlib.sha256(f.read_bytes()).digest()
    assert preflight.main([str(f), "--id-field", "ID", "--out", str(tmp_path / "out")]) == 1
    assert hashlib.sha256(f.read_bytes()).digest() == before
    assert "<script>" not in (tmp_path / "out/report.html").read_text()


def test_bad_input_exits_cleanly(tmp_path):
    assert preflight.main([str(tmp_path / "nope.shp")]) == 2
