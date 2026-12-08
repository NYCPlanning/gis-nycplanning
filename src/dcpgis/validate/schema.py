"""Read a dataset's schema: one row per field, from a File Geodatabase, SDE, REST or a shapefile.

Comparing schemas is in compare.py.
"""

import math
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import pandas as pd
from osgeo import ogr

from dcpgis.validate import rest_schema, sde_readonly

# Every column a schema can have, in order. A reader includes only the properties its
# source reports, and a comparison checks a property only when both schemas have it.
#
# domain_definition holds the domain itself, in the same form for every source:
#   coded: {"type": "coded", "values": {code: description}}, with codes as strings
#   range: {"type": "range", "min": float, "max": float}
SCHEMA_COLUMNS = [
    "name",
    "type",
    "length",
    "nullable",
    "precision",
    "scale",
    "alias",
    "domain",
    "domain_definition",
]
_INTEGER_COLUMNS = ["length", "precision", "scale"]
_OBJECT_COLUMNS = ["alias", "domain", "domain_definition"]

# What each source reports. SDE reports everything: SQL Server's catalog adds precision
# and scale. REST reports the same properties as a File Geodatabase. A shapefile has no
# nullability, aliases or domains, but its DBF records numeric width and decimal places.
_SDE_COLUMNS = SCHEMA_COLUMNS
_GDB_COLUMNS = ["name", "type", "length", "nullable", "alias", "domain", "domain_definition"]
_SHAPEFILE_COLUMNS = ["name", "type", "length", "precision", "scale"]

# Drivers whose ExecuteSQL("GetLayerDefinition ...") returns the geodatabase's schema XML.
_GDB_DRIVERS = ("OpenFileGDB", "FileGDB")

# Esri type for each GDAL type and subtype in a File Geodatabase, checked against
# arcpy.ListFields() (ArcGIS Pro 3.5, 2026-12-01). GDAL reads GUID and GlobalID fields as
# String with no width; a text field always has a width, so String with width 0 is a GUID
# unless the schema XML says GlobalID.
_GDB_TYPES_FROM_GDAL = {
    ("Integer", "Int16"): "SmallInteger",
    ("Integer", "None"): "Integer",
    ("Integer64", "None"): "BigInteger",
    ("Real", "Float32"): "Single",
    ("Real", "None"): "Double",
    ("String", "None"): "String",
    ("DateTime", "None"): "Date",
    ("Date", "None"): "DateOnly",
    ("Time", "None"): "TimeOnly",
    ("Binary", "None"): "Blob",
}

# SQL Server columns Esri keeps hidden; arcpy doesn't list them either.
_SDE_INTERNAL_COLUMNS = {"GDB_GEOMATTR_DATA"}

# Make GDAL raise exceptions instead of returning None, as it will by default in GDAL 4.0.
ogr.UseExceptions()


def open_layer(dataset: Path | str, layer: str | None) -> tuple[ogr.DataSource, ogr.Layer]:
    """Open a layer, returning its DataSource alongside it. The caller must keep the
    DataSource referenced for as long as the layer is used: GDAL's Python bindings tie
    a Layer's lifetime to its parent DataSource, so if the DataSource is garbage
    collected the layer becomes an invalid ("proxy of None") object.
    """
    try:
        ds = ogr.Open(str(dataset))
    except RuntimeError as exc:
        raise ValueError(f"Could not open dataset: {dataset}") from exc

    lyr = ds.GetLayerByName(layer) if layer else ds.GetLayer(0)
    if lyr is None:
        raise ValueError(f"Could not find layer {layer!r} in dataset: {dataset}")

    return ds, lyr


def _get_gdb_field_definitions(ds: ogr.DataSource, layer_name: str) -> list[dict] | None:
    """Return the fields a File Geodatabase layer's schema XML (GetLayerDefinition) lists,
    as _parse_gdb_field_xml returns them.

    The XML lists only fields with something non-default (system fields, an alias, a
    domain, NOT NULL, newer types), so it's never the full field list.

    Returns None if the XML can't be read or has no fields.

    Raises:
        ValueError: a field entry has no name or type.
    """
    try:
        sql_lyr = ds.ExecuteSQL(f"GetLayerDefinition {layer_name}")
    except RuntimeError:
        return None
    if sql_lyr is None:
        return None

    try:
        feature = sql_lyr.GetNextFeature()
        xml_text = feature.GetField(0) if feature is not None else None
    finally:
        ds.ReleaseResultSet(sql_lyr)

    if not xml_text:
        return None

    try:
        return _parse_gdb_field_xml(xml_text, layer_name)
    except ElementTree.ParseError:
        return None


