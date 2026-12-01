import pandas as pd
import pytest
import requests

from dcpgis.validate import compare, reference_schema, rest_schema
from dcpgis.validate import schema as validate_schema

SERVICE_URL = "https://services.example.com/arcgis/rest/services/demo/FeatureServer"
ITEM_ID = "0123456789abcdef0123456789abcdef"

# Shaped like the public DTM service's responses: no "geometryField" key, Date fields
# report length 8, other non-string types report no length, and every field reports
# nullable and alias. DTM has no domains; the domains here follow Esri's REST format.
SERVICE_JSON = {"layers": [{"id": 0, "name": "TAX_LOT_POLYGON"}], "tables": [{"id": 2, "name": "CONDO"}]}
BORO_DOMAIN = {
    "type": "codedValue",
    "name": "D_BORO",
    "codedValues": [{"name": "Manhattan", "code": "1"}, {"name": "Bronx", "code": "2"}],
}
LOT_DOMAIN = {"type": "range", "name": "LotRange", "range": [1, 9999]}
LAYER_JSON = {
    "id": 0,
    "name": "TAX_LOT_POLYGON",
    "geometryType": "esriGeometryPolygon",
    "fields": [
        {"name": "OBJECTID", "type": "esriFieldTypeOID", "length": None, "nullable": False, "alias": "OBJECTID"},
        {
            "name": "BORO",
            "type": "esriFieldTypeString",
            "length": 1,
            "nullable": True,
            "alias": "Borough",
            "domain": BORO_DOMAIN,
        },
        {"name": "BBL", "type": "esriFieldTypeString", "length": 10, "nullable": True, "alias": "BBL"},
        {
            "name": "LOT",
            "type": "esriFieldTypeSmallInteger",
            "length": None,
            "nullable": True,
            "alias": "LOT",
            "domain": LOT_DOMAIN,
        },
        {"name": "CREATED_DATE", "type": "esriFieldTypeDate", "length": 8, "nullable": True},
        {
            "name": "Shape__Area",
            "type": "esriFieldTypeDouble",
            "length": None,
            "nullable": True,
            "alias": "Shape__Area",
        },
    ],
}
TABLE_JSON = {
    "id": 2,
    "name": "CONDO",
    "fields": [
        {"name": "OBJECTID", "type": "esriFieldTypeOID", "length": None},
        {"name": "CONDO_NUM", "type": "esriFieldTypeString", "length": 4},
    ],
}
ROUTES = {
    SERVICE_URL: SERVICE_JSON,
    f"{SERVICE_URL}/0": LAYER_JSON,
    f"{SERVICE_URL}/2": TABLE_JSON,
    f"https://www.arcgis.com/sharing/rest/content/items/{ITEM_ID}": {"type": "Feature Service", "url": SERVICE_URL},
}
EXPECTED_LAYER_ROWS = [
    ["OBJECTID", "OID", 4],
    ["Shape", "Geometry", 0],
    ["BORO", "String", 1],
    ["BBL", "String", 10],
    ["LOT", "SmallInteger", 2],
    ["CREATED_DATE", "Date", 8],
    ["Shape__Area", "Double", 8],
]


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload, self.status_code = payload, status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))

    def json(self):
        return self._payload


@pytest.fixture
def requests_made(monkeypatch):
    made = []

    def fake_get(url, params=None, timeout=None):
        made.append((url, params))
        return _FakeResponse(ROUTES.get(url, {"error": {"code": 400, "message": "Invalid URL"}}))

    monkeypatch.setattr(rest_schema.requests, "get", fake_get)
    return made


def _rows(schema):
    return schema[["name", "type", "length"]].values.tolist()


def test_rest_schema_has_geodatabase_columns(requests_made):
    schema = validate_schema.get_dataset_schema(f"{SERVICE_URL}/0")

    assert list(schema.columns) == ["name", "type", "length", "nullable", "alias", "domain", "domain_definition"]


def test_rest_reports_nullable_alias_and_domains(requests_made):
    schema = validate_schema.get_dataset_schema(f"{SERVICE_URL}/0").set_index("name")

    assert not schema.loc["OBJECTID", "nullable"]
    assert schema.loc["BBL", "nullable"]
    assert schema.loc["BORO", "alias"] == "Borough"
    assert schema.loc["CREATED_DATE", "alias"] == "CREATED_DATE"  # no alias reported, so the name
    assert schema.loc["BORO", "domain"] == "D_BORO"
    assert schema.loc["BORO", "domain_definition"] == {"type": "coded", "values": {"1": "Manhattan", "2": "Bronx"}}
    assert schema.loc["LOT", "domain_definition"] == {"type": "range", "min": 1.0, "max": 9999.0}
    assert schema.loc["BBL", "domain"] is None
    assert pd.isna(schema.loc["Shape", "nullable"])  # REST doesn't report geometry nullability


def test_rest_coded_domain_codes_become_strings():
    domain = {"type": "codedValue", "name": "DCPI_Status", "codedValues": [{"name": "Adopted", "code": 0}]}

    assert rest_schema._get_domain_definition(domain) == {"type": "coded", "values": {"0": "Adopted"}}


