import pandas as pd
import pytest
from osgeo import ogr
from pandas.testing import assert_frame_equal

from dcpgis.validate import schema as validate_schema

BORO_NM_DOMAIN = {
    "type": "coded",
    "values": {
        "Manhattan": "Manhattan",
        "Bronx": "The Bronx",
        "Brooklyn": "Brooklyn",
        "Queens": "Queens",
        "Staten Island": "Staten Island",
        "CW": "City-wide",
        "Other": "NJ/Nassau/Westchester",
    },
}


def test_get_gdb_schema(temp_gdb_nonzipped):
    # Names, types and lengths match arcpy.ListFields() for this fixture (also checked on
    # MapPLUTO). The ID, geometry and Shape_Length/Area fields have no alias, so they get
    # their name.
    expected_schema = pd.DataFrame(
        {
            "name": [
                "OBJECTID",
                "Shape",
                "ZONEDIST",
                "DT_ADDED",
                "SOURCE",
                "Boro_nm",
                "DT_EDITED",
                "EDITOR",
                "Shape_Length",
                "Shape_Area",
            ],
            "type": [
                "OID",
                "Geometry",
                "String",
                "Date",
                "String",
                "String",
                "Date",
                "String",
                "Double",
                "Double",
            ],
            "length": [4, 0, 15, 8, 50, 50, 8, 50, 8, 8],
            "nullable": [False, True, True, True, True, True, True, True, True, True],
            "alias": [
                "OBJECTID",
                "Shape",
                "ZONEDIST",
                "Date Added",
                "SOURCE",
                "Boro_nm",
                "DT_EDITED",
                "EDITOR",
                "Shape_Length",
                "Shape_Area",
            ],
            "domain": [None, None, None, None, None, "DCMSCLBoro_name_1", None, None, None, None],
            "domain_definition": [None, None, None, None, None, BORO_NM_DOMAIN, None, None, None, None],
        }
    )

    actual_schema = validate_schema.get_dataset_schema(temp_gdb_nonzipped, layer="nyzd_one_row")

    assert_frame_equal(expected_schema, actual_schema, check_dtype=False)


# arcpy.ListFields() on the field_types fixture (ArcGIS Pro 3.5): name, type, length,
# nullable, alias, domain. arcpy calls the GUID type "Guid"; the readers use Esri's
# esriFieldType name, "GUID", as the schema XML and REST do.
FIELD_TYPES_FROM_ARCPY = [
    ("OBJECTID", "OID", 4, False, "OBJECTID", None),
    ("Shape", "Geometry", 0, True, "Shape", None),
    ("Shape_Length", "Double", 8, True, "Shape_Length", None),
    ("Shape_Area", "Double", 8, True, "Shape_Area", None),
    ("f_text", "String", 30, True, "f_text", None),
    ("f_short", "SmallInteger", 2, True, "f_short", "d_codes"),
    ("f_long", "Integer", 4, True, "Long alias", None),
    ("f_float", "Single", 4, True, "f_float", None),
    ("f_double", "Double", 8, True, "f_double", None),
    ("f_date", "Date", 8, True, "f_date", None),
    ("f_guid", "GUID", 38, True, "f_guid", None),
    ("f_bigint", "BigInteger", 8, True, "f_bigint", None),
    ("f_dateonly", "DateOnly", 8, True, "f_dateonly", None),
    ("f_timeonly", "TimeOnly", 8, True, "f_timeonly", None),
    ("GlobalID", "GlobalID", 38, False, "GlobalID", None),
    ("f_notnull", "Integer", 4, False, "f_notnull", None),
]


def test_gdb_schema_matches_arcpy_for_every_field_type(field_types_gdb):
    # Most of these fields were added with AddField and aren't in the schema XML, which
    # only lists fields with something non-default. The reader must still return them all.
    schema = validate_schema.get_dataset_schema(field_types_gdb, layer="field_types")

    rows = [(r.name, r.type, r.length, bool(r.nullable), r.alias, r.domain) for r in schema.itertuples(index=False)]
    assert rows == FIELD_TYPES_FROM_ARCPY
    assert schema.set_index("name").loc["f_short", "domain_definition"] == {"type": "coded", "values": {"1": "One"}}


def test_gdb_fields_missing_from_the_schema_xml_are_kept(field_types_gdb):
    ds, lyr = validate_schema.open_layer(field_types_gdb, "field_types")
    xml_names = {f["name"] for f in validate_schema._get_gdb_field_definitions(ds, "field_types")}

    schema_names = set(validate_schema.get_dataset_schema(field_types_gdb, layer="field_types")["name"])

    assert {"f_text", "f_double", "f_guid"} <= schema_names - xml_names


class _FakeFeature:
    def __init__(self, xml_text):
        self._xml_text = xml_text

    def GetField(self, index):
        return self._xml_text


class _FakeSqlLayer:
    def __init__(self, xml_text):
        self._xml_text = xml_text

    def GetNextFeature(self):
        return _FakeFeature(self._xml_text)


