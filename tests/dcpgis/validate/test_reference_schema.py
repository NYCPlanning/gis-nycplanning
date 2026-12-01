from pathlib import Path

import pandas as pd
import pytest
import yaml
from pandas.testing import assert_frame_equal

from dcpgis.validate import compare, reference_schema
from dcpgis.validate import schema as validate_schema

REPO_ROOT = Path(__file__).resolve().parents[3]
GDB_LAYER = "nyzd_one_row"


def _write(tmp_path, dataset, layer=None, file_name="ref.schema.yml", **kwargs):
    return reference_schema.write_reference_schema(dataset, tmp_path / file_name, layer, **kwargs)


def _rewrite(path, edit):
    """Load a reference file, apply `edit` to the parsed document, and save it."""
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    edit(document)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")


def _set_keys(path, **changes):
    """Change top-level keys in a reference file; None removes the key."""

    def edit(document):
        for key, value in changes.items():
            if value is None:
                document.pop(key)
            else:
                document[key] = value

    _rewrite(path, edit)


def _assert_names_only(text):
    """A reference must hold no paths, URLs or DATABASE.SCHEMA names."""
    document = yaml.safe_load(text)
    for key in ("name", "captured_from"):
        assert not any(mark in document[key] for mark in ("/", "\\", "http")), (key, document[key])
    assert "." not in document["name"]


# --- Writing and loading ---------------------------------------------------------------------


def test_shapefile_reference_round_trips(temp_shp_nonzipped, tmp_path):
    path = _write(tmp_path, temp_shp_nonzipped)
    loaded = reference_schema.load_reference(path)

    assert_frame_equal(loaded.fields, validate_schema.get_dataset_schema(temp_shp_nonzipped))
    assert (loaded.name, loaded.format, loaded.captured_from) == (
        temp_shp_nonzipped.stem,
        "shp",
        temp_shp_nonzipped.name,
    )
    _assert_names_only(path.read_text(encoding="utf-8"))


def test_geodatabase_reference_round_trips_with_domains(temp_gdb_nonzipped, tmp_path):
    path = _write(tmp_path, temp_gdb_nonzipped, GDB_LAYER)

    loaded = reference_schema.load_reference(path)
    document = yaml.safe_load(path.read_text(encoding="utf-8"))

    assert_frame_equal(loaded.fields, validate_schema.get_dataset_schema(temp_gdb_nonzipped, layer=GDB_LAYER))
    assert list(document["domains"]) == ["DCMSCLBoro_name_1"]
    assert document["domains"]["DCMSCLBoro_name_1"]["values"]["Bronx"] == "The Bronx"
    assert (loaded.name, loaded.captured_from) == (GDB_LAYER, temp_gdb_nonzipped.name)
    _assert_names_only(path.read_text(encoding="utf-8"))


def test_reference_file_is_readable(temp_shp_nonzipped, tmp_path):
    text = _write(tmp_path, temp_shp_nonzipped).read_text(encoding="utf-8")

    # Settings first, then one line per field.
    assert text.startswith(f"format_version: 1\nname: {temp_shp_nonzipped.stem}\nformat: shp\n")
    assert "- {name: ZONEDIST, type: String, length: 15, precision: null, scale: null}" in text


def test_sde_reference_records_names_but_no_connection_details(tmp_path, monkeypatch):
    schema = pd.DataFrame(
        [
            {
                "name": "OBJECTID",
                "type": "OID",
                "length": 4,
                "nullable": False,
                "precision": 10,
                "scale": 0,
                "alias": "OBJECTID",
                "domain": None,
                "domain_definition": None,
            }
        ]
    )
    monkeypatch.setattr(reference_schema, "get_dataset_schema", lambda dataset, layer: schema)

    path = _write(tmp_path, tmp_path / "connections" / "reader.sde", "GIS.MAPS.Lots")
    text = path.read_text(encoding="utf-8")
    loaded = reference_schema.load_reference(path)

    assert (loaded.name, loaded.format, loaded.captured_from) == ("Lots", "sde", "SDE")
    assert "connections" not in text and "reader.sde" not in text and "MAPS" not in text
    _assert_names_only(text)


def test_reference_paths_follow_the_layout(tmp_path):
    source = reference_schema.reference_path("demo", "source", "parcels", "sde", tmp_path)
    output = reference_schema.reference_path("demo", "output", "parcels", "shp", tmp_path)

    assert source == tmp_path / "demo" / "schemas" / "source" / "parcels.schema.yml"
    assert output == tmp_path / "demo" / "schemas" / "output" / "parcels.shp.schema.yml"


