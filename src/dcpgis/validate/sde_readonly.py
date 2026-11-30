"""Read a layer's schema from an enterprise geodatabase in SQL Server, without write access.

GDAL can't open .sde files, but SQL Server stores the same field XML a File Geodatabase
does, in sde.GDB_ITEMS. This module reads it, plus domain definitions and string
lengths, with pyodbc.

Read-only guardrails. Each one refuses with SdeReadOnlyError:
1. Only connection files whose stored login mode is OS authentication (OSA) against
   SQL Server are accepted. Files that store a database login and password are refused,
   and the password is never decoded.
2. The connection string is built here: the Windows login and read-only intent, never a
   user name or password, and callers can't pass their own.
3. After connecting, the login's permissions are checked. A sysadmin, db_owner member,
   writer or DDL admin, a login with INSERT, UPDATE, DELETE, ALTER or CREATE TABLE on the
   database, or the sde or dbo user is disconnected and refused.
4. Only the fixed, parameterized SELECT statements in this module run.
5. Every connection is rolled back and closed.
6. Every connection is logged with server, database and login.

Every login has UPDATE on sde.GDB_ITEMS through a grant Esri gives all users, so
database permissions alone can't keep these reads read-only.
"""

import logging
import re
import struct
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

logger = logging.getLogger(__name__)

_ODBC_DRIVER = "ODBC Driver 17 for SQL Server"
_CONNECT_TIMEOUT_SECONDS = 15

# Server and database names go into the connection string, so they may only contain
# characters that can't start another setting (no ";", "=", braces or quotes).
_SAFE_NAME = re.compile(r"[A-Za-z0-9_.\\,-]+")

# Value types in a connection file's property block: a UTF-16 string, or an encrypted
# byte array (the password). Both carry a byte length, so a byte array can be skipped
# without decoding it.
_VT_STRING = 0x0008
_VT_BYTE_ARRAY = 0x2011

_PRIVILEGE_SQL = (
    "SELECT SUSER_SNAME(), USER_NAME(), IS_SRVROLEMEMBER('sysadmin'), IS_ROLEMEMBER('db_owner'), "
    "IS_ROLEMEMBER('db_datawriter'), IS_ROLEMEMBER('db_ddladmin'), "
    "HAS_PERMS_BY_NAME(DB_NAME(), 'DATABASE', 'INSERT'), HAS_PERMS_BY_NAME(DB_NAME(), 'DATABASE', 'UPDATE'), "
    "HAS_PERMS_BY_NAME(DB_NAME(), 'DATABASE', 'DELETE'), HAS_PERMS_BY_NAME(DB_NAME(), 'DATABASE', 'ALTER'), "
    "HAS_PERMS_BY_NAME(DB_NAME(), 'DATABASE', 'CREATE TABLE')"
)
_PRIVILEGE_FLAGS = [
    "sysadmin",
    "db_owner",
    "db_datawriter",
    "db_ddladmin",
    "INSERT",
    "UPDATE",
    "DELETE",
    "ALTER",
    "CREATE TABLE",
]
_REFUSED_USERS = {"sde", "dbo"}

_LAYER_DEFINITION_SQL = (
    "SELECT CAST(i.Definition AS nvarchar(max)) FROM sde.GDB_ITEMS i "
    "JOIN sde.GDB_ITEMTYPES t ON i.Type = t.UUID "
    "WHERE i.Name = ? AND t.Name IN ('Feature Class', 'Table')"
)
_DOMAIN_DEFINITION_SQL = (
    "SELECT CAST(i.Definition AS nvarchar(max)) FROM sde.GDB_ITEMS i "
    "JOIN sde.GDB_ITEMTYPES t ON i.Type = t.UUID "
    "WHERE i.Name = ? AND t.Name IN ('Coded Value Domain', 'Range Domain')"
)
_COLUMNS_SQL = (
    "SELECT COLUMN_NAME, CHARACTER_MAXIMUM_LENGTH, NUMERIC_PRECISION, NUMERIC_SCALE "
    "FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ?"
)


class SdeReadOnlyError(ValueError):
    """A connection or read was refused because it couldn't be shown to be read-only."""


@dataclass(frozen=True)
class SdeConnectionInfo:
    server: str
    database: str


@dataclass(frozen=True)
class SdeColumn:
    """A column's size from SQL Server's catalog. Lengths are None for non-text columns
    and for unbounded text (nvarchar(max)); precision and scale are None for non-numeric ones."""

    length: int | None
    precision: int | None
    scale: int | None


