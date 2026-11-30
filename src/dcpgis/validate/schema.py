import logging
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import pandas as pd
from osgeo import ogr

from dcpgis.validate import rest_schema, sde_readonly

logger = logging.getLogger(__name__)

# Every column a schema can have, in order. A reader includes only the properties its
# source reports, and compare_schema compares a property only when both schemas have it.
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
_REQUIRED_COLUMNS = ["name", "type", "length"]
_INTEGER_COLUMNS = ["length", "precision", "scale"]
_OBJECT_COLUMNS = ["alias", "domain", "domain_definition"]

# What each source reports. SDE reports everything: SQL Server's catalog adds precision
# and scale. REST reports the same properties as a File Geodatabase. A shapefile has no
# nullability, aliases or domains, but its DBF records numeric width and decimal places.
_SDE_COLUMNS = SCHEMA_COLUMNS
_GDB_COLUMNS = ["name", "type", "length", "nullable", "alias", "domain", "domain_definition"]
_SHAPEFILE_COLUMNS = ["name", "type", "length", "precision", "scale"]

# Properties where an empty value means the source didn't say, so they aren't compared.
# For the others, empty is a real value: no domain, or no precision for a text field.
_EMPTY_MEANS_UNKNOWN = {"nullable", "alias"}

_REORDERED_COLUMNS = ["name", "test_position", "reference_position", "shift"]
_CHANGED_COLUMNS = ["name", "property", "test", "reference"]

