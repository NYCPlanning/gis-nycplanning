import logging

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
    # MapPLUTO). Nullable, alias and domain come from the geodatabase's schema XML; the
    # ID, geometry and Shape_Length/Area fields have no alias there, so they get their name.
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


def test_get_gdb_schema_falls_back_when_native_xml_is_unavailable(temp_gdb_nonzipped, monkeypatch, caplog):
    # If the schema XML can't be read, get_dataset_schema uses GDAL's field list instead
    # of raising, and logs a warning that it did.
    monkeypatch.setattr(validate_schema, "_get_gdb_field_definitions", lambda ds, layer_name: None)

    with caplog.at_level(logging.WARNING, logger=validate_schema.__name__):
        schema = validate_schema.get_dataset_schema(temp_gdb_nonzipped, layer="nyzd_one_row")

    assert "falling back to GDAL's field list" in caplog.text

    assert list(schema["name"]) == [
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
    ]
    by_name = schema.set_index("name")
    assert by_name.loc["OBJECTID", "type"] == "OID"
    assert by_name.loc["Shape", "type"] == "Geometry"
    assert by_name.loc["ZONEDIST", "type"] == "String"
    assert by_name.loc["ZONEDIST", "length"] == 15
    # GDAL's field list reports the same nullable, alias and domain values as the XML.
    assert not by_name.loc["OBJECTID", "nullable"]
    assert by_name.loc["ZONEDIST", "nullable"]
    assert by_name.loc["DT_ADDED", "alias"] == "Date Added"
    assert by_name.loc["SOURCE", "alias"] == "SOURCE"
    assert by_name.loc["Boro_nm", "domain"] == "DCMSCLBoro_name_1"
    assert by_name.loc["Boro_nm", "domain_definition"] == BORO_NM_DOMAIN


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


def test_normalize_fallback_type_narrows_real_above_width_7_to_double():
    # A Real field's declared width is its precision + 1, so width > 7 matches Esri's
    # rule that more than 6 digits of precision is stored as Double. Checked against
    # arcpy.ListFields().
    assert validate_schema._normalize_fallback_type("Real", 8) == "Double"
    assert validate_schema._normalize_fallback_type("Real", 19) == "Double"


def test_normalize_fallback_type_narrows_real_at_or_below_width_7_to_single():
    assert validate_schema._normalize_fallback_type("Real", 7) == "Single"
    assert validate_schema._normalize_fallback_type("Real", 4) == "Single"


def test_normalize_fallback_type_collapses_integer64_to_integer():
    # arcpy reports every shapefile integer as "Integer", even a 10-digit field GDAL
    # reads as Integer64, and whether it was created as Short or Long.
    assert validate_schema._normalize_fallback_type("Integer64", 10) == "Integer"


def test_normalize_fallback_type_leaves_other_types_unchanged():
    assert validate_schema._normalize_fallback_type("String", 50) == "String"
    assert validate_schema._normalize_fallback_type("Integer", 4) == "Integer"
    assert validate_schema._normalize_fallback_type("Date", None) == "Date"


def test_get_shp_schema_numeric_fields(tmp_path):
    # End-to-end check of the numeric type mapping, built with osgeo.ogr so the tests
    # don't need arcpy. The widths match a shapefile written by arcpy, which reports a
    # width-7 Real field as "Single", a width-16 Real field as "Double", and a 10-digit
    # integer as "Integer".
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
    # Precision and scale are the DBF width and decimal places (not yet checked against arcpy).
    assert (schema.loc["FloatFld", "precision"], schema.loc["FloatFld", "scale"]) == (7, 2)
    assert (schema.loc["DoubleFld", "precision"], schema.loc["DoubleFld", "scale"]) == (16, 4)
    assert (schema.loc["LongFld", "precision"], schema.loc["LongFld", "scale"]) == (10, 0)
