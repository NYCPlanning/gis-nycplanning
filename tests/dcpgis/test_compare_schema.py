import pytest
import yaml

from dcpgis.compare_schema import main
from dcpgis.validate import reference_schema
from tests.dcpgis.validate.test_sde_readonly import OS_AUTH_PROPERTIES, _sde_file, _with


def _run_cli(monkeypatch, *args):
    """Run the command line with `args` and return its exit code."""
    monkeypatch.setattr("sys.argv", ["dcpgis-compare-schema", *map(str, args)])
    with pytest.raises(SystemExit) as excinfo:
        main()
    return excinfo.value.code


@pytest.fixture
def reference(temp_shp_nonzipped, tmp_path):
    """A strict reference written from the test shapefile; `edit` changes its fields."""
    path = reference_schema.write_reference_schema(temp_shp_nonzipped, tmp_path / "parcels.schema.yml")

    def edit(change):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        change(document["fields"])
        path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
        return path

    return edit


def _field(fields, name):
    return next(field for field in fields if field["name"] == name)


# --- compare ---------------------------------------------------------------------------------


def test_compare_exits_zero_on_match(temp_shp_nonzipped, monkeypatch, capsys):
    assert _run_cli(monkeypatch, "compare", temp_shp_nonzipped, temp_shp_nonzipped) == 0
    assert capsys.readouterr().out.startswith("Schemas match")


def test_compare_exits_one_on_a_failure(temp_shp_nonzipped, reference, monkeypatch, capsys):
    path = reference(lambda fields: fields.remove(_field(fields, "EDITOR")))

    assert _run_cli(monkeypatch, "compare", temp_shp_nonzipped, path) == 1
    assert "EDITOR" in capsys.readouterr().out


def test_compare_exits_zero_when_there_are_only_warnings(temp_shp_nonzipped, reference, monkeypatch, capsys):
    path = reference(lambda fields: _field(fields, "ZONEDIST").update(length=10))

    assert _run_cli(monkeypatch, "compare", temp_shp_nonzipped, path) == 0
    assert capsys.readouterr().out.startswith("Schema check passed with warnings")


def test_strictness_flag_overrides_the_references_level(temp_shp_nonzipped, reference, monkeypatch):
    path = reference(lambda fields: _field(fields, "ZONEDIST").update(name="zonedist"))

    assert _run_cli(monkeypatch, "compare", temp_shp_nonzipped, path) == 1  # the reference is strict
    assert _run_cli(monkeypatch, "compare", temp_shp_nonzipped, path, "--strictness", "standard") == 0


def test_only_strict_reports_reordered_fields(temp_shp_nonzipped, reference, monkeypatch, capsys):
    path = reference(lambda fields: fields.reverse())

    assert _run_cli(monkeypatch, "compare", temp_shp_nonzipped, path) == 1
    assert "reordered" in capsys.readouterr().out
    assert _run_cli(monkeypatch, "compare", temp_shp_nonzipped, path, "--strictness", "standard") == 0


def test_compare_refuses_a_database_login_connection_file(temp_shp_nonzipped, tmp_path, monkeypatch, capsys):
    properties = [*_with(OS_AUTH_PROPERTIES, AUTHENTICATION_MODE="DBMS"), ("PASSWORD", b"\x01\x02")]
    connection_file = _sde_file(tmp_path, properties, name="database_login.sde")

    exit_code = _run_cli(monkeypatch, "compare", connection_file, temp_shp_nonzipped, "--test-layer", "MAPS.Lots")

    assert exit_code == 2
    assert "operating system authentication" in capsys.readouterr().err


def test_compare_exits_two_when_a_dataset_is_missing(tmp_path, monkeypatch, capsys):
    missing_path = tmp_path / "does_not_exist.gdb"

    assert _run_cli(monkeypatch, "compare", missing_path, missing_path) == 2
    captured = capsys.readouterr()
    assert "Comparison could not be run" in captured.err
    assert captured.out == ""


def test_compare_exits_two_on_a_malformed_reference(temp_shp_nonzipped, tmp_path, monkeypatch, capsys):
    path = tmp_path / "broken.schema.yml"
    path.write_text("format_version: 1\nname: x\n", encoding="utf-8")

    assert _run_cli(monkeypatch, "compare", temp_shp_nonzipped, path) == 2
    assert "missing keys" in capsys.readouterr().err


# --- write -----------------------------------------------------------------------------------


def test_write_then_compare_against_it(temp_shp_nonzipped, tmp_path, monkeypatch, capsys):
    path = tmp_path / "zoning" / "schemas" / "output" / "parcels.shp.schema.yml"

    assert _run_cli(monkeypatch, "write", temp_shp_nonzipped, path) == 0
    assert capsys.readouterr().out.strip() == f"Wrote {path}"
    assert reference_schema.load_reference(path).strictness == "strict"
    assert _run_cli(monkeypatch, "compare", temp_shp_nonzipped, path) == 0


def test_write_stores_the_strictness_flag(temp_shp_nonzipped, tmp_path, monkeypatch):
    path = tmp_path / "parcels.schema.yml"

    assert _run_cli(monkeypatch, "write", temp_shp_nonzipped, path, "--strictness", "lenient") == 0
    assert reference_schema.load_reference(path).strictness == "lenient"


def test_write_refuses_to_overwrite_unless_asked(temp_shp_nonzipped, tmp_path, monkeypatch, capsys):
    path = tmp_path / "parcels.schema.yml"

    assert _run_cli(monkeypatch, "write", temp_shp_nonzipped, path) == 0
    assert _run_cli(monkeypatch, "write", temp_shp_nonzipped, path) == 2
    assert "already exists" in capsys.readouterr().err
    assert _run_cli(monkeypatch, "write", temp_shp_nonzipped, path, "--overwrite") == 0


def test_write_refuses_a_path_that_isnt_yaml(temp_shp_nonzipped, tmp_path, monkeypatch, capsys):
    assert _run_cli(monkeypatch, "write", temp_shp_nonzipped, tmp_path / "parcels.txt") == 2
    assert "must end in .yml or .yaml" in capsys.readouterr().err


# --- Usage errors ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["compare", "a.shp"],
        ["write", "a.shp"],
        ["compare", "a.shp", "b.shp", "--overwrite"],
        ["write", "a.shp", "b.schema.yml", "--test-layer", "X"],
        ["compare", "a.shp", "b.shp", "--strictness", "loose"],
    ],
)
def test_usage_errors_exit_two(monkeypatch, args):
    assert _run_cli(monkeypatch, *args) == 2