# Drivers whose ExecuteSQL("GetLayerDefinition ...") returns the geodatabase's own
# schema XML, with literal esriFieldType* names.
_GDB_DRIVERS = ("OpenFileGDB", "FileGDB")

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
    """Return a File Geodatabase layer's fields from its schema XML (GetLayerDefinition),
    as _parse_gdb_field_xml returns them.

    Returns None if the XML can't be read or has no fields, so the caller can fall back
    to GDAL's field list.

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
    are included. Each field is a <GPFieldInfoEx> element with <Name>, <FieldType>,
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


# Fixed byte widths of non-string types in geodatabase storage. The schema XML has no
# lengths, so these fill them in for geodatabase and REST fields. Field types are read
# from the data rather than hardcoded, because Esri adds new types; these widths are
# set by the storage format and don't change.
# GlobalID/GUID = 38 (a "{8-4-4-4-12}" string, braces included) is Esri's documented
# width; it hasn't been checked against arcpy.ListFields().
_GDB_FIXED_FIELD_LENGTHS = {
    "OID": 4,
    "SmallInteger": 2,
    "Integer": 4,
    "Single": 4,
    "Double": 8,
    "Date": 8,
    "Geometry": 0,
    "GlobalID": 38,
    "GUID": 38,
}


def _resolve_gdb_length(field_type: str, declared_length: int | None) -> int | None:
    """Fixed byte width for non-string types; otherwise the declared length."""
    fixed_length = _GDB_FIXED_FIELD_LENGTHS.get(field_type)
    return fixed_length if fixed_length is not None else (declared_length or None)


# Fixed lengths for shapefiles (and a geodatabase whose schema XML can't be read).
# Checked against arcpy.ListFields() on a real shapefile and one written by arcpy: only
# OID, Geometry and Date have fixed lengths. A DBF stores numbers as text with a
# declared width, and GDAL's width already matches arcpy's length, so numeric fields
# use the declared width.
_FALLBACK_FIXED_FIELD_LENGTHS = {
    "OID": 4,
    "Geometry": 0,
    "Date": 8,
}

# Types whose DBF width and decimal places are reported as precision and scale. Not yet
# checked against arcpy.ListFields().
_FALLBACK_NUMERIC_TYPES = ("Integer", "Single", "Double")


def _normalize_fallback_type(field_type: str, declared_width: int | None) -> str:
    """Map GDAL's generic type names to the names arcpy reports for a shapefile.

    Checked against arcpy.ListFields() on a shapefile written by arcpy:
    - arcpy reports every shapefile integer as "Integer", including wide fields GDAL
      reads as "Integer64".
    - "Real" becomes "Double" when its declared width is over 7, otherwise "Single".
      Esri stores more than 6 digits of precision as Double, and a Real field's
      declared width is its precision + 1.
    """
    if field_type == "Integer64":
        return "Integer"
    if field_type == "Real" and declared_width:
        return "Double" if declared_width > 7 else "Single"
    return field_type


def _resolve_fallback_length(field_type: str, declared_width: int | None) -> int | None:
    fixed_length = _FALLBACK_FIXED_FIELD_LENGTHS.get(field_type)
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


def _is_yaml_reference(reference: Path | str) -> bool:
    return str(reference).lower().endswith((".yml", ".yaml"))


def _get_sde_schema(connection_file: Path | str, layer: str | None) -> pd.DataFrame:
    """Build an SDE layer's schema from its field XML and SQL Server's column catalog.

    Strings take their length from the catalog; other types use the geodatabase's fixed
    widths. Precision and scale come from the catalog, so computed fields such as
    Shape.STArea() have none.
    """
    sde_layer = sde_readonly.read_sde_layer(connection_file, layer)
    try:
        fields = _parse_gdb_field_xml(sde_layer.definition_xml, str(layer))
    except ElementTree.ParseError as exc:
        raise ValueError(f"Could not parse the field XML for {layer} in {connection_file}") from exc
    if fields is None:
        raise ValueError(f"No fields in the field XML for {layer} in {connection_file}")

    for f in fields:
        column = sde_layer.columns.get(f["name"].upper())
        f["length"] = _resolve_gdb_length(f["type"], column.length if column else None)
        f["precision"] = column.precision if column else None
        f["scale"] = column.scale if column else None
        f["domain_definition"] = sde_layer.domains[f["domain"]] if f["domain"] else None
    return _to_schema_frame(fields, _SDE_COLUMNS)


def get_dataset_schema(dataset: Path | str, layer: str | None = None) -> pd.DataFrame:
    """Return a dataset's schema as a dataframe with one row per field.

    File Geodatabase, SDE and REST field types are Esri's literal type names (e.g.
    "String", "Date", "GlobalID"), read from the source's own schema rather than a
    hardcoded translation. Shapefiles (and a File Geodatabase whose schema XML can't be
    read) use GDAL's field list, with types mapped to the names arcpy reports.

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
    is_gdb = ds.GetDriver().GetName() in _GDB_DRIVERS

    if is_gdb:
        esri_fields = _get_gdb_field_definitions(ds, lyr.GetName())
        if esri_fields is not None:
            defn = lyr.GetLayerDefn()
            ogr_widths = {
                defn.GetFieldDefn(i).GetName(): defn.GetFieldDefn(i).GetWidth()
                for i in range(defn.GetFieldCount())
            }
            for f in esri_fields:
                f["length"] = _resolve_gdb_length(f["type"], ogr_widths.get(f["name"]))
                f["domain_definition"] = _get_gdal_domain_definition(ds, f["domain"]) if f["domain"] else None
            return _to_schema_frame(esri_fields, _GDB_COLUMNS)
        logger.warning(
            f"Could not read the schema XML for {lyr.GetName()!r} in {dataset}; "
            "falling back to GDAL's field list, whose types and system fields may not match Esri's"
        )

    oid_name = lyr.GetFIDColumn() or "FID"
    records: list[dict[str, Any]] = [
        {"name": oid_name, "type": "OID", "length": _resolve_fallback_length("OID", None), "nullable": False}
    ]

    defn = lyr.GetLayerDefn()
    if lyr.GetGeomType() != ogr.wkbNone:
        geometry_nullable = bool(defn.GetGeomFieldDefn(0).IsNullable()) if defn.GetGeomFieldCount() else None
        records.append(
            {
                "name": "Shape",
                "type": "Geometry",
                "length": _resolve_fallback_length("Geometry", None),
                "nullable": geometry_nullable,
            }
        )

    for i in range(defn.GetFieldCount()):
        fld = defn.GetFieldDefn(i)
        width = fld.GetWidth()
        field_type = _normalize_fallback_type(ogr.GetFieldTypeName(fld.GetType()), width)
        is_numeric = field_type in _FALLBACK_NUMERIC_TYPES
        domain = fld.GetDomainName() or None
        records.append(
            {
                "name": fld.GetName(),
                "type": field_type,
                "length": _resolve_fallback_length(field_type, width),
                "nullable": bool(fld.IsNullable()),
                "precision": width if is_numeric else None,
                "scale": fld.GetPrecision() if is_numeric else None,
                "alias": fld.GetAlternativeName() or fld.GetName(),
                "domain": domain,
                "domain_definition": _get_gdal_domain_definition(ds, domain) if domain else None,
            }
        )

    for record in records:
        record.setdefault("alias", record["name"])

    return _to_schema_frame(records, _GDB_COLUMNS if is_gdb else _SHAPEFILE_COLUMNS)


