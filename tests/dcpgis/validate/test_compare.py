import json
import logging

import pandas as pd
import pytest
from pandas.testing import assert_frame_equal

from dcpgis.validate import compare, reference_schema
from dcpgis.validate import schema as validate_schema
from dcpgis.validate.strictness import Overrides


def test_load_reference_schema_from_csv(tmp_path):
    csv_path = tmp_path / "reference_schema.csv"
    csv_path.write_text("name,type,length\nZONEDIST,String,15\nSHAPE,Geometry,\n")

    schema = compare.load_reference_schema(csv_path)

    assert list(schema["name"]) == ["ZONEDIST", "SHAPE"]
    assert list(schema["type"]) == ["String", "Geometry"]


def test_load_reference_schema_rejects_csv_missing_a_column(tmp_path):
    csv_path = tmp_path / "reference_schema.csv"
    csv_path.write_text("name,type\nZONEDIST,String\n")

    with pytest.raises(ValueError, match=r"missing columns: \['length'\]"):
        compare.load_reference_schema(csv_path)


def test_load_reference_schema_from_dataset(temp_shp_nonzipped):
    schema = compare.load_reference_schema(temp_shp_nonzipped)

    assert_frame_equal(schema, validate_schema.get_dataset_schema(temp_shp_nonzipped))


def test_compare_schema_identical(temp_shp_nonzipped):
    diff = compare.compare_schema(test=temp_shp_nonzipped, reference=temp_shp_nonzipped)

    assert diff.is_match
    assert diff.added_fields.empty
    assert diff.removed_fields.empty
    assert diff.changed_fields.empty
    assert diff.reordered_fields.empty


def test_compare_schema_detects_added_removed_and_changed_fields(temp_shp_nonzipped, tmp_path):
    actual_schema = validate_schema.get_dataset_schema(temp_shp_nonzipped)

    # Start from the real schema, then change it: without EDITOR (so it's added in the
    # test), with an extra NOTES (removed from the test), and with a shorter ZONEDIST.
    zonedist_length = int(actual_schema.loc[actual_schema["name"] == "ZONEDIST", "length"].item())
    reference_schema = actual_schema.loc[actual_schema["name"] != "EDITOR"].copy()
    reference_schema.loc[reference_schema["name"] == "ZONEDIST", "length"] = zonedist_length - 5
    reference_schema = pd.concat(
        [reference_schema, pd.DataFrame([{"name": "NOTES", "type": "String", "length": 255}])],
        ignore_index=True,
    )

    csv_path = tmp_path / "reference_schema.csv"
    reference_schema.to_csv(csv_path, index=False)

    diff = compare.compare_schema(test=temp_shp_nonzipped, reference=csv_path)

    assert not diff.is_match
    assert list(diff.added_fields["name"]) == ["EDITOR"]
    assert list(diff.removed_fields["name"]) == ["NOTES"]
    assert list(diff.changed_fields["name"]) == ["ZONEDIST"]
    assert diff.changed_fields.to_dict("records") == [
        {"name": "ZONEDIST", "property": "length", "test": zonedist_length, "reference": zonedist_length - 5}
    ]
    # At the default (standard) level, added and removed fields fail and a length change warns.
    assert {f.field for f in diff.failures} == {"EDITOR", "NOTES"}
    assert [(f.field, f.property) for f in diff.warnings] == [("ZONEDIST", "length")]
    assert not diff.passed


def _gdb_schema_frame(**overrides):
    """A one-field schema with every geodatabase column, for diff_schemas tests."""
    record = {
        "name": "BORO",
        "type": "String",
        "length": 1,
        "nullable": True,
        "alias": "Borough",
        "domain": "D_BORO",
        "domain_definition": {"type": "coded", "values": {"1": "Manhattan"}},
    }
    return pd.DataFrame([{**record, **overrides}])