def _parse_gdb_field_xml(xml_text: str, layer_name: str) -> list[dict] | None:
    """Parse a geodatabase's field XML into {name, type, nullable, alias, domain} dicts,
    in Esri field order.

    File Geodatabases (GetLayerDefinition) and enterprise geodatabases (sde.GDB_ITEMS)
    store the same XML, so types are Esri's literal names and the OID and geometry fields
    are included. A File Geodatabase's XML leaves out fields with only default settings. Each field is a <GPFieldInfoEx> element with <Name>, <FieldType>,
    <IsNullable>, and, when set, <AliasName> and <DomainName>. A field without an alias
    gets its name as the alias, as arcpy reports it. The XML has no length, precision or
    scale, so the caller fills those in.

    Returns None if the XML has no fields.

    Raises:
        ElementTree.ParseError: the XML doesn't parse.
        ValueError: a field entry has no name or type.
    """
    root = ElementTree.fromstring(xml_text)

    fields = []
    for field_el in root.iter("GPFieldInfoEx"):
        name, field_type = field_el.findtext("Name"), field_el.findtext("FieldType")
        if not name or not field_type:
            raise ValueError(f"Field entry without a name or type in the schema XML for layer {layer_name!r}")
        is_nullable = field_el.findtext("IsNullable")
        fields.append(
            {
                "name": name,
                "type": field_type.removeprefix("esriFieldType"),
                "nullable": None if is_nullable is None else is_nullable == "true",
                "alias": field_el.findtext("AliasName") or name,
                "domain": field_el.findtext("DomainName") or None,
            }
        )

    return fields or None


def _get_gdal_domain_definition(ds: ogr.DataSource, domain_name: str) -> dict:
    """Return a geodatabase domain's definition, in the form described at SCHEMA_COLUMNS.

    Raises:
        ValueError: the domain isn't defined in the dataset, or isn't coded or range.
    """
    domain = ds.GetFieldDomain(domain_name)
    if domain is None:
        raise ValueError(f"Field domain {domain_name!r} is assigned to a field but not defined in the dataset")

    domain_type = domain.GetDomainType()
    if domain_type == ogr.OFDT_CODED:
        return {"type": "coded", "values": {str(code): label for code, label in domain.GetEnumeration().items()}}
    if domain_type == ogr.OFDT_RANGE:
        return {"type": "range", "min": domain.GetMinAsDouble(), "max": domain.GetMaxAsDouble()}
    raise ValueError(f"Field domain {domain_name!r} is neither a coded-value nor a range domain")


# Fixed byte widths of non-string types in geodatabase storage, for geodatabase and REST
# fields. Checked against arcpy.ListFields() (ArcGIS Pro 3.5, 2026-12-01). GlobalID and
# GUID are 38: a "{8-4-4-4-12}" string, braces included.
_GDB_FIXED_FIELD_LENGTHS = {
    "OID": 4,
    "SmallInteger": 2,
    "Integer": 4,
    "BigInteger": 8,
    "Single": 4,
    "Double": 8,
    "Date": 8,
    "DateOnly": 8,
    "TimeOnly": 8,
    "Geometry": 0,
    "GlobalID": 38,
    "GUID": 38,
}


def _resolve_gdb_length(field_type: str, declared_length: int | None) -> int | None:
    """Fixed byte width for non-string types; otherwise the declared length."""
    fixed_length = _GDB_FIXED_FIELD_LENGTHS.get(field_type)
    return fixed_length if fixed_length is not None else (declared_length or None)


# Fixed lengths for shapefiles. A DBF stores numbers as text with a declared width, which
# is the length arcpy reports, so only OID, Geometry and Date have fixed lengths.
_SHAPEFILE_FIXED_FIELD_LENGTHS = {
    "OID": 4,
    "Geometry": 0,
    "Date": 8,
}

# GDAL types for DBF numeric columns.
_SHAPEFILE_NUMERIC_TYPES = ("Integer", "Integer64", "Real")


def _shapefile_type(gdal_type: str, width: int, decimals: int) -> str:
    """The type arcpy reports for a shapefile field.

    For numbers, arcpy goes by the DBF column's width and decimal places, not GDAL's type
    (checked against arcpy.ListFields(), ArcGIS Pro 3.5, 2026-12-01):
    - no decimals: width 1-4 SmallInteger, 5-10 Integer, 11 or more Double;
    - decimals: width up to 8 Single, otherwise Double, except width 13 with 11 decimals
      (arcpy's default FLOAT), which is Single.
    Other types keep GDAL's name; String and Date already match Esri's.
    """
    if gdal_type not in _SHAPEFILE_NUMERIC_TYPES:
        return gdal_type
    if decimals == 0:
        if width <= 4:
            return "SmallInteger"
        return "Integer" if width <= 10 else "Double"
    return "Single" if width <= 8 or (width, decimals) == (13, 11) else "Double"