def test_write_creates_missing_folders(temp_shp_nonzipped, tmp_path):
    path = _write(tmp_path, temp_shp_nonzipped, file_name="demo/schemas/output/parcels.shp.schema.yml")

    assert path.exists()


def test_existing_reference_is_not_overwritten_unless_asked(temp_shp_nonzipped, tmp_path):
    path = _write(tmp_path, temp_shp_nonzipped)
    _set_keys(path, captured_at="2000-01-01")

    with pytest.raises(ValueError, match="already exists"):
        _write(tmp_path, temp_shp_nonzipped)
    assert reference_schema.load_reference(path).captured_at == "2000-01-01"

    _write(tmp_path, temp_shp_nonzipped, overwrite=True)
    assert reference_schema.load_reference(path).captured_at != "2000-01-01"


def test_write_rejects_an_unknown_strictness(temp_shp_nonzipped, tmp_path):
    with pytest.raises(ValueError, match="strictness must be one of strict, standard, lenient"):
        _write(tmp_path, temp_shp_nonzipped, strictness="loose")


def test_write_rejects_a_path_that_isnt_yaml(temp_shp_nonzipped, tmp_path):
    with pytest.raises(ValueError, match=r"must end in \.yml or \.yaml"):
        _write(tmp_path, temp_shp_nonzipped, file_name="parcels.txt")
    assert not (tmp_path / "parcels.txt").exists()


# --- Checking a loaded reference -------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"format_version": 2}, "format_version 2"),
        ({"strictness": None}, r"missing keys \['strictness'\]"),
        ({"notes": "hand-written"}, r"unknown keys \['notes'\]"),
        ({"format": "csv"}, "format must be one of"),
        ({"captured_from": ""}, "captured_from must be a non-empty name"),
        ({"fields": []}, "fields must be a non-empty list"),
    ],
)
def test_invalid_reference_files_are_rejected(temp_shp_nonzipped, tmp_path, changes, message):
    path = _write(tmp_path, temp_shp_nonzipped)
    _set_keys(path, **changes)

    with pytest.raises(ValueError, match=message):
        reference_schema.load_reference(path)


def test_fields_must_share_the_same_properties(temp_shp_nonzipped, tmp_path):
    path = _write(tmp_path, temp_shp_nonzipped)
    _rewrite(path, lambda document: document["fields"][2].pop("precision"))

    with pytest.raises(ValueError, match="doesn't have the same properties"):
        reference_schema.load_reference(path)


def test_domain_used_but_not_defined_is_rejected(temp_gdb_nonzipped, tmp_path):
    path = _write(tmp_path, temp_gdb_nonzipped, GDB_LAYER)
    _set_keys(path, domains={})

    with pytest.raises(ValueError, match=r"domains \['DCMSCLBoro_name_1'\] are used by fields but not defined"):
        reference_schema.load_reference(path)


def test_wrong_kind_of_value_is_rejected(temp_shp_nonzipped, tmp_path):
    path = _write(tmp_path, temp_shp_nonzipped)
    _rewrite(path, lambda document: document["fields"][2].update(length="fifteen"))

    with pytest.raises(ValueError, match="wrong kind of value"):
        reference_schema.load_reference(path)


# --- Comparing against a reference -----------------------------------------------------------


def test_comparing_against_a_reference_matches_comparing_against_the_dataset(temp_gdb_nonzipped, tmp_path):
    path = _write(tmp_path, temp_gdb_nonzipped, GDB_LAYER)

    assert compare.compare_schema(test=temp_gdb_nonzipped, reference=path, test_layer=GDB_LAYER).is_match


def test_a_strict_reference_checks_field_order(temp_shp_nonzipped, tmp_path):
    path = _write(tmp_path, temp_shp_nonzipped)
    _rewrite(path, lambda document: document["fields"].reverse())

    assert not compare.compare_schema(test=temp_shp_nonzipped, reference=path).reordered_fields.empty
    assert compare.compare_schema(test=temp_shp_nonzipped, reference=path, strictness="standard").is_match


def test_the_dataset_name_is_not_compared(temp_shp_nonzipped, tmp_path):
    path = _write(tmp_path, temp_shp_nonzipped)
    _set_keys(path, name="something_else", captured_from="something_else.shp")

    assert compare.compare_schema(test=temp_shp_nonzipped, reference=path).is_match


# --- Committed references --------------------------------------------------------------------


def test_every_committed_reference_loads():
    for path in sorted((REPO_ROOT / "processes").glob("*/schemas/*/*.schema.yml")):
        reference = reference_schema.load_reference(path)
        _assert_names_only(path.read_text(encoding="utf-8"))
        assert reference.name
