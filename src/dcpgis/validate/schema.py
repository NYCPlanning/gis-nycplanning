import logging
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree

import pandas as pd
from osgeo import ogr

from dcpgis.validate import rest_schema

logger = logging.getLogger(__name__)

SCHEMA_COLUMNS = ["name", "type", "length"]
_REORDERED_COLUMNS = ["name", "test_position", "reference_position", "shift"]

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
    """Return a File Geodatabase layer's fields as {name, type} dicts, in Esri field order.

    Reads the geodatabase's own schema XML (GetLayerDefinition), so types are Esri's
    literal names and the OID and geometry fields are included. Fields are listed as
    <GPFieldInfoEx> elements with <Name> and <FieldType>. The XML has no length,
    precision or scale, so the caller fills in lengths.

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
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError:
        return None

    fields = []
    for field_el in root.iter("GPFieldInfoEx"):
        name_el, type_el = field_el.find("Name"), field_el.find("FieldType")
        if name_el is None or type_el is None or not name_el.text or not type_el.text:
            raise ValueError(f"Field entry without a name or type in the schema XML for layer {layer_name!r}")
        fields.append({"name": name_el.text, "type": type_el.text.removeprefix("esriFieldType")})

    return fields or None


# Fixed byte widths of non-string types in geodatabase storage. The schema XML has no
# lengths, so these fill them in for geodatabase and REST fields. Field types are read
# from the data rather than hardcoded, because Esri adds new types; these widths are
# set by the storage format and don't change.
# GlobalID/GUID = 38 (a "{8-4-4-4-12}" string, braces included) is Esri's documented
# width but hasn't been checked against arcpy: no dataset tested so far has one.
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


def get_dataset_schema(dataset: Path | str, layer: str | None = None) -> pd.DataFrame:
    """Return a dataset's schema as a dataframe with one row per field.

    File Geodatabase and REST field types are Esri's literal type names (e.g. "String",
    "Date", "GlobalID"), read from the source's own schema rather than a hardcoded
    translation. Shapefiles (and a File Geodatabase whose schema XML can't be read) use
    GDAL's field list, with types mapped to the names arcpy reports.

    Args:
        dataset (Union[Path, str]): Dataset to inspect: a path to a shapefile or .gdb
            directory, an ArcGIS REST layer or service URL, or an ArcGIS Online item ID.
        layer (Optional[str]): Name of the layer to inspect, required when `dataset`
            contains multiple layers (a File Geodatabase, REST service URL or item ID;
            a REST layer can also be given by numeric ID). Ignored for shapefiles; with a
            REST layer URL it must be omitted or match the URL's layer ID.

    Returns:
        pd.DataFrame: Dataframe of dataset schema information,
            listing column names, data types, and data lengths.
    """
    if rest_schema.is_rest_url(dataset) or rest_schema.is_item_id(dataset):
        rest_fields = rest_schema.get_rest_layer_fields(str(dataset), layer)
        for f in rest_fields:
            f["length"] = _resolve_gdb_length(f["type"], f["length"])
        return pd.DataFrame(rest_fields, columns=SCHEMA_COLUMNS)

    ds, lyr = open_layer(dataset, layer)

    if ds.GetDriver().GetName() in _GDB_DRIVERS:
        esri_fields = _get_gdb_field_definitions(ds, lyr.GetName())
        if esri_fields is not None:
            defn = lyr.GetLayerDefn()
            ogr_widths = {
                defn.GetFieldDefn(i).GetName(): defn.GetFieldDefn(i).GetWidth()
                for i in range(defn.GetFieldCount())
            }
            for f in esri_fields:
                f["length"] = _resolve_gdb_length(f["type"], ogr_widths.get(f["name"]))
            return pd.DataFrame(esri_fields, columns=SCHEMA_COLUMNS)
        logger.warning(
            f"Could not read the schema XML for {lyr.GetName()!r} in {dataset}; "
            "falling back to GDAL's field list, whose types and system fields may not match Esri's"
        )

    oid_name = lyr.GetFIDColumn() or "FID"

    fnames = [oid_name]
    ftypes = ["OID"]
    flength = [_resolve_fallback_length("OID", None)]

    if lyr.GetGeomType() != ogr.wkbNone:
        fnames.append("Shape")
        ftypes.append("Geometry")
        flength.append(_resolve_fallback_length("Geometry", None))

    defn = lyr.GetLayerDefn()
    for i in range(defn.GetFieldCount()):
        fld = defn.GetFieldDefn(i)
        width = fld.GetWidth()
        field_type = _normalize_fallback_type(ogr.GetFieldTypeName(fld.GetType()), width)
        fnames.append(fld.GetName())
        ftypes.append(field_type)
        flength.append(_resolve_fallback_length(field_type, width))

    return pd.DataFrame(list(zip(fnames, ftypes, flength, strict=True)), columns=SCHEMA_COLUMNS)


def load_reference_schema(reference: Path | str, layer: str | None = None) -> pd.DataFrame:
    """Load a reference schema to compare a dataset against.

    Args:
        reference (Union[Path, str]): A CSV with "name", "type", and "length" columns,
            or any dataset `get_dataset_schema` accepts (including REST URLs).
        layer (Optional[str]): Layer name within `reference`, if it is a dataset.

    Returns:
        pd.DataFrame: Reference schema, in the same shape returned by
            `get_dataset_schema`.

    Raises:
        ValueError: the CSV is missing one of the schema columns.
    """
    # Check for REST before Path(): on Windows, Path("https://...") turns the slashes into backslashes.
    is_remote = rest_schema.is_rest_url(reference) or rest_schema.is_item_id(reference)
    if not is_remote and Path(reference).suffix.lower() == ".csv":
        reference_schema = pd.read_csv(reference)
        missing = [column for column in SCHEMA_COLUMNS if column not in reference_schema.columns]
        if missing:
            raise ValueError(f"Reference CSV {reference} is missing columns: {missing}")
        return reference_schema[SCHEMA_COLUMNS]

    return get_dataset_schema(reference, layer=layer)


@dataclass
class SchemaDiff:
    """Result of comparing a test dataset's schema against a reference schema."""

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
            sections.append(
                f"Fields with mismatched type or length:\n{self.changed_fields.to_string(index=False)}"
            )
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


def compare_schema(
    test: Path | str,
    reference: Path | str,
    test_layer: str | None = None,
    reference_layer: str | None = None,
    check_field_order: bool = False,
) -> SchemaDiff:
    """Compare a test dataset's schema against a reference schema.

    Args:
        test (Union[Path, str]): Dataset being vetted: anything `get_dataset_schema` accepts.
        reference (Union[Path, str]): Known-good schema to compare against: anything
            `get_dataset_schema` accepts, or a CSV with "name", "type", and "length" columns.
        test_layer (Optional[str]): Layer name within `test`, if applicable.
        reference_layer (Optional[str]): Layer name within `reference`, if it is a
            dataset.
        check_field_order (bool): When True, also flag fields present in both schemas
            whose position differs between them. Off by default.

    Returns:
        SchemaDiff: The fields added, removed, and changed relative to the reference
            schema. `SchemaDiff.is_match` is True when the two schemas are identical.
    """
    test_schema = get_dataset_schema(test, layer=test_layer)
    reference_schema = load_reference_schema(reference, layer=reference_layer)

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

    both = merged.loc[merged["_merge"] == "both"].copy()
    type_mismatch = both["type_test"] != both["type_reference"]
    both_lengths_missing = both["length_test"].isna() & both["length_reference"].isna()
    length_mismatch = ~both_lengths_missing & (both["length_test"] != both["length_reference"])

    changed_fields = (
        both.loc[
            type_mismatch | length_mismatch,
            ["name", "type_test", "type_reference", "length_test", "length_reference"],
        ]
        .sort_values("name")
        .reset_index(drop=True)
    )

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