@pytest.mark.parametrize(
    ("prop", "test_value", "reference_value"),
    [
        ("nullable", False, True),
        ("alias", "Boro", "Borough"),
        ("domain", None, "D_BORO"),
        (
            "domain_definition",
            {"type": "coded", "values": {"1": "Manhattan", "2": "Bronx"}},
            {"type": "coded", "values": {"1": "Manhattan"}},
        ),
    ],
)
def test_diff_schemas_reports_each_changed_property(prop, test_value, reference_value):
    test = _gdb_schema_frame(**{prop: test_value})
    reference = _gdb_schema_frame(**{prop: reference_value})

    diff = compare.diff_schemas(test, reference)

    assert diff.changed_fields.to_dict("records") == [
        {"name": "BORO", "property": prop, "test": test_value, "reference": reference_value}
    ]


def test_diff_schemas_skips_nullable_and_alias_when_one_side_is_empty():
    test = _gdb_schema_frame(nullable=None, alias=None)
    reference = _gdb_schema_frame(nullable=False, alias="Something else")

    assert compare.diff_schemas(test, reference).is_match


def test_diff_schemas_compares_only_properties_both_schemas_have(temp_shp_nonzipped, temp_gdb_nonzipped):
    # A shapefile has precision/scale but no nullable/alias/domain; a geodatabase the
    # reverse. Only type and length can differ, plus names of system fields paired by role.
    diff = compare.compare_schema(test=temp_shp_nonzipped, reference=temp_gdb_nonzipped, reference_layer="nyzd_one_row")

    assert set(diff.changed_fields["property"]) <= {"type", "length", "name"}
    assert ("OBJECTID", "FID", "matched by role") in [
        (f.field, f.test, f.note) for f in diff.findings if f.property == "name"
    ]


def test_csv_reference_keeps_property_columns_and_drops_domain_definition(temp_gdb_nonzipped, tmp_path):
    schema = validate_schema.get_dataset_schema(temp_gdb_nonzipped, layer="nyzd_one_row")
    csv_path = tmp_path / "reference_schema.csv"
    schema.to_csv(csv_path, index=False)

    reference = compare.load_reference_schema(csv_path)

    assert list(reference.columns) == ["name", "type", "length", "nullable", "alias", "domain"]
    assert compare.diff_schemas(schema, reference).is_match


def test_field_name_case_fails_at_strict_and_is_noted_at_standard(temp_shp_nonzipped, tmp_path):
    actual_schema = validate_schema.get_dataset_schema(temp_shp_nonzipped)
    reference_schema = actual_schema.copy()
    reference_schema.loc[reference_schema["name"] == "ZONEDIST", "name"] = "zonedist"

    csv_path = tmp_path / "reference_schema.csv"
    reference_schema.to_csv(csv_path, index=False)

    strict = compare.compare_schema(test=temp_shp_nonzipped, reference=csv_path, strictness="strict")
    standard = compare.compare_schema(test=temp_shp_nonzipped, reference=csv_path)

    assert (list(strict.added_fields["name"]), list(strict.removed_fields["name"])) == (["ZONEDIST"], ["zonedist"])
    assert not strict.passed
    assert standard.passed
    assert [(f.field, f.property, f.severity, f.note) for f in standard.findings] == [
        ("zonedist", "name", "info", "names differ in case")
    ]


def test_compare_schema_field_order_ignored_by_default(temp_shp_nonzipped, tmp_path):
    actual_schema = validate_schema.get_dataset_schema(temp_shp_nonzipped)
    reordered_schema = actual_schema.iloc[::-1].reset_index(drop=True)

    csv_path = tmp_path / "reference_schema.csv"
    reordered_schema.to_csv(csv_path, index=False)

    diff = compare.compare_schema(test=temp_shp_nonzipped, reference=csv_path)

    assert diff.is_match
    assert diff.reordered_fields.empty


def test_compare_schema_strict_order_detects_reordered_fields(temp_shp_nonzipped, tmp_path):
    actual_schema = validate_schema.get_dataset_schema(temp_shp_nonzipped)
    reordered_schema = actual_schema.iloc[::-1].reset_index(drop=True)

    csv_path = tmp_path / "reference_schema.csv"
    reordered_schema.to_csv(csv_path, index=False)

    diff = compare.compare_schema(test=temp_shp_nonzipped, reference=csv_path, check_field_order=True)

    assert not diff.is_match
    assert set(diff.reordered_fields["name"]) == set(actual_schema["name"])


