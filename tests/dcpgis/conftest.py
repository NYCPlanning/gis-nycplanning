"""Fixtures for the schema and record count tests: test datasets unzipped into tmp_path."""

import shutil
import zipfile

from pytest import fixture

GDB_ZIP = "geodatabase_zoning_data.zip"
SHP_ZIP = "shapefile_nyzd_one_row.zip"
FIELD_TYPES_GDB_ZIP = "geodatabase_field_types.zip"


@fixture
def temp_shp_zip(resources_path, tmp_path):
    shutil.copy2(
        src=resources_path / SHP_ZIP,
        dst=tmp_path / SHP_ZIP,
    )
    assert zipfile.is_zipfile(tmp_path / SHP_ZIP), f"'{SHP_ZIP}' should be a valid zip file"
    return tmp_path / SHP_ZIP


@fixture
def temp_shp_nonzipped(temp_shp_zip, tmp_path):
    shutil.unpack_archive(filename=temp_shp_zip, extract_dir=tmp_path)
    shp_path = tmp_path / (temp_shp_zip.stem + ".shp")
    assert shp_path.is_file(), "Expected a shapefile, but found none"
    return shp_path


@fixture
def temp_gdb_zip(resources_path, tmp_path):
    shutil.copy2(
        src=resources_path / GDB_ZIP,
        dst=tmp_path / GDB_ZIP,
    )
    assert zipfile.is_zipfile(tmp_path / GDB_ZIP), f"'{GDB_ZIP}' should be a valid zip file"
    return tmp_path / GDB_ZIP


@fixture
def temp_gdb_nonzipped(temp_gdb_zip, tmp_path):
    shutil.unpack_archive(filename=temp_gdb_zip, extract_dir=tmp_path)
    gdb_path = (tmp_path / temp_gdb_zip.stem).with_suffix(".gdb")
    assert gdb_path.exists(), "Expected a gdb, but found none"
    return gdb_path


@fixture
def field_types_gdb(resources_path, tmp_path):
    """A File Geodatabase built with arcpy (ArcGIS Pro 3.5): feature class field_types has
    every common field type, mostly added with AddField, so its schema XML leaves them out."""
    shutil.unpack_archive(filename=resources_path / FIELD_TYPES_GDB_ZIP, extract_dir=tmp_path)
    return tmp_path / "geodatabase_field_types.gdb"
