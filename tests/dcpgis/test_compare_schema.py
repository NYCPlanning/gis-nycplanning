import json

import pytest

from dcpgis.compare_schema import main
from dcpgis.validate import reference_schema
from dcpgis.validate import schema as validate_schema
from tests.dcpgis.validate.test_sde_readonly import OS_AUTH_PROPERTIES, _sde_file, _with


def _run_cli(monkeypatch, *args):
    """Run the command line with `args` and return its exit code."""
    monkeypatch.setattr("sys.argv", ["dcpgis-compare-schema", *map(str, args)])
    with pytest.raises(SystemExit) as excinfo:
        main()
    return excinfo.value.code


def _reference_csv(tmp_path, schema):
    path = tmp_path / "reference_schema.csv"
    schema.to_csv(path, index=False)
    return path


@pytest.fixture
def shp_schema(temp_shp_nonzipped):
    return validate_schema.get_dataset_schema(temp_shp_nonzipped)


# --- Comparing -------------------------------------------------------------------------------


def test_main_exits_zero_on_match(temp_shp_nonzipped, monkeypatch, capsys):
    assert _run_cli(monkeypatch, "--test", temp_shp_nonzipped, "--reference", temp_shp_nonzipped) == 0
    assert capsys.readouterr().out.startswith("Schemas match")


def test_main_exits_nonzero_on_mismatch(temp_shp_nonzipped, tmp_path, monkeypatch, capsys):
    reference_csv = tmp_path / "reference_schema.csv"
    reference_csv.write_text("name,type,length\nZONEDIST,String,10\n")

    assert _run_cli(monkeypatch, "--test", temp_shp_nonzipped, "--reference", reference_csv) == 1
    assert "ZONEDIST" in capsys.readouterr().out


def test_main_exits_zero_when_there_are_only_warnings(temp_shp_nonzipped, shp_schema, tmp_path, monkeypatch, capsys):
    shp_schema.loc[shp_schema["name"] == "ZONEDIST", "length"] = 10

    assert _run_cli(monkeypatch, "--test", temp_shp_nonzipped, "--reference", _reference_csv(tmp_path, shp_schema)) == 0
    assert capsys.readouterr().out.startswith("Schema check passed with warnings")


def test_main_strict_order_detects_reordered_fields(temp_shp_nonzipped, shp_schema, tmp_path, monkeypatch, capsys):
    reference_csv = _reference_csv(tmp_path, shp_schema.iloc[::-1])

    assert _run_cli(monkeypatch, "--test", temp_shp_nonzipped, "--reference", reference_csv, "--strict-order") == 1
    assert "reordered" in capsys.readouterr().out


def test_main_ignores_field_order_without_strict_order_flag(
    temp_shp_nonzipped, shp_schema, tmp_path, monkeypatch, capsys
):
    reference_csv = _reference_csv(tmp_path, shp_schema.iloc[::-1])

    assert _run_cli(monkeypatch, "--test", temp_shp_nonzipped, "--reference", reference_csv) == 0
    assert capsys.readouterr().out.startswith("Schemas match")


def test_strictness_flag_sets_the_level(temp_shp_nonzipped, shp_schema, tmp_path, monkeypatch):
    shp_schema.loc[shp_schema["name"] == "ZONEDIST", "name"] = "zonedist"
    reference_csv = _reference_csv(tmp_path, shp_schema)
    compare = ["--test", temp_shp_nonzipped, "--reference", reference_csv]

    assert _run_cli(monkeypatch, *compare) == 0  # standard ignores name case
    assert _run_cli(monkeypatch, *compare, "--strictness", "strict") == 1


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ([], 1),
        (["--ignore-fields", "EDITOR,NOTES"], 0),
        (["--warn-on", "added"], 0),
        (["--ignore-properties", "added"], 0),
    ],
)
def test_override_flags_adjust_single_rules(temp_shp_nonzipped, shp_schema, tmp_path, monkeypatch, flags, expected):
    reference_csv = _reference_csv(tmp_path, shp_schema[shp_schema["name"] != "EDITOR"])

    assert _run_cli(monkeypatch, "--test", temp_shp_nonzipped, "--reference", reference_csv, *flags) == expected


def test_fail_on_turns_a_warning_into_a_failure(temp_shp_nonzipped, shp_schema, tmp_path, monkeypatch):
    shp_schema.loc[shp_schema["name"] == "ZONEDIST", "length"] = 10
    compare = ["--test", temp_shp_nonzipped, "--reference", _reference_csv(tmp_path, shp_schema)]

    assert _run_cli(monkeypatch, *compare) == 0
    assert _run_cli(monkeypatch, *compare, "--fail-on", "length") == 1


def test_unknown_rule_is_refused(temp_shp_nonzipped, monkeypatch, capsys):
    exit_code = _run_cli(
        monkeypatch, "--test", temp_shp_nonzipped, "--reference", temp_shp_nonzipped, "--fail-on", "size"
    )

    assert exit_code == 2
    assert "Unknown rules in fail_on" in capsys.readouterr().err


