"""Known-good schemas ("references"), kept as YAML files in the repo.

A reference is approved by committing it through a PR, so git records who approved
which schema and when. Files live at:

    {schemas_root}/{product}/schemas/source/{name}.schema.yml
    {schemas_root}/{product}/schemas/output/{name}.{format}.schema.yml

An output can be published in several formats, so its file name includes the format.

A reference records where its schema came from without any connection details:
`captured_from` is the file name for files, the URL or item ID for REST, and empty for
SDE, where `layer` alone identifies the source.
"""

import datetime
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

from dcpgis.validate import rest_schema
from dcpgis.validate.schema import SCHEMA_COLUMNS, _normalize_types, _plain_value, get_dataset_schema
from dcpgis.validate.strictness import LEVELS

FORMAT_VERSION = 1
ROLES = ("source", "output")
FORMATS = ("sde", "gdb", "shp", "rest")
STRICTNESS_LEVELS = tuple(LEVELS)
# The level stored in a new reference when none is given.
DEFAULT_REFERENCE_STRICTNESS = "strict"
DEFAULT_SCHEMAS_ROOT = Path("processes")

_FILE_SUFFIX = ".schema.yml"
# Field properties a reference stores per field. Domain definitions are stored once
# each, under `domains`, rather than on every field that uses them.
_FIELD_PROPERTIES = [column for column in SCHEMA_COLUMNS if column != "domain_definition"]
_REQUIRED_FIELD_PROPERTIES = ["name", "type", "length"]
_DOCUMENT_KEYS = [
    "format_version",
    "name",
    "product",
    "role",
    "format",
    "captured_from",
    "layer",
    "captured_at",
    "check_field_order",
    "strictness",
    "fields",
    "domains",
]


@dataclass(frozen=True)
class ReferenceSchema:
    """A loaded reference: its settings, and its fields in the shape `get_dataset_schema` returns."""

    name: str
    product: str
    role: str
    format: str
    captured_from: str | None
    layer: str | None
    captured_at: str
    check_field_order: bool
    strictness: str
    fields: pd.DataFrame


def reference_path(
    product: str, role: str, name: str, dataset_format: str, schemas_root: Path | str = DEFAULT_SCHEMAS_ROOT
) -> Path:
    """Return where the reference for a product's source or output belongs.

    Raises:
        ValueError: an unknown role or format.
    """
    _check_choice("role", role, ROLES)
    _check_choice("format", dataset_format, FORMATS)
    file_name = f"{name}{_FILE_SUFFIX}" if role == "source" else f"{name}.{dataset_format}{_FILE_SUFFIX}"
    return Path(schemas_root) / product / "schemas" / role / file_name


def write_reference_schema(
    dataset: Path | str,
    layer: str | None = None,
    *,
    product: str,
    role: str,
    name: str | None = None,
    schemas_root: Path | str = DEFAULT_SCHEMAS_ROOT,
    check_field_order: bool = False,
    strictness: str = DEFAULT_REFERENCE_STRICTNESS,
    overwrite: bool = False,
) -> Path:
    """Read a dataset's schema and save it as a reference.

    Args:
        dataset: anything `get_dataset_schema` accepts.
        layer: the layer within `dataset`, if it has several.
        product: the product folder under `schemas_root` the reference belongs in.
        role: "source" or "output".
        name: the reference's name. Defaults to the table name of `layer`, or the
            dataset's file name without its extension. Required for REST without a
            layer name.
        schemas_root: the folder holding each product's folder.
        check_field_order: whether comparisons against this reference check field order.
        strictness: the level pipeline checks against this reference use.
        overwrite: replace an existing reference. Off by default, so an approved
            reference is only replaced on purpose.

    Returns:
        Path: the reference file written.

    Raises:
        ValueError: an unknown role, format or strictness; no name could be worked out;
            the reference already exists and `overwrite` is False; or the dataset can't
            be read.
    """
    _check_choice("role", role, ROLES)
    _check_choice("strictness", strictness, STRICTNESS_LEVELS)
    dataset_format = _dataset_format(dataset)
    name = name or _default_name(dataset, layer, dataset_format)

    path = reference_path(product, role, name, dataset_format, schemas_root)
    if path.exists() and not overwrite:
        raise ValueError(f"Reference {path} already exists; pass overwrite=True to replace it")

    schema = get_dataset_schema(dataset, layer=layer)
    document = {
        "format_version": FORMAT_VERSION,
        "name": name,
        "product": product,
        "role": role,
        "format": dataset_format,
        "captured_from": _captured_from(dataset, dataset_format),
        "layer": layer,
        "captured_at": datetime.date.today().isoformat(),
        "check_field_order": check_field_order,
        "strictness": strictness,
        **_fields_and_domains(schema),
    }

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(document, sort_keys=False, default_flow_style=None, allow_unicode=True, width=1000),
        encoding="utf-8",
    )
    return path