def _resolve_shapefile_length(field_type: str, declared_width: int | None) -> int | None:
    fixed_length = _SHAPEFILE_FIXED_FIELD_LENGTHS.get(field_type)
    return fixed_length if fixed_length is not None else (declared_width or None)


def _normalize_types(schema: pd.DataFrame) -> pd.DataFrame:
    """Give every schema the same column types, whichever reader or file it came from:
    nullable integers for lengths, nullable booleans, and None (not NaN) for empty text."""
    for column in _INTEGER_COLUMNS:
        if column in schema:
            schema[column] = schema[column].astype("Int64")
    if "nullable" in schema:
        schema["nullable"] = schema["nullable"].astype("boolean")
    for column in _OBJECT_COLUMNS:
        if column in schema:
            schema[column] = schema[column].astype(object).where(schema[column].notna(), None)
    return schema


def _to_schema_frame(records: list[dict], columns: list[str]) -> pd.DataFrame:
    """Build a schema dataframe holding `columns`, in SCHEMA_COLUMNS order."""
    return _normalize_types(pd.DataFrame(records, columns=[c for c in SCHEMA_COLUMNS if c in columns]))


def _is_sde_connection_file(dataset: Path | str) -> bool:
    return str(dataset).lower().endswith(".sde")


def _get_sde_schema(connection_file: Path | str, layer: str | None) -> pd.DataFrame:
    """Build an SDE layer's schema from its field XML and SQL Server's column catalog.

    Strings take their length from the catalog; other types use the geodatabase's fixed
    widths. Precision and scale come from the catalog, so computed fields such as
    Shape.STArea() have none.

    Raises:
        ValueError: the XML can't be parsed or has no fields, or the table has a column
            the XML doesn't list (other than Esri's hidden ones), whose type is unknown.
    """
    sde_layer = sde_readonly.read_sde_layer(connection_file, layer)
    try:
        fields = _parse_gdb_field_xml(sde_layer.definition_xml, str(layer))
    except ElementTree.ParseError as exc:
        raise ValueError(f"Could not parse the field XML for {layer} in {connection_file}") from exc
    if fields is None:
        raise ValueError(f"No fields in the field XML for {layer} in {connection_file}")
    listed = {f["name"].upper() for f in fields}
    unlisted = sorted(set(sde_layer.columns) - listed - _SDE_INTERNAL_COLUMNS)
    if unlisted:
        raise ValueError(f"{layer} has columns its field XML doesn't list, so their types are unknown: {unlisted}")

    for f in fields:
        column = sde_layer.columns.get(f["name"].upper())
        f["length"] = _resolve_gdb_length(f["type"], column.length if column else None)
        f["precision"] = column.precision if column else None
        f["scale"] = column.scale if column else None
        f["domain_definition"] = sde_layer.domains[f["domain"]] if f["domain"] else None
    return _to_schema_frame(fields, _SDE_COLUMNS)


def get_dataset_schema(dataset: Path | str, layer: str | None = None) -> pd.DataFrame:
    """Return a dataset's schema as a dataframe with one row per field.

    Types are the names arcpy reports (e.g. "String", "Date", "GlobalID"). SDE and REST
    report them directly. A File Geodatabase's fields come from GDAL, with Esri's type
    name from the schema XML where it lists the field. Shapefile types are worked out
    from the DBF column, as arcpy does.

    The columns depend on what the source reports (see SCHEMA_COLUMNS):
    - SDE: all of them.
    - File Geodatabase and REST: name, type, length, nullable, alias, domain,
      domain_definition.
    - Shapefile: name, type, length, precision, scale.

    Args:
        dataset (Union[Path, str]): Dataset to inspect: a path to a shapefile, a .gdb
            directory or an OS-authentication .sde connection file; an ArcGIS REST layer
            or service URL; or an ArcGIS Online item ID.
        layer (Optional[str]): Name of the layer to inspect, required when `dataset`
            contains multiple layers (a File Geodatabase, REST service URL or item ID;
            a REST layer can also be given by numeric ID). Required for SDE, as
            SCHEMA.TABLE or DATABASE.SCHEMA.TABLE. Ignored for shapefiles; with a REST
            layer URL it must be omitted or match the URL's layer ID.

    Returns:
        pd.DataFrame: Dataframe of dataset schema information, one row per field.

    Raises:
        ValueError: the dataset or layer can't be read. For SDE, a refused connection
            raises sde_readonly.SdeReadOnlyError, a ValueError.
    """
    if _is_sde_connection_file(dataset):
        return _get_sde_schema(dataset, layer)

    if rest_schema.is_rest_url(dataset) or rest_schema.is_item_id(dataset):
        rest_fields = rest_schema.get_rest_layer_fields(str(dataset), layer)
        for f in rest_fields:
            f["length"] = _resolve_gdb_length(f["type"], f["length"])
        return _to_schema_frame(rest_fields, _GDB_COLUMNS)

    ds, lyr = open_layer(dataset, layer)
    if ds.GetDriver().GetName() in _GDB_DRIVERS:
        return _get_gdb_schema(ds, lyr)
    return _get_shapefile_schema(lyr)


