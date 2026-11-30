"""Strictness levels: how a comparison pairs fields, and how much each difference matters.

A comparison pairs each test field with a reference field, then grades every difference
as fail, warn or info. A level sets both, and per-rule overrides adjust it. A difference
a level relaxes is graded info and still reported, never dropped.

| Rule                         | strict  | standard           | lenient                        |
|------------------------------|---------|--------------------|--------------------------------|
| Name matching                | exact   | ignores case       | ignores case, 10-char names    |
| System fields                | by name | by role            | by role                        |
| Similar types count as equal | no      | no                 | SmallInteger/Integer, Single/Double |
| Fail                         | added, removed, type, nullable, alias, domain, order | added, removed, type, nullable, domain, order | removed, type |
| Warn                         | length, precision, scale | length, precision, scale, alias | added, nullable, domain |
| Info                         | -       | name               | everything else                |
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass

FAIL, WARN, INFO = "fail", "warn", "info"

# What a severity can be set for: a field added or removed, a property that changed, a
# name matched loosely, or a field that moved.
RULES = (
    "added",
    "removed",
    "name",
    "type",
    "length",
    "nullable",
    "precision",
    "scale",
    "alias",
    "domain",
    "domain_definition",
    "order",
)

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
    equivalent_types: frozenset[frozenset[str]]
    fail: frozenset[str]
    warn: frozenset[str]


LEVELS = {
    "strict": Level(
        name="strict",
        ignore_case=False,
        match_shapefile_names=False,
        match_system_fields_by_role=False,
        equivalent_types=frozenset(),
        fail=frozenset({"added", "removed", "type", "nullable", "alias", "domain", "domain_definition", "order"}),
        warn=frozenset({"length", "precision", "scale"}),
    ),
    "standard": Level(
        name="standard",
        ignore_case=True,
        match_shapefile_names=False,
        match_system_fields_by_role=True,
        equivalent_types=frozenset(),
        fail=frozenset({"added", "removed", "type", "nullable", "domain", "domain_definition", "order"}),
        warn=frozenset({"length", "precision", "scale", "alias"}),
    ),
    "lenient": Level(
        name="lenient",
        ignore_case=True,
        match_shapefile_names=True,
        match_system_fields_by_role=True,
        equivalent_types=frozenset({frozenset({"SmallInteger", "Integer"}), frozenset({"Single", "Double"})}),
        fail=frozenset({"removed", "type"}),
        warn=frozenset({"added", "nullable", "domain", "domain_definition"}),
    ),
}


@dataclass(frozen=True)
class Overrides:
    """Per-rule adjustments to a level.

    ignore_fields: fields whose differences are all graded info (names ignore case).
    ignore_properties: rules graded info for every field.
    fail_on, warn_on: rules graded fail or warn at any level.

    Prefer ignore_fields over ignore_properties: ignoring a property for every field can
    hide a real change in a field nobody meant to excuse.
    """

    ignore_fields: frozenset[str] = frozenset()
    ignore_properties: frozenset[str] = frozenset()
    fail_on: frozenset[str] = frozenset()
    warn_on: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        for name in ("ignore_fields", "ignore_properties", "fail_on", "warn_on"):
            values = frozenset(getattr(self, name))
            if name == "ignore_fields":
                values = frozenset(value.lower() for value in values)
            else:
                unknown = sorted(values - set(RULES))
                if unknown:
                    raise ValueError(f"Unknown rules in {name}: {unknown}. Rules: {', '.join(RULES)}")
            object.__setattr__(self, name, values)
        both = sorted(self.fail_on & self.warn_on)
        if both:
            raise ValueError(f"Rules can't be in both fail_on and warn_on: {both}")

    @classmethod
    def of(
        cls,
        ignore_fields: Iterable[str] = (),
        ignore_properties: Iterable[str] = (),
        fail_on: Iterable[str] = (),
        warn_on: Iterable[str] = (),
    ) -> "Overrides":
        return cls(frozenset(ignore_fields), frozenset(ignore_properties), frozenset(fail_on), frozenset(warn_on))


def get_level(name: str) -> Level:
    """Raises ValueError for an unknown level."""
    if name not in LEVELS:
        raise ValueError(f"Unknown strictness {name!r}; use one of {', '.join(LEVELS)}")
    return LEVELS[name]


def grade(
    rule: str, field_name: str, level: Level, overrides: Overrides, test: object = None, reference: object = None
) -> tuple[str, str]:
    """Return (severity, note) for one difference. The note says why it was relaxed."""
    if field_name.lower() in overrides.ignore_fields:
        return INFO, "field ignored"
    if rule in overrides.ignore_properties:
        return INFO, f"{rule} ignored"
    if rule in overrides.fail_on:
        return FAIL, ""
    if rule in overrides.warn_on:
        return WARN, ""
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
