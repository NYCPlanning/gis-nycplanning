"""Tests for the SDE reader. All offline except the last test, which runs only when
DCPGIS_TEST_SDE_FILE and DCPGIS_TEST_SDE_LAYER point at a real OS-authentication
connection file and layer."""

import os
import struct
import sys
import types

import pandas as pd
import pytest

from dcpgis.validate import schema as validate_schema
from dcpgis.validate import sde_readonly
from dcpgis.validate.sde_readonly import SdeConnectionInfo, SdeReadOnlyError

# Shaped like a real OS-authentication connection file: the same keys, in the same order.
# Server and database names are made up.
OS_AUTH_PROPERTIES = [
    ("SERVER", "SQLHOST"),
    ("INSTANCE", "sde:sqlserver:SQLHOST"),
    ("DBCLIENT", "sqlserver"),
    ("DB_CONNECTION_PROPERTIES", "SQLHOST"),
    ("DATABASE", "GEODB"),
    ("IS_GEODATABASE", "true"),
    ("AUTHENTICATION_MODE", "OSA"),
    ("VERSION", "DEFAULT"),
    ("CONNPROP-REV", "Rev1.0"),
]
INFO = SdeConnectionInfo(server="SQLHOST", database="GEODB")
READER_PRIVILEGES = ("DOMAIN\\reader", "DOMAIN\\reader", 0, 0, 0, 0, 0, 0, 0, 0, 0)

LAYER_XML = (
    "<DEFeatureClassInfo><GPFieldInfoExs>"
    "<GPFieldInfoEx><Name>OBJECTID</Name><FieldType>esriFieldTypeOID</FieldType>"
    "<IsNullable>false</IsNullable></GPFieldInfoEx>"
    "<GPFieldInfoEx><Name>Shape</Name><FieldType>esriFieldTypeGeometry</FieldType>"
    "<IsNullable>true</IsNullable></GPFieldInfoEx>"
    "<GPFieldInfoEx><Name>BORO</Name><AliasName>Borough</AliasName><FieldType>esriFieldTypeString</FieldType>"
    "<IsNullable>true</IsNullable><DomainName>D_BORO</DomainName></GPFieldInfoEx>"
    "<GPFieldInfoEx><Name>LOT</Name><FieldType>esriFieldTypeInteger</FieldType>"
    "<IsNullable>true</IsNullable><DomainName>D_LOT</DomainName></GPFieldInfoEx>"
    "<GPFieldInfoEx><Name>Shape.STArea()</Name><FieldType>esriFieldTypeDouble</FieldType>"
    "<IsNullable>false</IsNullable></GPFieldInfoEx>"
    "</GPFieldInfoExs></DEFeatureClassInfo>"
)
# Trimmed from real coded-value and range domain definitions in GDB_ITEMS.
CODED_DOMAIN_XML = (
    '<GPCodedValueDomain2 xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:type="typens:GPCodedValueDomain2">'
    "<DomainName>D_BORO</DomainName><FieldType>esriFieldTypeString</FieldType>"
    '<CodedValues><CodedValue><Name>Manhattan</Name><Code xsi:type="xs:string">1</Code></CodedValue>'
    '<CodedValue><Name>Bronx</Name><Code xsi:type="xs:string">2</Code></CodedValue></CodedValues>'
    "</GPCodedValueDomain2>"
)
RANGE_DOMAIN_XML = (
    '<GPRangeDomain2 xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:type="typens:GPRangeDomain2">'
    "<DomainName>D_LOT</DomainName><FieldType>esriFieldTypeInteger</FieldType>"
    '<MaxValue xsi:type="xs:int">9989</MaxValue><MinValue xsi:type="xs:int">9000</MinValue></GPRangeDomain2>'
)
CATALOG_ROWS = [("OBJECTID", None, 10, 0), ("Shape", -1, None, None), ("BORO", 1, None, None), ("LOT", None, 10, 0)]


def _property_block(properties):
    """A connection file's property block: count, then key, value type and value for each."""
    block = struct.pack("<I", len(properties))
    for key, value in properties:
        raw_key = (key + "\x00").encode("utf-16-le")
        block += struct.pack("<I", len(raw_key)) + raw_key
        if isinstance(value, bytes):
            block += struct.pack("<HI", 0x2011, len(value)) + value
        else:
            raw_value = (value + "\x00").encode("utf-16-le")
            block += struct.pack("<HI", 0x0008, len(raw_value)) + raw_value
    return block