# --- Strictness ------------------------------------------------------------------------------


def _schema(*fields, **columns):
    """A schema dataframe from (name, type, length) tuples, plus optional per-field columns."""
    frame = pd.DataFrame(fields, columns=["name", "type", "length"])
    for column, values in columns.items():
        frame[column] = values
    return frame


@pytest.mark.parametrize(
    ("strictness", "expected"),
    [("strict", "fail"), ("standard", "warn"), ("lenient", "info")],
)
def test_an_alias_change_is_graded_by_level(strictness, expected):
    test = _schema(("BORO", "String", 1), alias=["Boro"])
    reference = _schema(("BORO", "String", 1), alias=["Borough"])

    diff = compare.diff_schemas(test, reference, strictness=strictness)

    assert [f.severity for f in diff.findings] == [expected]


@pytest.mark.parametrize(("strictness", "expected"), [("strict", "fail"), ("lenient", "warn")])
def test_an_added_field_is_graded_by_level(strictness, expected):
    test = _schema(("BORO", "String", 1), ("NOTES", "String", 50))
    reference = _schema(("BORO", "String", 1))

    assert [f.severity for f in compare.diff_schemas(test, reference, strictness=strictness).findings] == [expected]


def test_system_fields_pair_by_role_except_at_strict():
    test = _schema(("FID", "OID", 4), ("Shape", "Geometry", 0), ("Shape_Leng", "Double", 8))
    reference = _schema(("OBJECTID", "OID", 4), ("SHAPE", "Geometry", 0), ("Shape_Length", "Double", 8))

    standard = compare.diff_schemas(test, reference)
    strict = compare.diff_schemas(test, reference, strictness="strict")

    assert standard.passed
    assert {(f.field, f.test, f.note) for f in standard.findings} == {
        ("OBJECTID", "FID", "matched by role"),
        ("SHAPE", "Shape", "matched by role"),
        ("Shape_Length", "Shape_Leng", "matched by role"),
    }
    assert {f.kind for f in strict.failures} == {"added", "removed"}


def test_shapefile_cut_names_pair_only_at_lenient():
    test = _schema(("DESCRIPTIO", "String", 254))
    reference = _schema(("DESCRIPTION", "String", 254))

    lenient = compare.diff_schemas(test, reference, strictness="lenient")
    standard = compare.diff_schemas(test, reference)

    assert [(f.property, f.note) for f in lenient.findings] == [("name", "shapefile name cut to 10 characters")]
    assert {f.kind for f in standard.findings} == {"added", "removed"}


def test_ambiguous_loose_matches_are_not_paired():
    test = _schema(("Name", "String", 10), ("NAME", "String", 10))
    reference = _schema(("name", "String", 10))

    diff = compare.diff_schemas(test, reference)

    assert sorted(f.kind for f in diff.findings) == ["added", "added", "removed"]


def test_similar_types_are_noted_only_at_lenient():
    test = _schema(("LOT", "SmallInteger", 2))
    reference = _schema(("LOT", "Integer", 2))

    lenient = compare.diff_schemas(test, reference, strictness="lenient")
    standard = compare.diff_schemas(test, reference)

    assert [(f.severity, f.note) for f in lenient.findings] == [("info", "similar types")]
    assert [f.severity for f in standard.findings] == ["fail"]


def test_unknown_strictness_is_rejected():
    with pytest.raises(ValueError, match="Unknown strictness 'loose'"):
        compare.diff_schemas(_schema(("A", "String", 1)), _schema(("A", "String", 1)), strictness="loose")


# --- Overrides -------------------------------------------------------------------------------


def test_overrides_adjust_single_rules():
    test = _schema(("BORO", "String", 2), ("NOTES", "String", 50), ("EDITED", "Date", 8))
    reference = _schema(("BORO", "String", 1), ("EDITED", "Date", 8), ("GONE", "String", 5))
    overrides = Overrides.of(ignore_fields=["gone"], fail_on=["length"], warn_on=["added"])

    diff = compare.diff_schemas(test, reference, overrides=overrides)

    assert {(f.field, f.severity, f.note) for f in diff.findings} == {
        ("BORO", "fail", ""),
        ("NOTES", "warn", ""),
        ("GONE", "info", "field ignored"),
    }