def _get_gdb_schema(ds: ogr.DataSource, lyr: ogr.Layer) -> pd.DataFrame:
    """Build a File Geodatabase layer's schema from GDAL's field list.

    GDAL reads the fields from the table itself, so the list is complete, with nullable,
    alias and domain. The schema XML lists only fields with something non-default, so it's
    used only for Esri's type name where it has one. Fields are in arcpy's order: ID,
    geometry, then the rest.

    Raises:
        ValueError: a field's type has no Esri equivalent and the XML doesn't name it.
    """
    xml_fields = {f["name"]: f for f in _get_gdb_field_definitions(ds, lyr.GetName()) or []}

    def xml_alias(name: str) -> str:
        return xml_fields[name]["alias"] if name in xml_fields else name

    defn = lyr.GetLayerDefn()
    oid_name = lyr.GetFIDColumn() or "OBJECTID"
    records: list[dict[str, Any]] = [
        {"name": oid_name, "type": "OID", "nullable": False, "alias": xml_alias(oid_name), "domain": None}
    ]
    if lyr.GetGeomType() != ogr.wkbNone:
        geometry_name = lyr.GetGeometryColumn() or "Shape"
        nullable = bool(defn.GetGeomFieldDefn(0).IsNullable()) if defn.GetGeomFieldCount() else None
        records.append(
            {
                "name": geometry_name,
                "type": "Geometry",
                "nullable": nullable,
                "alias": xml_alias(geometry_name),
                "domain": None,
            }
        )

    for i in range(defn.GetFieldCount()):
        fld = defn.GetFieldDefn(i)
        name, width = fld.GetName(), fld.GetWidth()
        gdal_type = (ogr.GetFieldTypeName(fld.GetType()), ogr.GetFieldSubTypeName(fld.GetSubType()))
        if name in xml_fields:
            field_type = xml_fields[name]["type"]
        elif gdal_type == ("String", "None") and not width:
            field_type = "GUID"
        elif gdal_type in _GDB_TYPES_FROM_GDAL:
            field_type = _GDB_TYPES_FROM_GDAL[gdal_type]
        else:
            raise ValueError(f"Field {name!r} in {lyr.GetName()!r} has GDAL type {gdal_type}, with no Esri equivalent")
        domain = fld.GetDomainName() or None
        records.append(
            {
                "name": name,
                "type": field_type,
                "length": width,
                "nullable": bool(fld.IsNullable()),
                "alias": fld.GetAlternativeName() or name,
                "domain": domain,
                "domain_definition": _get_gdal_domain_definition(ds, domain) if domain else None,
            }
        )

    for record in records:
        record["length"] = _resolve_gdb_length(record["type"], record.get("length"))
        record.setdefault("domain_definition", None)
    return _to_schema_frame(records, _GDB_COLUMNS)


def _get_shapefile_schema(lyr: ogr.Layer) -> pd.DataFrame:
    """Build a shapefile's schema from GDAL's field list, with the types, lengths,
    precision and scale arcpy reports. arcpy lists an ID field and a Shape field that the
    DBF doesn't store, so they're added."""
    records: list[dict[str, Any]] = [
        {"name": lyr.GetFIDColumn() or "FID", "type": "OID", "length": _resolve_shapefile_length("OID", None)}
    ]
    if lyr.GetGeomType() != ogr.wkbNone:
        records.append({"name": "Shape", "type": "Geometry", "length": _resolve_shapefile_length("Geometry", None)})

    defn = lyr.GetLayerDefn()
    for i in range(defn.GetFieldCount()):
        fld = defn.GetFieldDefn(i)
        gdal_type, width, decimals = ogr.GetFieldTypeName(fld.GetType()), fld.GetWidth(), fld.GetPrecision()
        field_type = _shapefile_type(gdal_type, width, decimals)
        is_numeric = gdal_type in _SHAPEFILE_NUMERIC_TYPES
        records.append(
            {
                "name": fld.GetName(),
                "type": field_type,
                "length": _resolve_shapefile_length(field_type, width),
                # arcpy's precision is the DBF width, less one for the decimal point.
                "precision": (width - 1 if decimals else width) if is_numeric else None,
                "scale": decimals if is_numeric else None,
            }
        )

    return _to_schema_frame(records, _SHAPEFILE_COLUMNS)


def _plain_value(value: Any) -> Any:
    """Turn pandas/numpy scalars into plain Python values, with None for empty."""
    if value is None or value is pd.NA or (isinstance(value, float) and math.isnan(value)):
        return None
    return value.item() if hasattr(value, "item") else value