def _sde_file(tmp_path, properties, name="reader.sde"):
    path = tmp_path / name
    path.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 56 + _property_block(properties) + b"\x00" * 32)
    return path


def _with(properties, **changes):
    return [(key, changes.get(key, value)) for key, value in properties]


# --- Guardrail 1: the connection file --------------------------------------------------------


def test_os_auth_file_is_read_regardless_of_its_name(tmp_path):
    path = _sde_file(tmp_path, OS_AUTH_PROPERTIES, name="anything.sde")

    assert sde_readonly.read_sde_connection_file(path) == INFO


def test_database_login_file_is_refused_without_decoding_its_password(tmp_path):
    properties = [
        *_with(OS_AUTH_PROPERTIES, AUTHENTICATION_MODE="DBMS"),
        ("USER", "sde"),
        ("PASSWORD", b"\x01\x02\x03\x04"),
    ]

    with pytest.raises(SdeReadOnlyError, match="operating system authentication"):
        sde_readonly.read_sde_connection_file(_sde_file(tmp_path, properties, name="database_login.sde"))


def test_non_sql_server_file_is_refused(tmp_path):
    path = _sde_file(tmp_path, _with(OS_AUTH_PROPERTIES, DBCLIENT="oracle"))

    with pytest.raises(SdeReadOnlyError, match="isn't a SQL Server connection"):
        sde_readonly.read_sde_connection_file(path)


def test_file_without_a_database_is_refused(tmp_path):
    properties = [(key, value) for key, value in OS_AUTH_PROPERTIES if key != "DATABASE"]

    with pytest.raises(SdeReadOnlyError, match="missing or unsupported database"):
        sde_readonly.read_sde_connection_file(_sde_file(tmp_path, properties))


def test_server_name_that_could_add_connection_settings_is_refused(tmp_path):
    path = _sde_file(tmp_path, _with(OS_AUTH_PROPERTIES, DB_CONNECTION_PROPERTIES="SQLHOST;UID=sa"))

    with pytest.raises(SdeReadOnlyError, match="unsupported server"):
        sde_readonly.read_sde_connection_file(path)


def test_file_with_an_unknown_value_type_is_refused(tmp_path):
    raw_key = "AUTHENTICATION_MODE\x00".encode("utf-16-le")
    block = (
        struct.pack("<I", 1) + struct.pack("<I", len(raw_key)) + raw_key + struct.pack("<HI", 0x0003, 4) + b"\x00" * 4
    )
    path = tmp_path / "odd.sde"
    path.write_bytes(b"\x00" * 16 + block)

    with pytest.raises(SdeReadOnlyError, match="Could not read the connection properties"):
        sde_readonly.read_sde_connection_file(path)


def test_missing_file_is_refused(tmp_path):
    with pytest.raises(SdeReadOnlyError, match="Could not read connection file"):
        sde_readonly.read_sde_connection_file(tmp_path / "missing.sde")


# --- Guardrail 2: the connection string ------------------------------------------------------


def test_connection_string_uses_the_windows_login_and_read_only_intent():
    connection_string = sde_readonly._build_connection_string(INFO)

    assert "Trusted_Connection=yes" in connection_string
    assert "ApplicationIntent=ReadOnly" in connection_string
    assert "SERVER=SQLHOST;DATABASE=GEODB" in connection_string
    for setting in ("UID=", "PWD=", "Password", "User ID"):
        assert setting not in connection_string


# --- Guardrail 3: permissions after connecting -----------------------------------------------


def test_read_only_login_passes():
    assert sde_readonly._check_privileges(READER_PRIVILEGES) == "DOMAIN\\reader"


@pytest.mark.parametrize("flag", sde_readonly._PRIVILEGE_FLAGS)
def test_each_write_or_admin_privilege_is_refused(flag):
    row = list(READER_PRIVILEGES)
    row[2 + sde_readonly._PRIVILEGE_FLAGS.index(flag)] = 1

    with pytest.raises(SdeReadOnlyError, match=flag):
        sde_readonly._check_privileges(row)


def test_privilege_sql_server_cannot_evaluate_is_refused():
    row = list(READER_PRIVILEGES)
    row[3] = None

    with pytest.raises(SdeReadOnlyError, match="db_owner"):
        sde_readonly._check_privileges(row)


