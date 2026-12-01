"""Read a layer's field schema from an ArcGIS REST feature or map service.

Read-only: every request is a GET with f=json. No credentials are sent, so only public
services work for now.

Known differences from a feature class read:
- A MapServer layer lists only its visible fields, so a hidden field looks removed.
- Aliases can be set in the published map rather than on the feature class.
- REST reports no precision or scale.
- Hosted layers name geometry measure fields Shape__Area/Shape__Length.
"""

import re

import requests

_TIMEOUT_SECONDS = 30
_DEFAULT_PORTAL_URL = "https://www.arcgis.com"
_ITEM_ID_PATTERN = re.compile(r"[0-9a-f]{32}")
_LAYER_URL_PATTERN = re.compile(r"/(FeatureServer|MapServer)/\d+$", re.IGNORECASE)
_SERVICE_URL_PATTERN = re.compile(r"/(FeatureServer|MapServer)$", re.IGNORECASE)
_SERVICE_NAME_PATTERN = re.compile(r"/([^/]+)/(?:FeatureServer|MapServer)(?:/\d+)?/?$", re.IGNORECASE)


def is_rest_url(value: object) -> bool:
    return isinstance(value, str) and value.lower().startswith(("http://", "https://"))


def is_item_id(value: object) -> bool:
    return isinstance(value, str) and _ITEM_ID_PATTERN.fullmatch(value) is not None


def _get_json(url: str) -> dict:
    try:
        response = requests.get(url, params={"f": "json"}, timeout=_TIMEOUT_SECONDS)
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise ValueError(f"Could not read REST endpoint: {url}") from exc

    # ArcGIS REST reports most errors as HTTP 200 with an "error" object in the body.
    if "error" in payload:
        error = payload["error"]
        raise ValueError(f"REST endpoint returned an error for {url}: {error.get('code')} {error.get('message')}")
    return payload


def resolve_item_url(item_id: str, portal_url: str = _DEFAULT_PORTAL_URL) -> str:
    """Return the service URL of a public ArcGIS Online (or Portal) item."""
    if not is_item_id(item_id):
        raise ValueError(f"Not an ArcGIS item ID: {item_id!r}")

    item = _get_json(f"{portal_url.rstrip('/')}/sharing/rest/content/items/{item_id}")
    url = item.get("url")
    if not url:
        raise ValueError(f"Item {item_id} has no service URL (item type: {item.get('type')})")
    return url


def _resolve_layer_url(url: str, layer: str | None) -> str:
    """Return a layer URL, from either a layer URL or a service URL plus a layer name or ID."""
    url = url.rstrip("/")
    if _LAYER_URL_PATTERN.search(url):
        if layer is not None and layer != url.rsplit("/", 1)[1]:
            raise ValueError(f"Layer {layer!r} conflicts with the layer URL {url}; use the service URL to pick a layer")
        return url
    if not _SERVICE_URL_PATTERN.search(url):
        raise ValueError(f"Not a FeatureServer or MapServer URL: {url}")
    if layer is None:
        raise ValueError(f"A layer name or ID is required with a service URL: {url}")
    if layer.isdigit():
        return f"{url}/{layer}"

    service = _get_json(url)
    items = service.get("layers", []) + service.get("tables", [])
    matches = [item["id"] for item in items if item.get("name") == layer]
    if len(matches) != 1:
        available = sorted(item.get("name") for item in items)
        raise ValueError(f"Expected one layer named {layer!r} in {url}, found {len(matches)}. Available: {available}")
    return f"{url}/{matches[0]}"


def get_rest_service_name(source: str) -> str:
    """The service's name (e.g. DTM_ETL_DAILY_view), from a layer or service URL or an item ID."""
    url = resolve_item_url(source) if is_item_id(source) else source
    match = _SERVICE_NAME_PATTERN.search(url)
    if not match:
        raise ValueError(f"Not a FeatureServer or MapServer URL: {url}")
    return match.group(1)


def get_rest_layer_name(source: str, layer: str | None = None) -> str:
    """The layer's name as the service reports it, for a layer given by URL or numeric ID."""
    url = resolve_item_url(source) if is_item_id(source) else source
    return str(_get_json(_resolve_layer_url(url, layer))["name"])


def _get_domain_definition(domain: dict) -> dict:
    """Convert a REST field domain to the definition form schema.SCHEMA_COLUMNS describes.

    Raises:
        ValueError: the domain is neither a coded-value nor a range domain.
    """
    if domain.get("type") == "codedValue":
        return {"type": "coded", "values": {str(value["code"]): value["name"] for value in domain["codedValues"]}}
    if domain.get("type") == "range":
        low, high = domain["range"]
        return {"type": "range", "min": float(low), "max": float(high)}
    raise ValueError(f"Unsupported REST domain type {domain.get('type')!r} for domain {domain.get('name')!r}")


def get_rest_layer_fields(source: str, layer: str | None = None) -> list[dict]:
    """Return a REST layer's fields, in service order, as dicts with name, type, length,
    nullable, alias, domain and domain_definition.

    Args:
        source: a layer URL, a service URL, or an ArcGIS Online item ID.
        layer: a layer name or numeric ID. Required with a service URL or item ID; with a
            layer URL, it must be omitted or match the URL's layer ID.

    Types are the literal esriFieldType* names with the prefix removed, the same
    vocabulary as the File Geodatabase reader. `length` is the length REST reports, which may
    be None; the caller fills in fixed lengths. A field without an alias gets its name.

    REST doesn't list geometry as a field, so a Geometry row is added after the ObjectID
    field (the usual geodatabase order). Its position is a guess, which matters only
    when field order is checked, and its nullability isn't reported.
    """
    url = resolve_item_url(source) if is_item_id(source) else source
    layer_url = _resolve_layer_url(url, layer)
    definition = _get_json(layer_url)
    if "fields" not in definition:
        raise ValueError(f"No field list at {layer_url}; is it a layer or table?")

    fields = []
    for f in definition["fields"]:
        if not f.get("name") or not f.get("type"):
            raise ValueError(f"Field entry without a name or type at {layer_url}: {f}")
        domain = f.get("domain")
        fields.append(
            {
                "name": f["name"],
                "type": f["type"].removeprefix("esriFieldType"),
                "length": f.get("length"),
                "nullable": f.get("nullable"),
                "alias": f.get("alias") or f["name"],
                "domain": domain.get("name") if domain else None,
                "domain_definition": _get_domain_definition(domain) if domain else None,
            }
        )

    if definition.get("geometryType"):
        geometry_name = (definition.get("geometryField") or {}).get("name", "Shape")
        oid_index = next((i for i, f in enumerate(fields) if f["type"] == "OID"), -1)
        fields.insert(
            oid_index + 1,
            {
                "name": geometry_name,
                "type": "Geometry",
                "length": None,
                "nullable": None,
                "alias": geometry_name,
                "domain": None,
                "domain_definition": None,
            },
        )

    return fields
