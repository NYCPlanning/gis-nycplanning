import pytest

from dcpgis.compare_schema import main
from dcpgis.validate import schema as validate_schema
from tests.dcpgis.validate.test_sde_readonly import OS_AUTH_PROPERTIES, _sde_file, _with


def test_main_refuses_a_database_login_connection_file(temp_shp_nonzipped, tmp_path, monkeypatch, capsys):
    properties = [*_with(OS_AUTH_PROPERTIES, AUTHENTICATION_MODE="DBMS"), ("PASSWORD", b"\x01\x02")]
    connection_file = _sde_file(tmp_path, properties, name="database_login.sde")

    monkeypatch.setattr(
        "sys.argv",
        [
            "dcpgis-compare-schema",
            "--test",
            str(connection_file),
            "--test-layer",
            "MAPS.Lots",
            "--reference",
            str(temp_shp_nonzipped),
        ],
    )

    with pytest.raises(SystemExit) as excinfo:
        main()

    assert excinfo.value.code == 2
    assert "operating system authentication" in capsys.readouterr().err


def test_main_exits_zero_on_match(temp_shp_nonzipped, monkeypatch, capsys):
    monkeypatch.setattr(
        "sys.argv",
        ["dcpgis-compare-schema", "--test", str(temp_shp_nonzipped), "--reference", str(temp_shp_nonzipped)],
    )

    with pytest.raises(SystemExit) as excinfo:
        main()

    assert excinfo.value.code == 0
    assert capsys.readouterr().out.startswith("Schemas match")


def test_main_exits_nonzero_on_mismatch(temp_shp_nonzipped, tmp_path, monkeypatch, capsys):
    reference_csv = tmp_path / "reference_schema.csv"
    reference_csv.write_text("name,type,length\nZONEDIST,String,10\n")

    monkeypatch.setattr(
        "sys.argv",
        ["dcpgis-compare-schema", "--test", str(temp_shp_nonzipped), "--reference", str(reference_csv)],
    )

    with pytest.raises(SystemExit) as excinfo:
        main()

    assert excinfo.value.code == 1
    assert "ZONEDIST" in capsys.readouterr().out


def test_main_exits_zero_when_there_are_only_warnings(temp_shp_nonzipped, tmp_path, monkeypatch, capsys):
    reference = validate_schema.get_dataset_schema(temp_shp_nonzipped)
    reference.loc[reference["name"] == "ZONEDIST", "length"] = 10
    reference_csv = tmp_path / "reference_schema.csv"
    reference.to_csv(reference_csv, index=False)

    monkeypatch.setattr(
        "sys.argv",
        ["dcpgis-compare-schema", "--test", str(temp_shp_nonzipped), "--reference", str(reference_csv)],
    )

    with pytest.raises(SystemExit) as excinfo:
        main()

    assert excinfo.value.code == 0
    assert capsys.readouterr().out.startswith("Schema check passed with warnings")


def test_main_exits_with_distinct_code_when_reference_csv_is_malformed(
    temp_shp_nonzipped, tmp_path, monkeypatch, capsys
):
    reference_csv = tmp_path / "reference_schema.csv"
    reference_csv.write_text("name,type\nZONEDIST,String\n")

    monkeypatch.setattr(
        "sys.argv",
        ["dcpgis-compare-schema", "--test", str(temp_shp_nonzipped), "--reference", str(reference_csv)],
    )

    with pytest.raises(SystemExit) as excinfo:
        main()

    assert excinfo.value.code == 2
    assert "missing columns" in capsys.readouterr().err


def test_main_exits_with_distinct_code_when_dataset_not_found(tmp_path, monkeypatch, capsys):
    missing_path = tmp_path / "does_not_exist.gdb"

    monkeypatch.setattr(
        "sys.argv",
        ["dcpgis-compare-schema", "--test", str(missing_path), "--reference", str(missing_path)],
    )

    with pytest.raises(SystemExit) as excinfo:
        main()

    assert excinfo.value.code == 2
    captured = capsys.readouterr()
    assert "Comparison could not be run" in captured.err
    assert captured.out == ""


def test_main_strict_order_detects_reordered_fields(temp_shp_nonzipped, tmp_path, monkeypatch, capsys):
    actual_schema = validate_schema.get_dataset_schema(temp_shp_nonzipped)
    reordered_schema = actual_schema.iloc[::-1].reset_index(drop=True)

    reference_csv = tmp_path / "reference_schema.csv"
    reordered_schema.to_csv(reference_csv, index=False)

    monkeypatch.setattr(
        "sys.argv",
        [
            "dcpgis-compare-schema",
            "--test",
            str(temp_shp_nonzipped),
            "--reference",
            str(reference_csv),
            "--strict-order",
        ],
    )

    with pytest.raises(SystemExit) as excinfo:
        main()

    assert excinfo.value.code == 1
    assert "reordered" in capsys.readouterr().out


def test_main_ignores_field_order_without_strict_order_flag(temp_shp_nonzipped, tmp_path, monkeypatch, capsys):
    actual_schema = validate_schema.get_dataset_schema(temp_shp_nonzipped)
    reordered_schema = actual_schema.iloc[::-1].reset_index(drop=True)

    reference_csv = tmp_path / "reference_schema.csv"
    reordered_schema.to_csv(reference_csv, index=False)

    monkeypatch.setattr(
        "sys.argv",
        ["dcpgis-compare-schema", "--test", str(temp_shp_nonzipped), "--reference", str(reference_csv)],
    )

    with pytest.raises(SystemExit) as excinfo:
        main()

    assert excinfo.value.code == 0
    assert capsys.readouterr().out.startswith("Schemas match")