@pytest.mark.parametrize("user", ["dbo", "sde", "SDE"])
def test_sde_and_dbo_users_are_refused(user):
    row = (user, user, *READER_PRIVILEGES[2:])

    with pytest.raises(SdeReadOnlyError, match="Refusing to read"):
        sde_readonly._check_privileges(row)


# --- Guardrails 4 and 5: fixed queries, always rolled back and closed ------------------------


class _FakeCursor:
    def __init__(self, responses):
        self._responses = responses
        self.executed = []
        self._result = []

    def execute(self, sql, *params):
        self.executed.append((sql, params))
        response = self._responses.get(sql, [])
        self._result = list(response(*params) if callable(response) else response)

    def fetchone(self):
        return self._result[0] if self._result else None

    def fetchall(self):
        return self._result


class _FakeConnection:
    def __init__(self, cursor):
        self._cursor = cursor
        self.rolled_back = False
        self.closed = False

    def cursor(self):
        return self._cursor

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


@pytest.fixture
def fake_pyodbc(monkeypatch):
    """Install a fake pyodbc. Set `.responses` to script query results by SQL text."""
    module = types.SimpleNamespace(Error=type("Error", (Exception,), {}), connections=[], connect_kwargs=[])
    module.responses = {sde_readonly._PRIVILEGE_SQL: [READER_PRIVILEGES]}

    def connect(connection_string, **kwargs):
        module.connect_kwargs.append(kwargs)
        connection = _FakeConnection(_FakeCursor(module.responses))
        module.connections.append(connection)
        return connection

    module.connect = connect
    monkeypatch.setitem(sys.modules, "pyodbc", module)
    return module


def test_connection_is_read_only_and_always_rolled_back_and_closed(fake_pyodbc):
    with sde_readonly.connect_read_only(INFO):
        pass

    assert fake_pyodbc.connect_kwargs[0]["readonly"] is True
    assert fake_pyodbc.connect_kwargs[0]["autocommit"] is False
    connection = fake_pyodbc.connections[0]
    assert connection.rolled_back and connection.closed


def test_connection_is_rolled_back_and_closed_when_reading_fails(fake_pyodbc):
    with pytest.raises(RuntimeError), sde_readonly.connect_read_only(INFO):
        raise RuntimeError("read failed")

    connection = fake_pyodbc.connections[0]
    assert connection.rolled_back and connection.closed


def test_connection_with_write_access_is_refused_and_closed(fake_pyodbc):
    fake_pyodbc.responses[sde_readonly._PRIVILEGE_SQL] = [
        ("DOMAIN\\editor", "DOMAIN\\editor", 0, 0, 1, 0, 0, 0, 0, 0, 0)
    ]

    with pytest.raises(SdeReadOnlyError, match="db_datawriter"), sde_readonly.connect_read_only(INFO):
        pass

    connection = fake_pyodbc.connections[0]
    assert connection.rolled_back and connection.closed


def test_driver_errors_become_value_errors(fake_pyodbc):
    def refuse(*args, **kwargs):
        raise fake_pyodbc.Error("login failed")

    fake_pyodbc.connect = refuse

    with (
        pytest.raises(ValueError, match="Could not connect to SQLHOST/GEODB"),
        sde_readonly.connect_read_only(INFO),
    ):
        pass


@pytest.fixture
def sde_layer(fake_pyodbc):
    fake_pyodbc.responses.update(
        {
            sde_readonly._LAYER_DEFINITION_SQL: lambda name: [(LAYER_XML,)] if name == "GEODB.MAPS.Lots" else [],
            sde_readonly._DOMAIN_DEFINITION_SQL: lambda name: {
                "D_BORO": [(CODED_DOMAIN_XML,)],
                "D_LOT": [(RANGE_DOMAIN_XML,)],
            }[name],
            sde_readonly._COLUMNS_SQL: CATALOG_ROWS,
        }
    )
    return fake_pyodbc


def test_only_the_modules_fixed_queries_run(sde_layer, tmp_path):
    sde_readonly.read_sde_layer(_sde_file(tmp_path, OS_AUTH_PROPERTIES), "MAPS.Lots")

    fixed_queries = {
        sde_readonly._PRIVILEGE_SQL,
        sde_readonly._LAYER_DEFINITION_SQL,
        sde_readonly._DOMAIN_DEFINITION_SQL,
        sde_readonly._COLUMNS_SQL,
    }
    executed = sde_layer.connections[0]._cursor.executed
    assert {sql for sql, _ in executed} <= fixed_queries
    assert (sde_readonly._LAYER_DEFINITION_SQL, ("GEODB.MAPS.Lots",)) in executed
    assert (sde_readonly._COLUMNS_SQL, ("MAPS", "Lots")) in executed