def test_json_format_prints_the_report_as_json(temp_shp_nonzipped, shp_schema, tmp_path, monkeypatch, capsys):
    reference_csv = _reference_csv(tmp_path, shp_schema[shp_schema["name"] != "EDITOR"])

    assert _run_cli(monkeypatch, "--test", temp_shp_nonzipped, "--reference", reference_csv, "--format", "json") == 1
    report = json.loads(capsys.readouterr().out)
    assert (report["passed"], report["counts"]["fail"]) == (False, 1)
    assert report["findings"][0]["field"] == "EDITOR"


# --- Writing a reference ---------------------------------------------------------------------


def _write(monkeypatch, tmp_path, dataset, *flags):
    return _run_cli(
        monkeypatch,
        "--write-reference",
        "--dataset",
        dataset,
        "--product",
        "demo",
        "--role",
        "source",
        "--schemas-root",
        tmp_path,
        *flags,
    )


def test_write_reference_then_compare_against_it(temp_shp_nonzipped, tmp_path, monkeypatch, capsys):
    assert _write(monkeypatch, tmp_path, temp_shp_nonzipped, "--name", "parcels", "--strict-order") == 0
    path = tmp_path / "demo" / "schemas" / "source" / "parcels.schema.yml"
    assert capsys.readouterr().out.strip() == f"Wrote {path}"

    loaded = reference_schema.load_reference(path)
    assert (loaded.strictness, loaded.check_field_order) == ("strict", True)
    assert _run_cli(monkeypatch, "--test", temp_shp_nonzipped, "--reference", path) == 0


def test_write_reference_stores_the_strictness_flag(temp_shp_nonzipped, tmp_path, monkeypatch):
    assert _write(monkeypatch, tmp_path, temp_shp_nonzipped, "--strictness", "lenient") == 0

    path = tmp_path / "demo" / "schemas" / "source" / f"{temp_shp_nonzipped.stem}.schema.yml"
    assert reference_schema.load_reference(path).strictness == "lenient"


def test_write_reference_refuses_to_overwrite_unless_asked(temp_shp_nonzipped, tmp_path, monkeypatch, capsys):
    assert _write(monkeypatch, tmp_path, temp_shp_nonzipped) == 0
    assert _write(monkeypatch, tmp_path, temp_shp_nonzipped) == 2
    assert "already exists" in capsys.readouterr().err
    assert _write(monkeypatch, tmp_path, temp_shp_nonzipped, "--overwrite") == 0


# --- Flags in the wrong place ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--test", "a.shp"], "a comparison needs --reference"),
        (["--write-reference", "--dataset", "a.shp", "--role", "source"], "--write-reference needs --product"),
        (["--test", "a.shp", "--reference", "b.shp", "--product", "demo"], "--product can't be used with a comparison"),
        (
            [
                "--write-reference",
                "--dataset",
                "a.shp",
                "--product",
                "demo",
                "--role",
                "source",
                "--ignore-fields",
                "X",
            ],
            "--ignore-fields can't be used with --write-reference",
        ),
    ],
)
def test_missing_or_misplaced_flags_are_refused(monkeypatch, capsys, args, message):
    assert _run_cli(monkeypatch, *args) == 2
    assert message in capsys.readouterr().err


# --- Couldn't run ----------------------------------------------------------------------------


def test_main_refuses_a_database_login_connection_file(temp_shp_nonzipped, tmp_path, monkeypatch, capsys):
    properties = [*_with(OS_AUTH_PROPERTIES, AUTHENTICATION_MODE="DBMS"), ("PASSWORD", b"\x01\x02")]
    connection_file = _sde_file(tmp_path, properties, name="database_login.sde")

    exit_code = _run_cli(
        monkeypatch, "--test", connection_file, "--test-layer", "MAPS.Lots", "--reference", temp_shp_nonzipped
    )

    assert exit_code == 2
    assert "operating system authentication" in capsys.readouterr().err


def test_main_exits_with_distinct_code_when_reference_csv_is_malformed(
    temp_shp_nonzipped, tmp_path, monkeypatch, capsys
):
    reference_csv = tmp_path / "reference_schema.csv"
    reference_csv.write_text("name,type\nZONEDIST,String\n")

    assert _run_cli(monkeypatch, "--test", temp_shp_nonzipped, "--reference", reference_csv) == 2
    assert "missing columns" in capsys.readouterr().err


def test_main_exits_with_distinct_code_when_dataset_not_found(tmp_path, monkeypatch, capsys):
    missing_path = tmp_path / "does_not_exist.gdb"

    assert _run_cli(monkeypatch, "--test", missing_path, "--reference", missing_path) == 2
    captured = capsys.readouterr()
    assert "Comparison could not be run" in captured.err
    assert captured.out == ""