class _FakeDataSource:
    def __init__(self, xml_text):
        self._xml_text = xml_text

    def ExecuteSQL(self, sql):
        return _FakeSqlLayer(self._xml_text)

    def ReleaseResultSet(self, sql_layer):
        pass


def test_gdb_field_without_type_raises():
    xml_text = (
        "<DEFeatureClassInfo><GPFieldInfoExs>"
        "<GPFieldInfoEx><Name>OBJECTID</Name><FieldType>esriFieldTypeOID</FieldType></GPFieldInfoEx>"
        "<GPFieldInfoEx><Name>ZONEDIST</Name></GPFieldInfoEx>"
        "</GPFieldInfoExs></DEFeatureClassInfo>"
    )

    with pytest.raises(ValueError, match="without a name or type"):
        validate_schema._get_gdb_field_definitions(_FakeDataSource(xml_text), "nyzd_one_row")


def test_get_shp_schema(temp_shp_nonzipped):
    # Matches arcpy.ListFields() for this fixture. Shapefiles have no schema XML, so this
    # uses GDAL's field list with Esri's fixed lengths for OID, Geometry and Date.
    expected_schema = pd.DataFrame(
        {
            "name": [
                "FID",
                "Shape",
                "ZONEDIST",
                "DT_ADDED",
                "SOURCE",
                "Boro_nm",
                "DT_EDITED",
                "EDITOR",
            ],
            "type": [
                "OID",
                "Geometry",
                "String",
                "Date",
                "String",
                "String",
                "Date",
                "String",
            ],
            "length": [4, 0, 15, 8, 50, 50, 8, 50],
            # No numeric fields here, so no precision or scale. A shapefile has no
            # nullable, alias or domain columns.
            "precision": [None] * 8,
            "scale": [None] * 8,
        }
    )

    actual_schema = validate_schema.get_dataset_schema(temp_shp_nonzipped)

    assert_frame_equal(expected_schema, actual_schema, check_dtype=False)


@pytest.mark.parametrize(
    ("gdal_type", "width", "decimals", "expected"),
    # What arcpy.ListFields() reported for shapefile fields with these DBF widths and
    # decimal places (ArcGIS Pro 3.5, 2026-12-01).
    [
        ("Integer", 3, 0, "SmallInteger"),
        ("Integer", 5, 0, "Integer"),
        ("Integer", 6, 0, "Integer"),
        ("Integer", 9, 0, "Integer"),
        ("Integer64", 10, 0, "Integer"),
        ("Integer64", 12, 0, "Double"),
        ("Real", 4, 1, "Single"),
        ("Real", 7, 2, "Single"),
        ("Real", 8, 2, "Single"),
        ("Real", 9, 3, "Double"),
        ("Real", 13, 4, "Double"),
        ("Real", 13, 11, "Single"),
        ("Real", 15, 4, "Double"),
        ("Real", 19, 11, "Double"),
        ("String", 50, 0, "String"),
        ("Date", 8, 0, "Date"),
    ],
)
def test_shapefile_types_match_arcpy(gdal_type, width, decimals, expected):
    assert validate_schema._shapefile_type(gdal_type, width, decimals) == expected


def test_get_shp_schema_numeric_fields(tmp_path):
    # End-to-end check of the numeric type mapping, built with osgeo.ogr so the tests
    # don't need arcpy. arcpy reports a width-7 decimal field as "Single", a width-16
    # decimal field as "Double", and a 10-digit integer as "Integer".
    shp_path = tmp_path / "numeric_probe.shp"
    ds = ogr.GetDriverByName("ESRI Shapefile").CreateDataSource(str(shp_path))
    lyr = ds.CreateLayer("numeric_probe", geom_type=ogr.wkbPoint)

    float_fld = ogr.FieldDefn("FloatFld", ogr.OFTReal)
    float_fld.SetWidth(7)
    float_fld.SetPrecision(2)
    lyr.CreateField(float_fld)

    double_fld = ogr.FieldDefn("DoubleFld", ogr.OFTReal)
    double_fld.SetWidth(16)
    double_fld.SetPrecision(4)
    lyr.CreateField(double_fld)

    long_fld = ogr.FieldDefn("LongFld", ogr.OFTInteger64)
    long_fld.SetWidth(10)
    lyr.CreateField(long_fld)

    ds = None  # flush to disk

    schema = validate_schema.get_dataset_schema(shp_path).set_index("name")

    assert schema.loc["FloatFld", "type"] == "Single"
    assert schema.loc["FloatFld", "length"] == 7
    assert schema.loc["DoubleFld", "type"] == "Double"
    assert schema.loc["DoubleFld", "length"] == 16
    assert schema.loc["LongFld", "type"] == "Integer"
    assert schema.loc["LongFld", "length"] == 10
    # arcpy's precision is the DBF width, less one when there are decimal places.
    assert (schema.loc["FloatFld", "precision"], schema.loc["FloatFld", "scale"]) == (6, 2)
    assert (schema.loc["DoubleFld", "precision"], schema.loc["DoubleFld", "scale"]) == (15, 4)
    assert (schema.loc["LongFld", "precision"], schema.loc["LongFld", "scale"]) == (10, 0)