# --- Reading a layer -------------------------------------------------------------------------


def test_sde_schema_combines_field_xml_domains_and_catalog(sde_layer, tmp_path):
    schema = validate_schema.get_dataset_schema(_sde_file(tmp_path, OS_AUTH_PROPERTIES), layer="MAPS.Lots")

    assert list(schema.columns) == validate_schema.SCHEMA_COLUMNS
    by_name = schema.set_index("name")
    assert list(by_name.index) == ["OBJECTID", "Shape", "BORO", "LOT", "Shape.STArea()"]
    assert by_name.loc["BORO", "length"] == 1  # from the catalog
    assert by_name.loc["OBJECTID", "length"] == 4  # fixed width
    assert (by_name.loc["LOT", "precision"], by_name.loc["LOT", "scale"]) == (10, 0)
    assert pd.isna(by_name.loc["Shape.STArea()", "precision"])  # computed, not in the catalog
    assert by_name.loc["BORO", "alias"] == "Borough"
    assert not by_name.loc["OBJECTID", "nullable"]
    assert by_name.loc["BORO", "domain_definition"] == {"type": "coded", "values": {"1": "Manhattan", "2": "Bronx"}}
    assert by_name.loc["LOT", "domain_definition"] == {"type": "range", "min": 9000.0, "max": 9989.0}


def test_full_layer_name_with_the_database_is_accepted(sde_layer, tmp_path):
    schema = validate_schema.get_dataset_schema(_sde_file(tmp_path, OS_AUTH_PROPERTIES), layer="GEODB.MAPS.Lots")

    assert len(schema) == 5


def test_esris_hidden_geometry_column_is_ignored(sde_layer, tmp_path):
    sde_layer.responses[sde_readonly._COLUMNS_SQL] = [*CATALOG_ROWS, ("GDB_GEOMATTR_DATA", -1, None, None)]

    schema = validate_schema.get_dataset_schema(_sde_file(tmp_path, OS_AUTH_PROPERTIES), layer="MAPS.Lots")

    assert "GDB_GEOMATTR_DATA" not in set(schema["name"])


def test_a_column_missing_from_the_field_xml_stops_the_read(sde_layer, tmp_path):
    sde_layer.responses[sde_readonly._COLUMNS_SQL] = [*CATALOG_ROWS, ("NEW_COLUMN", 20, None, None)]

    with pytest.raises(ValueError, match=r"columns its field XML doesn't list.*\['NEW_COLUMN'\]"):
        validate_schema.get_dataset_schema(_sde_file(tmp_path, OS_AUTH_PROPERTIES), layer="MAPS.Lots")


@pytest.mark.parametrize(
    ("layer", "message"),
    [
        (None, "An SDE layer is required"),
        ("Lots", "must be SCHEMA.TABLE"),
        ("OTHERDB.EDITS.Lots", "is in database OTHERDB"),
        ("MAPS.Missing", "No feature class or table named GEODB.MAPS.Missing"),
    ],
)
def test_bad_or_unknown_layer_names_raise(sde_layer, tmp_path, layer, message):
    with pytest.raises(ValueError, match=message):
        validate_schema.get_dataset_schema(_sde_file(tmp_path, OS_AUTH_PROPERTIES), layer=layer)


def test_unsupported_domain_definition_raises():
    with pytest.raises(ValueError, match="unsupported definition"):
        sde_readonly._parse_domain_xml("D_X", "<GPSomethingElse/>")


# --- Live, opt-in ----------------------------------------------------------------------------


@pytest.mark.skipif(
    not (os.environ.get("DCPGIS_TEST_SDE_FILE") and os.environ.get("DCPGIS_TEST_SDE_LAYER")),
    reason="set DCPGIS_TEST_SDE_FILE and DCPGIS_TEST_SDE_LAYER to read a real SDE layer",
)
def test_live_sde_layer_schema():
    schema = validate_schema.get_dataset_schema(
        os.environ["DCPGIS_TEST_SDE_FILE"], layer=os.environ["DCPGIS_TEST_SDE_LAYER"]
    )

    assert list(schema.columns) == validate_schema.SCHEMA_COLUMNS
    assert not schema.empty
    assert "OID" in set(schema["type"])
