from pathlib import Path

import pandas as pd
import pytest
import yaml
from pandas.testing import assert_frame_equal

from dcpgis.compare_schema import main
from dcpgis.validate import reference_schema
from dcpgis.validate import schema as validate_schema

REPO_ROOT = Path(__file__).resolve().parents[3]
GDB_LAYER = "nyzd_one_row"


def _write(tmp_path, dataset, layer=None, **kwargs):
    kwargs.setdefault("product", "demo")
    kwargs.setdefault("role", "source")
    return reference_schema.write_reference_schema(dataset, layer, schemas_root=tmp_path, **kwargs)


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


def _reverse_fields(path):
    _rewrite(path, lambda document: document["fields"].reverse())


# --- Writing and loading ---------------------------------------------------------------------


def test_shapefile_reference_round_trips(temp_shp_nonzipped, tmp_path):
    loaded = reference_schema.load_reference(_write(tmp_path, temp_shp_nonzipped))

    assert_frame_equal(loaded.fields, validate_schema.get_dataset_schema(temp_shp_nonzipped))
    assert (loaded.format, loaded.role, loaded.product) == ("shp", "source", "demo")
    assert loaded.captured_from == temp_shp_nonzipped.name


def test_geodatabase_reference_round_trips_with_domains(temp_gdb_nonzipped, tmp_path):
    path = _write(tmp_path, temp_gdb_nonzipped, GDB_LAYER)

    loaded = reference_schema.load_reference(path)
    document = yaml.safe_load(path.read_text(encoding="utf-8"))

    assert_frame_equal(loaded.fields, validate_schema.get_dataset_schema(temp_gdb_nonzipped, layer=GDB_LAYER))
    assert list(document["domains"]) == ["DCMSCLBoro_name_1"]
    assert document["domains"]["DCMSCLBoro_name_1"]["values"]["Bronx"] == "The Bronx"
    assert loaded.captured_from == temp_gdb_nonzipped.name


def test_reference_file_is_readable(temp_shp_nonzipped, tmp_path):
    text = _write(tmp_path, temp_shp_nonzipped, name="parcels").read_text(encoding="utf-8")

    # Settings first, then one line per field.
    assert text.startswith("format_version: 1\nname: parcels\n")
    assert "- {name: ZONEDIST, type: String, length: 15, precision: null, scale: null}" in text


def test_sde_reference_records_the_layer_but_no_connection_details(tmp_path, monkeypatch):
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

    path = _write(tmp_path, tmp_path / "connections" / "reader.sde", "MAPS.Lots")
    text = path.read_text(encoding="utf-8")

    assert path == tmp_path / "demo" / "schemas" / "source" / "Lots.schema.yml"
    assert "captured_from: null\nlayer: MAPS.Lots\n" in text
    assert "connections" not in text and "reader.sde" not in text


# --- Where references go ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("role", "dataset_format", "file_name"),
    [("source", "sde", "parcels.schema.yml"), ("output", "shp", "parcels.shp.schema.yml")],
)
def test_reference_paths_follow_the_layout(tmp_path, role, dataset_format, file_name):
    path = reference_schema.reference_path("demo", role, "parcels", dataset_format, tmp_path)

    assert path == tmp_path / "demo" / "schemas" / role / file_name


def test_output_references_for_each_format_sit_side_by_side(temp_shp_nonzipped, temp_gdb_nonzipped, tmp_path):
    shp = _write(tmp_path, temp_shp_nonzipped, role="output", name="parcels")
    gdb = _write(tmp_path, temp_gdb_nonzipped, GDB_LAYER, role="output", name="parcels")

    assert (shp.name, gdb.name) == ("parcels.shp.schema.yml", "parcels.gdb.schema.yml")


def test_existing_reference_is_not_overwritten_unless_asked(temp_shp_nonzipped, tmp_path):
    path = _write(tmp_path, temp_shp_nonzipped)
    _set_keys(path, captured_at="2000-01-01")

    with pytest.raises(ValueError, match="already exists"):
        _write(tmp_path, temp_shp_nonzipped)
    assert reference_schema.load_reference(path).captured_at == "2000-01-01"

    _write(tmp_path, temp_shp_nonzipped, overwrite=True)
    assert reference_schema.load_reference(path).captured_at != "2000-01-01"


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"role": "input"}, "role must be one of source, output"),
        ({"strictness": "loose"}, "strictness must be one of strict, standard, lenient"),
    ],
)
def test_write_rejects_unknown_choices(temp_shp_nonzipped, tmp_path, kwargs, message):
    with pytest.raises(ValueError, match=message):
        _write(tmp_path, temp_shp_nonzipped, **kwargs)


def test_rest_reference_without_a_layer_name_needs_a_name(tmp_path):
    with pytest.raises(ValueError, match="A name is required"):
        _write(tmp_path, "https://services.example.com/arcgis/rest/services/demo/FeatureServer/0")


# --- Checking a loaded reference -------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"format_version": 2}, "format_version 2"),
        ({"strictness": None}, r"missing keys \['strictness'\]"),
        ({"notes": "hand-written"}, r"unknown keys \['notes'\]"),
        ({"role": "input"}, "role must be one of"),
        ({"check_field_order": "yes"}, "check_field_order must be true or false"),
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

    assert validate_schema.compare_schema(test=temp_gdb_nonzipped, reference=path, test_layer=GDB_LAYER).is_match


def test_reference_check_field_order_is_used_unless_overridden(temp_shp_nonzipped, tmp_path):
    path = _write(tmp_path, temp_shp_nonzipped, check_field_order=True)
    _reverse_fields(path)

    assert not validate_schema.compare_schema(test=temp_shp_nonzipped, reference=path).reordered_fields.empty
    assert validate_schema.compare_schema(test=temp_shp_nonzipped, reference=path, check_field_order=False).is_match


def test_cli_accepts_a_reference_and_uses_its_field_order_setting(temp_shp_nonzipped, tmp_path, monkeypatch, capsys):
    path = _write(tmp_path, temp_shp_nonzipped, check_field_order=True)
    _reverse_fields(path)
    monkeypatch.setattr(
        "sys.argv", ["dcpgis-compare-schema", "--test", str(temp_shp_nonzipped), "--reference", str(path)]
    )

    with pytest.raises(SystemExit) as excinfo:
        main()

    assert excinfo.value.code == 1
    assert "Fields with changed positions" in capsys.readouterr().out


# --- Committed references --------------------------------------------------------------------


def test_every_committed_reference_loads():
    for path in sorted((REPO_ROOT / "processes").glob("*/schemas/*/*.schema.yml")):
        reference_schema.load_reference(path)