def load_reference_schema(reference: Path | str, layer: str | None = None) -> pd.DataFrame:
    """Load a reference schema to compare a dataset against.

    Args:
        reference (Union[Path, str]): A YAML reference (see reference_schema); a CSV
            with at least "name", "type", and "length" columns (and optionally any other
            SCHEMA_COLUMNS except domain_definition, which a CSV can't hold); or any
            dataset `get_dataset_schema` accepts.
        layer (Optional[str]): Layer name within `reference`, if it is a dataset.

    Returns:
        pd.DataFrame: Reference schema, in the same shape returned by
            `get_dataset_schema`.

    Raises:
        ValueError: the YAML reference or CSV is invalid.
    """
    return _load_reference(reference, layer)[0]


def _load_reference(reference: Path | str, layer: str | None) -> tuple[pd.DataFrame, bool | None]:
    """Load a reference schema, with a YAML reference's check_field_order setting (None
    for CSVs and datasets, which have no such setting)."""
    if _is_yaml_reference(reference):
        # Imported here because reference_schema imports this module.
        from dcpgis.validate import reference_schema as references

        reference_file = references.load_reference(reference)
        return reference_file.fields, reference_file.check_field_order

    # Check for REST before Path(): on Windows, Path("https://...") turns the slashes into backslashes.
    is_remote = rest_schema.is_rest_url(reference) or rest_schema.is_item_id(reference)
    if not is_remote and Path(reference).suffix.lower() == ".csv":
        reference_schema = pd.read_csv(reference)
        missing = [column for column in _REQUIRED_COLUMNS if column not in reference_schema.columns]
        if missing:
            raise ValueError(f"Reference CSV {reference} is missing columns: {missing}")
        columns = [c for c in SCHEMA_COLUMNS if c in reference_schema.columns and c != "domain_definition"]
        return _normalize_types(reference_schema[columns].copy()), None

    return get_dataset_schema(reference, layer=layer), None


@dataclass
class SchemaDiff:
    """Result of comparing a test dataset's schema against a reference schema.

    `changed_fields` has one row per changed property of a field present in both
    schemas: name, property, test value, reference value.
    """

    added_fields: pd.DataFrame
    removed_fields: pd.DataFrame
    changed_fields: pd.DataFrame
    reordered_fields: pd.DataFrame = field(default_factory=lambda: pd.DataFrame(columns=_REORDERED_COLUMNS))

    @property
    def is_match(self) -> bool:
        return (
            self.added_fields.empty
            and self.removed_fields.empty
            and self.changed_fields.empty
            and self.reordered_fields.empty
        )

    def __str__(self) -> str:
        if self.is_match:
            return "Schemas match."

        sections = []
        if not self.added_fields.empty:
            sections.append(
                "Fields present in the test dataset but not the reference:\n"
                f"{self.added_fields.to_string(index=False)}"
            )
        if not self.removed_fields.empty:
            sections.append(
                "Fields expected by the reference but missing from the test dataset:\n"
                f"{self.removed_fields.to_string(index=False)}"
            )
        if not self.changed_fields.empty:
            sections.append(f"Fields with changed properties:\n{self.changed_fields.to_string(index=False)}")
        if not self.reordered_fields.empty:
            sections.append(f"Fields with changed positions:\n{self.reordered_fields.to_string(index=False)}")

        return "\n\n".join(sections)