def load_reference(path: Path | str) -> ReferenceSchema:
    """Load and check a reference file.

    Raises:
        ValueError: the file can't be read, or doesn't match format_version 1: a missing
            or unknown key, an unknown role or strictness, fields with differing or
            unknown properties, or a domain used by a field but not defined.
    """
    path = Path(path)
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"Could not read reference {path}: {exc}") from exc

    if not isinstance(document, dict):
        raise ValueError(f"Reference {path} isn't a YAML mapping")
    if document.get("format_version") != FORMAT_VERSION:
        raise ValueError(
            f"Reference {path} has format_version {document.get('format_version')!r}, not {FORMAT_VERSION}"
        )
    missing = [key for key in _DOCUMENT_KEYS if key not in document]
    unknown = [key for key in document if key not in _DOCUMENT_KEYS]
    if missing or unknown:
        raise ValueError(f"Reference {path} has missing keys {missing} or unknown keys {unknown}")
    _check_choice("role", document["role"], ROLES, path)
    _check_choice("format", document["format"], FORMATS, path)
    _check_choice("strictness", document["strictness"], STRICTNESS_LEVELS, path)
    if not isinstance(document["check_field_order"], bool):
        raise ValueError(f"Reference {path}: check_field_order must be true or false")

    return ReferenceSchema(
        name=str(document["name"]),
        product=str(document["product"]),
        role=document["role"],
        format=document["format"],
        captured_from=document["captured_from"],
        layer=document["layer"],
        captured_at=str(document["captured_at"]),
        check_field_order=document["check_field_order"],
        strictness=document["strictness"],
        fields=_fields_frame(document["fields"], document["domains"], path),
    )


def _fields_and_domains(schema: pd.DataFrame) -> dict[str, Any]:
    """Split a schema dataframe into a reference's `fields` list and `domains` mapping."""
    properties = [column for column in _FIELD_PROPERTIES if column in schema.columns]
    fields = []
    domains: dict[str, Any] = {}
    for _, row in schema.iterrows():
        field = {prop: _plain_value(row[prop]) for prop in properties}
        fields.append(field)
        if field.get("domain"):
            domains[field["domain"]] = row["domain_definition"]
    return {"fields": fields, "domains": dict(sorted(domains.items()))}


def _fields_frame(fields: Any, domains: Any, path: Path) -> pd.DataFrame:
    """Rebuild a schema dataframe from a reference's `fields` and `domains`."""
    if not isinstance(fields, list) or not fields or not all(isinstance(f, dict) for f in fields):
        raise ValueError(f"Reference {path}: fields must be a non-empty list of mappings")
    if not isinstance(domains, dict):
        raise ValueError(f"Reference {path}: domains must be a mapping")

    properties = list(fields[0])
    unknown = [prop for prop in properties if prop not in _FIELD_PROPERTIES]
    missing = [prop for prop in _REQUIRED_FIELD_PROPERTIES if prop not in properties]
    if unknown or missing:
        raise ValueError(f"Reference {path}: fields have unknown properties {unknown} or lack {missing}")
    for field in fields:
        if set(field) != set(properties):
            raise ValueError(
                f"Reference {path}: field {field.get('name')!r} doesn't have the same properties as the others"
            )

    frame = pd.DataFrame(fields, columns=[prop for prop in _FIELD_PROPERTIES if prop in properties])
    if "domain" in frame.columns:
        undefined = sorted({d for d in frame["domain"] if d and d not in domains})
        if undefined:
            raise ValueError(f"Reference {path}: domains {undefined} are used by fields but not defined")
        frame["domain_definition"] = [domains[d] if d else None for d in frame["domain"]]

    try:
        return _normalize_types(frame)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Reference {path}: a field property has the wrong kind of value ({exc})") from exc


def _dataset_format(dataset: Path | str) -> str:
    """Return the reference format for a dataset: sde, gdb, shp or rest.

    Raises:
        ValueError: the dataset isn't one of those.
    """
    if rest_schema.is_rest_url(dataset) or rest_schema.is_item_id(dataset):
        return "rest"
    suffix = _dataset_path(dataset).suffix.lower()
    if suffix in (".sde", ".gdb", ".shp"):
        return suffix[1:]
    raise ValueError(f"Can't make a reference from {dataset}: expected an .sde, .gdb or .shp path, or a REST source")


def _dataset_path(dataset: Path | str) -> Path:
    """A file dataset as a Path, without the trailing separator a .gdb folder path may have."""
    return Path(str(dataset).rstrip("/\\"))


def _default_name(dataset: Path | str, layer: str | None, dataset_format: str) -> str:
    """The table part of the layer name, or else the dataset's file name."""
    if layer and not layer.isdigit():
        return layer.split(".")[-1]
    if dataset_format == "rest":
        raise ValueError("A name is required for a REST reference without a layer name")
    return _dataset_path(dataset).stem


def _captured_from(dataset: Path | str, dataset_format: str) -> str | None:
    """Where the schema came from, without connection details or local folders."""
    if dataset_format == "rest":
        return str(dataset)
    if dataset_format == "sde":
        return None
    return _dataset_path(dataset).name


def _check_choice(label: str, value: Any, choices: tuple[str, ...], path: Path | None = None) -> None:
    if value not in choices:
        where = f"Reference {path}: " if path else ""
        raise ValueError(f"{where}{label} must be one of {', '.join(choices)}, not {value!r}")
