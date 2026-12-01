"""Strictness levels: how a comparison pairs fields, and how much each difference matters.

A comparison pairs each test field with a reference field, then grades every difference
as fail, warn or info. A level sets both. A difference a level relaxes is graded info
and still reported, never dropped.

| Rule                         | strict  | standard           | lenient                        |
|------------------------------|---------|--------------------|--------------------------------|
| Name matching                | exact   | ignores case       | ignores case, 10-char names    |
| System fields                | by name | by role            | by role                        |
| Field order                  | checked | not checked        | not checked                    |
| Similar types count as equal | no      | no                 | SmallInteger/Integer, Single/Double |
| Fail                         | added, removed, type, nullable, alias, domain, order | added, removed, type, nullable, domain | removed, type |
| Warn                         | length, precision, scale | length, precision, scale, alias | added, nullable, domain |
| Info                         | -       | name               | everything else                |
"""

from collections.abc import Callable
from dataclasses import dataclass

FAIL, WARN, INFO = "fail", "warn", "info"

# Shapefiles cut field names to 10 characters.
_SHAPEFILE_NAME_LENGTH = 10

# System fields other than the ID and geometry, by the names each format gives them.
_SYSTEM_FIELD_NAMES = {
    "shape_length": {"shape_length", "shape_leng", "shape.stlength()", "shape__length"},
    "shape_area": {"shape_area", "shape.starea()", "shape__area"},
}


@dataclass(frozen=True)
class Level:
    name: str
    ignore_case: bool
    match_shapefile_names: bool
    match_system_fields_by_role: bool
    check_order: bool
    equivalent_types: frozenset[frozenset[str]]
    fail: frozenset[str]
    warn: frozenset[str]


LEVELS = {
    "strict": Level(
        name="strict",
        ignore_case=False,
        match_shapefile_names=False,
        match_system_fields_by_role=False,
        check_order=True,
        equivalent_types=frozenset(),
        fail=frozenset({"added", "removed", "type", "nullable", "alias", "domain", "domain_definition", "order"}),
        warn=frozenset({"length", "precision", "scale"}),
    ),
    "standard": Level(
        name="standard",
        ignore_case=True,
        match_shapefile_names=False,
        match_system_fields_by_role=True,
        check_order=False,
        equivalent_types=frozenset(),
        fail=frozenset({"added", "removed", "type", "nullable", "domain", "domain_definition"}),
        warn=frozenset({"length", "precision", "scale", "alias"}),
    ),
    "lenient": Level(
        name="lenient",
        ignore_case=True,
        match_shapefile_names=True,
        match_system_fields_by_role=True,
        check_order=False,
        equivalent_types=frozenset({frozenset({"SmallInteger", "Integer"}), frozenset({"Single", "Double"})}),
        fail=frozenset({"removed", "type"}),
        warn=frozenset({"added", "nullable", "domain", "domain_definition"}),
    ),
}


def get_level(name: str) -> Level:
    """Raises ValueError for an unknown level."""
    if name not in LEVELS:
        raise ValueError(f"Unknown strictness {name!r}; use one of {', '.join(LEVELS)}")
    return LEVELS[name]


def grade(rule: str, level: Level, test: object = None, reference: object = None) -> tuple[str, str]:
    """Return (severity, note) for one difference. The note says why it was relaxed.

    rule: "added", "removed", "order", or the property that changed ("name" for a loosely
    matched name).
    """
    if rule == "type" and frozenset({test, reference}) in level.equivalent_types:
        return INFO, "similar types"
    if rule in level.fail:
        return FAIL, ""
    if rule in level.warn:
        return WARN, ""
    return INFO, f"relaxed at {level.name}"


def _system_role(name: str, field_type: str) -> str | None:
    if field_type == "OID":
        return "oid"
    if field_type == "Geometry":
        return "geometry"
    return next((role for role, names in _SYSTEM_FIELD_NAMES.items() if name.lower() in names), None)


def pair_fields(
    test_fields: list[tuple[str, str]], reference_fields: list[tuple[str, str]], level: Level
) -> tuple[list[tuple[str, str, str]], list[str], list[str]]:
    """Pair test fields with reference fields, each given as (name, type).

    Exact names pair first. Then, as the level allows: system fields by role, names that
    differ only in case, and names that match once cut to a shapefile's 10 characters. A
    loose pairing is only made when it's unambiguous: one candidate on each side.

    Returns:
        (pairs, unpaired test names, unpaired reference names). Each pair is
        (test name, reference name, how it was matched), with "" for an exact match.
    """
    test_left = dict(test_fields)
    reference_left = dict(reference_fields)
    pairs: list[tuple[str, str, str]] = []

    def match(key: Callable[[str, str], str | None], note: str) -> None:
        test_keys: dict = {}
        for name, field_type in test_left.items():
            test_keys.setdefault(key(name, field_type), []).append(name)
        reference_keys: dict = {}
        for name, field_type in reference_left.items():
            reference_keys.setdefault(key(name, field_type), []).append(name)
        for value, test_names in test_keys.items():
            reference_names = reference_keys.get(value, [])
            if value is not None and len(test_names) == 1 and len(reference_names) == 1:
                pairs.append((test_names[0], reference_names[0], note))
                del test_left[test_names[0]]
                del reference_left[reference_names[0]]

    match(lambda name, _: name, "")
    if level.match_system_fields_by_role:
        match(_system_role, "matched by role")
    if level.ignore_case:
        match(lambda name, _: name.lower(), "names differ in case")
    if level.match_shapefile_names:
        match(lambda name, _: name.lower()[:_SHAPEFILE_NAME_LENGTH], "shapefile name cut to 10 characters")

    return pairs, list(test_left), list(reference_left)