@dataclass(frozen=True)
class SdeLayerDefinition:
    """An SDE layer's schema information, as read from SQL Server.

    definition_xml: the layer's field XML from sde.GDB_ITEMS (DEFeatureClassInfo).
    domains: each domain the layer's fields use, in the form schema.SCHEMA_COLUMNS describes.
    columns: catalog sizes by upper-case column name. Computed fields such as
        Shape.STArea() aren't columns, so they're missing here.
    """

    definition_xml: str
    domains: dict[str, dict]
    columns: dict[str, SdeColumn]


def _read_connection_properties(data: bytes) -> dict[str, str]:
    """Return the string properties in a connection file's SDEConnProperties block.

    The block is a 4-byte property count, then for each property: a 4-byte byte length
    and a UTF-16 key, a 2-byte value type, a 4-byte byte length and the value. Byte-array
    values (the encrypted password) are skipped without being decoded.

    Raises:
        SdeReadOnlyError: no block parses completely.
    """
    for offset in range(len(data) - 8):
        properties = _parse_property_block(data, offset)
        if properties is not None:
            return properties
    raise SdeReadOnlyError("Could not read the connection properties in the .sde file")


def _parse_property_block(data: bytes, offset: int) -> dict[str, str] | None:
    """Parse a property block starting at `offset`, or return None if it isn't one."""
    count = struct.unpack_from("<I", data, offset)[0]
    if not 1 <= count <= 64:
        return None

    position = offset + 4
    properties = {}
    try:
        for _ in range(count):
            key_length = struct.unpack_from("<I", data, position)[0]
            if not 4 <= key_length <= 128 or key_length % 2:
                return None
            raw_key = data[position + 4 : position + 4 + key_length]
            if not raw_key.endswith(b"\x00\x00"):
                return None
            key = raw_key.decode("utf-16-le").rstrip("\x00")
            if not key.isascii() or not key.isprintable():
                return None
            position += 4 + key_length

            value_type = struct.unpack_from("<H", data, position)[0]
            value_length = struct.unpack_from("<I", data, position + 2)[0]
            value_start = position + 6
            if value_start + value_length > len(data):
                return None
            if value_type == _VT_STRING:
                properties[key] = data[value_start : value_start + value_length].decode("utf-16-le").rstrip("\x00")
            elif value_type != _VT_BYTE_ARRAY:
                return None
            position = value_start + value_length
    except (struct.error, UnicodeDecodeError):
        return None
    return properties


def read_sde_connection_file(path: Path | str) -> SdeConnectionInfo:
    """Read the server and database from an OS-authentication SQL Server connection file.

    Raises:
        SdeReadOnlyError: the file can't be read, doesn't use OS authentication, isn't for
            SQL Server, or has a missing or unsafe server or database name.
    """
    try:
        data = Path(path).read_bytes()
    except OSError as exc:
        raise SdeReadOnlyError(f"Could not read connection file: {path}") from exc

    properties = _read_connection_properties(data)
    if properties.get("AUTHENTICATION_MODE") != "OSA":
        raise SdeReadOnlyError(
            f"{path} doesn't use operating system authentication; only OS-authentication connection files are allowed"
        )
    if properties.get("DBCLIENT") != "sqlserver":
        raise SdeReadOnlyError(f"{path} isn't a SQL Server connection")

    server = properties.get("DB_CONNECTION_PROPERTIES", "")
    database = properties.get("DATABASE", "")
    for label, value in (("server", server), ("database", database)):
        if not _SAFE_NAME.fullmatch(value):
            raise SdeReadOnlyError(f"{path} has a missing or unsupported {label} name: {value!r}")
    return SdeConnectionInfo(server=server, database=database)


def _build_connection_string(info: SdeConnectionInfo) -> str:
    """Windows login and read-only intent; never a user name or password."""
    return (
        f"DRIVER={{{_ODBC_DRIVER}}};SERVER={info.server};DATABASE={info.database};"
        "Trusted_Connection=yes;ApplicationIntent=ReadOnly"
    )


def _check_privileges(row: Any) -> str:
    """Return the login name if its permissions are read-only.

    `row` is the result of _PRIVILEGE_SQL: login, database user, then one flag per
    _PRIVILEGE_FLAGS entry. A flag SQL Server can't evaluate (NULL) counts as held.

    Raises:
        SdeReadOnlyError: the login is an admin or writer, or is the sde or dbo user.
    """
    login, user, *flags = row
    held = [name for name, flag in zip(_PRIVILEGE_FLAGS, flags, strict=True) if flag is None or flag != 0]
    if held:
        raise SdeReadOnlyError(f"Login {login} has more than read access ({', '.join(held)}); refusing to read")
    if str(user).lower() in _REFUSED_USERS or str(login).lower() in _REFUSED_USERS:
        raise SdeReadOnlyError(f"Refusing to read as the {user} user")
    return str(login)