def _find_reordered_fields(test_schema: pd.DataFrame, reference_schema: pd.DataFrame) -> pd.DataFrame:
    """Report fields present in both schemas whose 1-based position differs between them."""
    test_names = list(test_schema["name"])
    reference_names = list(reference_schema["name"])
    reference_name_set = set(reference_names)

    test_positions = {name: position for position, name in enumerate(test_names, start=1)}
    reference_positions = {name: position for position, name in enumerate(reference_names, start=1)}

    reordered = [
        {
            "name": name,
            "test_position": test_positions[name],
            "reference_position": reference_positions[name],
            "shift": reference_positions[name] - test_positions[name],
        }
        for name in test_names
        if name in reference_name_set and test_positions[name] != reference_positions[name]
    ]

    return pd.DataFrame(reordered, columns=_REORDERED_COLUMNS)


def _plain_value(value: Any) -> Any:
    """Turn pandas/numpy scalars into plain Python values, with None for empty."""
    if value is None or value is pd.NA or (isinstance(value, float) and math.isnan(value)):
        return None
    return value.item() if hasattr(value, "item") else value


def diff_schemas(
    test_schema: pd.DataFrame, reference_schema: pd.DataFrame, check_field_order: bool = False
) -> SchemaDiff:
    """Compare two schema dataframes, as returned by `get_dataset_schema`.

    A property is compared only when both schemas have its column. Two empty values
    match, and an empty value against a set one is a change, except for nullable and
    alias, where empty means the source didn't say, so it's skipped.
    """
    merged = test_schema.merge(
        reference_schema,
        on="name",
        how="outer",
        suffixes=("_test", "_reference"),
        indicator=True,
    )

    added_fields = (
        merged.loc[merged["_merge"] == "left_only", ["name", "type_test", "length_test"]]
        .rename(columns={"type_test": "type", "length_test": "length"})
        .sort_values("name")
        .reset_index(drop=True)
    )

    removed_fields = (
        merged.loc[merged["_merge"] == "right_only", ["name", "type_reference", "length_reference"]]
        .rename(columns={"type_reference": "type", "length_reference": "length"})
        .sort_values("name")
        .reset_index(drop=True)
    )

    compared = [c for c in SCHEMA_COLUMNS[1:] if c in test_schema.columns and c in reference_schema.columns]
    changes = []
    for _, row in merged.loc[merged["_merge"] == "both"].sort_values("name").iterrows():
        for prop in compared:
            test_value = _plain_value(row[f"{prop}_test"])
            reference_value = _plain_value(row[f"{prop}_reference"])
            if prop in _EMPTY_MEANS_UNKNOWN and (test_value is None or reference_value is None):
                continue
            if test_value != reference_value:
                changes.append(
                    {"name": row["name"], "property": prop, "test": test_value, "reference": reference_value}
                )
    changed_fields = pd.DataFrame(changes, columns=_CHANGED_COLUMNS)

    reordered_fields = (
        _find_reordered_fields(test_schema, reference_schema)
        if check_field_order
        else pd.DataFrame(columns=_REORDERED_COLUMNS)
    )

    return SchemaDiff(
        added_fields=added_fields,
        removed_fields=removed_fields,
        changed_fields=changed_fields,
        reordered_fields=reordered_fields,
    )


def compare_schema(
    test: Path | str,
    reference: Path | str,
    test_layer: str | None = None,
    reference_layer: str | None = None,
    check_field_order: bool | None = None,
) -> SchemaDiff:
    """Compare a test dataset's schema against a reference schema.

    Args:
        test (Union[Path, str]): Dataset being vetted: anything `get_dataset_schema` accepts.
        reference (Union[Path, str]): Known-good schema to compare against: a YAML
            reference, anything `get_dataset_schema` accepts, or a CSV with "name",
            "type", and "length" columns.
        test_layer (Optional[str]): Layer name within `test`, if applicable.
        reference_layer (Optional[str]): Layer name within `reference`, if it is a
            dataset.
        check_field_order (Optional[bool]): When True, also flag fields present in both
            schemas whose position differs between them. When None (the default), a
            YAML reference's own check_field_order setting decides; otherwise it's off.

    Returns:
        SchemaDiff: The fields added, removed, and changed relative to the reference
            schema. `SchemaDiff.is_match` is True when the two schemas are identical.
    """
    test_schema = get_dataset_schema(test, layer=test_layer)
    reference_fields, reference_check_field_order = _load_reference(reference, reference_layer)
    if check_field_order is None:
        check_field_order = bool(reference_check_field_order)
    return diff_schemas(test_schema, reference_fields, check_field_order=check_field_order)