def test_ignored_properties_are_noted_not_hidden():
    test = _schema(("BORO", "String", 2))
    reference = _schema(("BORO", "String", 1))

    diff = compare.diff_schemas(test, reference, overrides=Overrides.of(ignore_properties=["length"]))

    assert [(f.severity, f.note) for f in diff.findings] == [("info", "length ignored")]


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"fail_on": ["size"]}, r"Unknown rules in fail_on: \['size'\]"),
        ({"fail_on": ["alias"], "warn_on": ["alias"]}, "both fail_on and warn_on"),
    ],
)
def test_invalid_overrides_are_rejected(kwargs, message):
    with pytest.raises(ValueError, match=message):
        Overrides.of(**kwargs)


# --- Reports ---------------------------------------------------------------------------------


@pytest.fixture
def mixed_diff():
    """One failure (removed), one warning (length) and one note (case)."""
    test = _schema(("boro", "String", 2))
    reference = _schema(("BORO", "String", 1), ("GONE", "String", 5))
    return compare.diff_schemas(test, reference)


def test_text_report_has_a_summary_and_a_section_per_severity(mixed_diff):
    text = str(mixed_diff)

    assert text.startswith("Schema check failed (strictness: standard): 1 failed, 1 warned, 1 noted.")
    assert text.index("Failures:") < text.index("Warnings:") < text.index("Notes:")


def test_json_report_round_trips(mixed_diff):
    report = json.loads(mixed_diff.to_json())

    assert report["passed"] is False
    assert report["counts"] == {"fail": 1, "warn": 1, "info": 1}
    assert {finding["field"] for finding in report["findings"]} == {"BORO", "GONE"}


def test_log_uses_a_level_per_severity(mixed_diff, caplog):
    logger = logging.getLogger("schema-check-test")

    with caplog.at_level("DEBUG", logger="schema-check-test"):
        mixed_diff.log(logger)

    messages = {(record.levelname, record.getMessage()) for record in caplog.records}
    assert ("ERROR", "removed GONE: test=None reference='String(5)'") in messages
    assert ("WARNING", "changed BORO length: test=2 reference=1") in messages
    assert ("DEBUG", "changed BORO name: test='boro' reference='BORO' (names differ in case)") in messages
    assert caplog.records[-1].levelname == "INFO"
    assert caplog.records[-1].getMessage().startswith("Schema check failed")


def test_raise_for_failures_only_raises_on_failures(mixed_diff):
    with pytest.raises(compare.SchemaCheckFailed, match="1 failed") as excinfo:
        mixed_diff.raise_for_failures()
    assert excinfo.value.diff is mixed_diff

    warn_only = compare.diff_schemas(_schema(("BORO", "String", 2)), _schema(("BORO", "String", 1)))
    warn_only.raise_for_failures()
    assert warn_only.summary().startswith("Schema check passed with warnings")


def test_compare_schema_records_what_was_compared_and_uses_the_references_strictness(temp_shp_nonzipped, tmp_path):
    path = reference_schema.write_reference_schema(
        temp_shp_nonzipped, product="demo", role="source", schemas_root=tmp_path, strictness="lenient"
    )
    # Drop EDITOR from the reference, so the test dataset has an extra field.
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    path.write_text("".join(line for line in lines if not line.startswith("- {name: EDITOR,")), encoding="utf-8")

    diff = compare.compare_schema(test=temp_shp_nonzipped, reference=path)
    at_standard = compare.compare_schema(test=temp_shp_nonzipped, reference=path, strictness="standard")

    assert (diff.strictness, diff.passed) == ("lenient", True)  # an added field only warns at lenient
    assert (at_standard.strictness, at_standard.passed) == ("standard", False)
    assert (diff.test, diff.reference) == (str(temp_shp_nonzipped), str(path))
    assert diff.checked_at is not None