@contextmanager
def connect_read_only(info: SdeConnectionInfo) -> Iterator[Any]:
    """Yield a cursor on a read-only connection; roll back and close it afterwards.

    Raises:
        SdeReadOnlyError: the login has more than read access.
        ValueError: the connection or a query failed.
    """
    import pyodbc

    try:
        connection = pyodbc.connect(
            _build_connection_string(info), readonly=True, autocommit=False, timeout=_CONNECT_TIMEOUT_SECONDS
        )
    except pyodbc.Error as exc:
        raise ValueError(f"Could not connect to {info.server}/{info.database}: {exc}") from exc

    try:
        cursor = connection.cursor()
        cursor.execute(_PRIVILEGE_SQL)
        login = _check_privileges(cursor.fetchone())
        logger.info(f"Connected read-only to {info.server}/{info.database} as {login}")
        yield cursor
    except pyodbc.Error as exc:
        raise ValueError(f"Query failed on {info.server}/{info.database}: {exc}") from exc
    finally:
        connection.rollback()
        connection.close()


def _qualified_layer_name(info: SdeConnectionInfo, layer: str | None) -> tuple[str, str, str]:
    """Return (database.schema.table, schema, table) for a layer named SCHEMA.TABLE or
    DATABASE.SCHEMA.TABLE.

    Raises:
        ValueError: no layer, a name with the wrong number of parts, or another database.
    """
    if not layer:
        raise ValueError("An SDE layer is required, as SCHEMA.TABLE or DATABASE.SCHEMA.TABLE")
    parts = layer.split(".")
    if len(parts) == 2:
        parts = [info.database, *parts]
    if len(parts) != 3 or not all(parts):
        raise ValueError(f"SDE layer must be SCHEMA.TABLE or DATABASE.SCHEMA.TABLE, not {layer!r}")
    if parts[0].lower() != info.database.lower():
        raise ValueError(f"Layer {layer!r} is in database {parts[0]}, but the connection is to {info.database}")
    return ".".join(parts), parts[1], parts[2]


def _parse_domain_xml(domain_name: str, xml_text: str) -> dict:
    """Convert a GDB_ITEMS domain definition to the form schema.SCHEMA_COLUMNS describes.

    Raises:
        ValueError: the XML isn't a coded-value or range domain.
    """
    root = ElementTree.fromstring(xml_text)
    if root.tag == "GPCodedValueDomain2":
        values = {(coded.findtext("Code") or ""): (coded.findtext("Name") or "") for coded in root.iter("CodedValue")}
        return {"type": "coded", "values": values}
    if root.tag == "GPRangeDomain2":
        return {
            "type": "range",
            "min": float(root.findtext("MinValue") or "nan"),
            "max": float(root.findtext("MaxValue") or "nan"),
        }
    raise ValueError(f"Domain {domain_name!r} has an unsupported definition ({root.tag})")


def read_sde_layer(connection_file: Path | str, layer: str | None) -> SdeLayerDefinition:
    """Read a layer's field XML, the domains its fields use, and its columns' sizes.

    Args:
        connection_file: full path to an OS-authentication SQL Server .sde file.
        layer: the feature class or table, as SCHEMA.TABLE or DATABASE.SCHEMA.TABLE.

    Raises:
        SdeReadOnlyError: the connection was refused by a guardrail.
        ValueError: the layer wasn't found, or the connection or a query failed.
    """
    info = read_sde_connection_file(connection_file)
    qualified_name, schema_name, table = _qualified_layer_name(info, layer)

    with connect_read_only(info) as cursor:
        cursor.execute(_LAYER_DEFINITION_SQL, qualified_name)
        row = cursor.fetchone()
        if row is None or not row[0]:
            raise ValueError(f"No feature class or table named {qualified_name} in {info.server}/{info.database}")
        definition_xml = row[0]

        try:
            field_elements = ElementTree.fromstring(definition_xml).iter("GPFieldInfoEx")
            domain_names = sorted({name for el in field_elements if (name := el.findtext("DomainName"))})
        except ElementTree.ParseError as exc:
            raise ValueError(f"Could not parse the field XML for {qualified_name}") from exc
        domains = {}
        for domain_name in domain_names:
            cursor.execute(_DOMAIN_DEFINITION_SQL, domain_name)
            domain_row = cursor.fetchone()
            if domain_row is None:
                raise ValueError(f"Domain {domain_name!r} is assigned to a field but not defined in {info.database}")
            domains[domain_name] = _parse_domain_xml(domain_name, domain_row[0])

        cursor.execute(_COLUMNS_SQL, schema_name, table)
        columns = {
            str(name).upper(): SdeColumn(
                length=length if length is not None and length > 0 else None,
                precision=precision,
                scale=scale,
            )
            for name, length, precision, scale in cursor.fetchall()
        }

    return SdeLayerDefinition(definition_xml=definition_xml, domains=domains, columns=columns)
