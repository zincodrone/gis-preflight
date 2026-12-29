# GIS Preflight

Checks a shapefile or CSV for problems before you load it into SQL Server. It reads your file and never changes it.

## Set up

You need Python 3.11 or newer. ArcGIS is not required.

```
python -m pip install -r requirements.txt
```

## Try the sample

The sample is made-up parcel data: 20 records, 8 with deliberate errors.

```
python preflight.py sample/parcels.shp --schema sample/schema.json --expect-srid 2276
```

Open `preflight_output/report.html` to see the results. `held_records.csv` lists each record that needs attention and why.

## Check your own data

```
python preflight.py parcels.shp --id-field PARCEL_ID --expect-srid 2276
python preflight.py wells.csv --x LON --y LAT --source-srid 4326
python preflight.py lots.csv --wkt SHAPE --source-srid 2276
```

Results go to `preflight_output` and replace the last run. Use `--out` to choose another folder.

To check lengths, types, and required fields, describe your table in a JSON file:

```json
{"fields": {
  "PARCEL_ID": {"source": "PIN", "type": "varchar(10)", "nullable": false, "unique": true},
  "ACRES": {"type": "decimal(6,2)"}
}}
```

`source` is the column name in your file. Leave it out if the names match.

## What it checks

- Missing or wrong coordinate system
- Missing, empty, or invalid geometry, and impossible coordinates
- Blank or duplicate IDs
- Text that is too long, wrong types, and out-of-range values
- CSV rows with the wrong number of columns
- Warnings: identical shapes, mixed geometry types, rounding, and data far from where its coordinate system applies

## Good to know

- All records that share an ID are held, because the tool can't know which one is right.
- Invalid geometry is held even though SQL Server may store it, because spatial queries can fail on it later.
- IDs are compared without case or trailing spaces, like SQL Server's usual default. Your database may differ.
- `varchar` checks assume the Windows-1252 code page.
- Dates must be written as YYYY-MM-DD.
- It doesn't connect to SQL Server, so foreign keys, check constraints, and triggers are not tested. Do a test load too.

## Run the tests

```
python -m pip install pytest
python -m pytest
```

## Status

This is an early version. Compare its results with a test load before relying on it. Bug reports and suggestions are welcome: please open an issue.

Built with help from Claude, an AI assistant.

Need help cleaning GIS data or loading it into SQL Server? Open an issue to get in touch, and leave private data out of it.

## License

MIT. See [LICENSE](LICENSE).