def test_unsupported_rest_domain_type_raises():
    with pytest.raises(ValueError, match="Unsupported REST domain type 'inherited'"):
        rest_schema._get_domain_definition({"type": "inherited", "name": "X"})


def test_layer_url(requests_made):
    assert _rows(validate_schema.get_dataset_schema(f"{SERVICE_URL}/0")) == EXPECTED_LAYER_ROWS


@pytest.mark.parametrize("layer", ["TAX_LOT_POLYGON", "0"])
def test_service_url_with_layer_name_or_id(requests_made, layer):
    assert _rows(validate_schema.get_dataset_schema(SERVICE_URL, layer=layer)) == EXPECTED_LAYER_ROWS


def test_item_id_with_layer_name(requests_made):
    assert _rows(validate_schema.get_dataset_schema(ITEM_ID, layer="TAX_LOT_POLYGON")) == EXPECTED_LAYER_ROWS


def test_table_has_no_geometry_row(requests_made):
    schema = validate_schema.get_dataset_schema(SERVICE_URL, layer="CONDO")
    assert _rows(schema) == [["OBJECTID", "OID", 4], ["CONDO_NUM", "String", 4]]


def test_load_reference_schema_accepts_url(requests_made):
    assert _rows(compare.load_reference_schema(f"{SERVICE_URL}/0")) == EXPECTED_LAYER_ROWS


def test_every_request_is_read_only_json(requests_made):
    validate_schema.get_dataset_schema(ITEM_ID, layer="TAX_LOT_POLYGON")
    assert requests_made and all(params == {"f": "json"} for _, params in requests_made)


def test_error_in_response_body_raises(requests_made):
    with pytest.raises(ValueError, match="returned an error"):
        validate_schema.get_dataset_schema(f"{SERVICE_URL}/9")


def test_connection_failure_raises(monkeypatch):
    def fail(*args, **kwargs):
        raise requests.ConnectionError("unreachable")

    monkeypatch.setattr(rest_schema.requests, "get", fail)
    with pytest.raises(ValueError, match="Could not read REST endpoint"):
        validate_schema.get_dataset_schema(f"{SERVICE_URL}/0")


def test_service_url_without_layer_raises(requests_made):
    with pytest.raises(ValueError, match="layer name or ID is required"):
        validate_schema.get_dataset_schema(SERVICE_URL)


def test_layer_conflicting_with_layer_url_raises(requests_made):
    with pytest.raises(ValueError, match="conflicts with the layer URL"):
        validate_schema.get_dataset_schema(f"{SERVICE_URL}/0", layer="CONDO")


def test_layer_matching_layer_url_id_is_accepted(requests_made):
    assert _rows(validate_schema.get_dataset_schema(f"{SERVICE_URL}/0", layer="0")) == EXPECTED_LAYER_ROWS


def test_field_entry_without_type_raises(monkeypatch):
    broken_layer = {**TABLE_JSON, "fields": [{"name": "OBJECTID", "length": None}]}

    def fake_get(url, params=None, timeout=None):
        return _FakeResponse(broken_layer)

    monkeypatch.setattr(rest_schema.requests, "get", fake_get)
    with pytest.raises(ValueError, match="without a name or type"):
        validate_schema.get_dataset_schema(f"{SERVICE_URL}/2")


def test_unknown_layer_name_lists_available(requests_made):
    with pytest.raises(ValueError, match="Available: \\['CONDO', 'TAX_LOT_POLYGON'\\]"):
        validate_schema.get_dataset_schema(SERVICE_URL, layer="SUB_LOT")


# --- Names for references --------------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        SERVICE_URL,
        f"{SERVICE_URL}/0",
        f"{SERVICE_URL}/",
        "https://services.example.com/arcgis/rest/services/Folder/demo/MapServer/3",
        ITEM_ID,
    ],
)
def test_service_name(requests_made, source):
    assert rest_schema.get_rest_service_name(source) == "demo"


def test_service_name_needs_a_service_url():
    with pytest.raises(ValueError, match="Not a FeatureServer or MapServer URL"):
        rest_schema.get_rest_service_name("https://services.example.com/arcgis/rest/services")


@pytest.mark.parametrize(("source", "layer"), [(f"{SERVICE_URL}/0", None), (SERVICE_URL, "0"), (ITEM_ID, "2")])
def test_layer_name_is_read_from_the_service(requests_made, source, layer):
    expected = "CONDO" if layer == "2" else "TAX_LOT_POLYGON"
    assert rest_schema.get_rest_layer_name(source, layer) == expected


@pytest.mark.parametrize(("source", "layer"), [(f"{SERVICE_URL}/0", None), (ITEM_ID, "TAX_LOT_POLYGON")])
def test_rest_reference_records_names_not_urls(requests_made, tmp_path, source, layer):
    path = reference_schema.write_reference_schema(source, tmp_path / "lots.schema.yml", layer)
    loaded = reference_schema.load_reference(path)
    text = path.read_text(encoding="utf-8")

    assert (loaded.name, loaded.format, loaded.captured_from) == ("TAX_LOT_POLYGON", "rest", "demo")
    assert "http" not in text and "example.com" not in text and ITEM_ID not in text
