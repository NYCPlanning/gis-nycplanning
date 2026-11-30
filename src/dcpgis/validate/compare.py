"""Compare a dataset's schema against a reference, grade the differences, and report them.

Three separate steps: diff_schemas pairs fields and finds every difference, the
strictness level grades each one fail, warn or info, and SchemaDiff reports them as
text, JSON or log lines. compare_schema runs all three from paths.
"""

import datetime
import json
import logging
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

import pandas as pd

from dcpgis.validate import reference_schema, rest_schema
from dcpgis.validate.schema import (
    _REQUIRED_COLUMNS,
    SCHEMA_COLUMNS,
    _normalize_types,
    _plain_value,
    get_dataset_schema,
)
from dcpgis.validate.strictness import FAIL, INFO, WARN, Overrides, get_level, grade, pair_fields

DEFAULT_STRICTNESS = "standard"

# Properties where an empty value means the source didn't say, so they aren't compared.
# For the others, empty is a real value: no domain, or no precision for a text field.
_EMPTY_MEANS_UNKNOWN = {"nullable", "alias"}

_SECTION_TITLES = {FAIL: "Failures", WARN: "Warnings", INFO: "Notes"}


@dataclass(frozen=True)
class Finding:
    """One difference between the test and reference schemas.

    kind: "added" (only in the test), "removed" (only in the reference), "changed" (a
        property differs; `property` says which, "name" for a loosely matched name) or
        "reordered" (the field moved; test and reference are 1-based positions).
    field: the reference's field name, or the test's for an added field.
    note: why the severity was relaxed, or how the field was matched.
    """

    kind: str
    field: str
    property: str | None
    test: Any
    reference: Any
    severity: str
    note: str = ""


class SchemaCheckFailed(Exception):
    """Raised by SchemaDiff.raise_for_failures when a check has failures."""

    def __init__(self, diff: "SchemaDiff"):
        super().__init__(diff.summary())
        self.diff = diff


@dataclass(frozen=True)
class SchemaDiff:
    """The graded differences between a test schema and a reference schema, plus what was compared."""

    findings: list[Finding]
    strictness: str = DEFAULT_STRICTNESS
    test: str | None = None
    test_layer: str | None = None
    reference: str | None = None
    reference_layer: str | None = None
    checked_at: str | None = None

    def _with(self, severity: str) -> list[Finding]:
        return [f for f in self.findings if f.severity == severity]

    @property
    def failures(self) -> list[Finding]:
        return self._with(FAIL)

    @property
    def warnings(self) -> list[Finding]:
        return self._with(WARN)

    @property
    def notes(self) -> list[Finding]:
        return self._with(INFO)

    @property
    def passed(self) -> bool:
        """True when nothing failed; warnings and notes are allowed."""
        return not self.failures

    @property
    def is_match(self) -> bool:
        """True when the schemas are identical: no differences of any severity."""
        return not self.findings

    def _of_kind(self, kind: str, columns: list[str]) -> pd.DataFrame:
        rows = [{column: getattr(f, column) for column in columns} for f in self.findings if f.kind == kind]
        return pd.DataFrame(rows, columns=columns).rename(columns={"field": "name"})

    @property
    def added_fields(self) -> pd.DataFrame:
        return self._of_kind("added", ["field", "test", "severity"])

    @property
    def removed_fields(self) -> pd.DataFrame:
        return self._of_kind("removed", ["field", "reference", "severity"])

    @property
    def changed_fields(self) -> pd.DataFrame:
        return self._of_kind("changed", ["field", "property", "test", "reference"])

    @property
    def reordered_fields(self) -> pd.DataFrame:
        return self._of_kind("reordered", ["field", "test", "reference"])

    def summary(self) -> str:
        """One line: the outcome and the count at each severity."""
        if self.is_match:
            outcome = "Schemas match"
        elif self.passed:
            outcome = "Schema check passed" + (" with warnings" if self.warnings else "")
        else:
            outcome = "Schema check failed"
        counts = f"{len(self.failures)} failed, {len(self.warnings)} warned, {len(self.notes)} noted"
        return f"{outcome} (strictness: {self.strictness}): {counts}."

    def __str__(self) -> str:
        sections = [self.summary()]
        for severity, title in _SECTION_TITLES.items():
            findings = self._with(severity)
            if findings:
                sections.append(f"{title}:\n{_table([_display_row(f) for f in findings])}")
        return "\n\n".join(sections)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "strictness": self.strictness,
            "test": self.test,
            "test_layer": self.test_layer,
            "reference": self.reference,
            "reference_layer": self.reference_layer,
            "checked_at": self.checked_at,
            "counts": {FAIL: len(self.failures), WARN: len(self.warnings), INFO: len(self.notes)},
            "findings": [asdict(f) for f in self.findings],
        }

    def to_json(self, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, default=str)

    def log(self, logger: logging.Logger) -> None:
        """Failures at ERROR, warnings at WARNING, notes at DEBUG, and the summary at INFO."""
        levels = {FAIL: logging.ERROR, WARN: logging.WARNING, INFO: logging.DEBUG}
        for finding in self.findings:
            logger.log(levels[finding.severity], _log_line(finding))
        logger.info(self.summary())

    def raise_for_failures(self) -> None:
        """Raise SchemaCheckFailed if anything failed."""
        if not self.passed:
            raise SchemaCheckFailed(self)


def _display_row(finding: Finding) -> dict[str, str]:
    return {
        "kind": finding.kind,
        "field": finding.field,
        "property": finding.property or "",
        "test": "" if finding.test is None else str(finding.test),
        "reference": "" if finding.reference is None else str(finding.reference),
        "note": finding.note,
    }


def _table(rows: list[dict[str, str]]) -> str:
    """Left-aligned columns with a header row. Plain string formatting, so the report
    doesn't depend on pandas' display settings."""
    columns = list(rows[0])
    widths = {column: max(len(column), *(len(row[column]) for row in rows)) for column in columns}
    lines = [[column.ljust(widths[column]) for column in columns]]
    lines += [[row[column].ljust(widths[column]) for column in columns] for row in rows]
    return "\n".join("  " + "  ".join(line).rstrip() for line in lines)


def _log_line(finding: Finding) -> str:
    detail = f" {finding.property}" if finding.property else ""
    note = f" ({finding.note})" if finding.note else ""
    return f"{finding.kind} {finding.field}{detail}: test={finding.test!r} reference={finding.reference!r}{note}"


def _describe(row: pd.Series) -> str:
    """A field's type and length, e.g. "String(15)", for added and removed fields."""
    length = _plain_value(row["length"])
    return f"{row['type']}({length})" if length else str(row["type"])


def diff_schemas(
    test_schema: pd.DataFrame,
    reference_schema: pd.DataFrame,
    check_field_order: bool = False,
    strictness: str = DEFAULT_STRICTNESS,
    overrides: Overrides | None = None,
) -> SchemaDiff:
    """Pair the fields of two schema dataframes, find every difference, and grade it.

    A property is compared only when both schemas have its column. Two empty values
    match, and an empty value against a set one is a change, except for nullable and
    alias, where empty means the source didn't say, so it's skipped.

    Raises:
        ValueError: an unknown strictness level.
    """
    level = get_level(strictness)
    overrides = overrides or Overrides()
    test_rows = {row["name"]: row for _, row in test_schema.iterrows()}
    reference_rows = {row["name"]: row for _, row in reference_schema.iterrows()}

    pairs, added, removed = pair_fields(
        [(name, row["type"]) for name, row in test_rows.items()],
        [(name, row["type"]) for name, row in reference_rows.items()],
        level,
    )

    def finding(kind: str, field_name: str, prop: str | None, test: Any, reference: Any, note: str = "") -> Finding:
        severity, grade_note = grade(prop or kind, field_name, level, overrides, test, reference)
        return Finding(kind, field_name, prop, test, reference, severity, note or grade_note)

    findings = [finding("added", name, None, _describe(test_rows[name]), None) for name in added]
    findings += [finding("removed", name, None, None, _describe(reference_rows[name])) for name in removed]

    compared = [c for c in SCHEMA_COLUMNS[1:] if c in test_schema.columns and c in reference_schema.columns]
    for test_name, reference_name, match_note in sorted(pairs, key=lambda pair: pair[1]):
        if test_name != reference_name:
            findings.append(finding("changed", reference_name, "name", test_name, reference_name, match_note))
        for prop in compared:
            test_value = _plain_value(test_rows[test_name][prop])
            reference_value = _plain_value(reference_rows[reference_name][prop])
            if prop in _EMPTY_MEANS_UNKNOWN and (test_value is None or reference_value is None):
                continue
            if test_value != reference_value:
                findings.append(finding("changed", reference_name, prop, test_value, reference_value))

    if check_field_order:
        test_positions = {name: position for position, name in enumerate(test_rows, start=1)}
        reference_positions = {name: position for position, name in enumerate(reference_rows, start=1)}
        for test_name, reference_name, _ in sorted(pairs, key=lambda pair: test_positions[pair[0]]):
            test_position, reference_position = test_positions[test_name], reference_positions[reference_name]
            if test_position != reference_position:
                findings.append(finding("reordered", reference_name, "order", test_position, reference_position))

    return SchemaDiff(findings=findings, strictness=level.name)


def _is_yaml_reference(reference: Path | str) -> bool:
    return str(reference).lower().endswith((".yml", ".yaml"))


def load_reference_schema(reference: Path | str, layer: str | None = None) -> pd.DataFrame:
    """Load a reference schema to compare a dataset against.

    Args:
        reference (Union[Path, str]): A YAML reference (see reference_schema); a CSV
            with at least "name", "type", and "length" columns (and optionally any other
            SCHEMA_COLUMNS except domain_definition, which a CSV can't hold); or any
            dataset `get_dataset_schema` accepts.
        layer (Optional[str]): Layer name within `reference`, if it is a dataset.

    Returns:
        pd.DataFrame: Reference schema, in the same shape returned by
            `get_dataset_schema`.

    Raises:
        ValueError: the YAML reference or CSV is invalid.
    """
    if _is_yaml_reference(reference):
        return reference_schema.load_reference(reference).fields

    # Check for REST before Path(): on Windows, Path("https://...") turns the slashes into backslashes.
    is_remote = rest_schema.is_rest_url(reference) or rest_schema.is_item_id(reference)
    if not is_remote and Path(reference).suffix.lower() == ".csv":
        reference_fields = pd.read_csv(reference)
        missing = [column for column in _REQUIRED_COLUMNS if column not in reference_fields.columns]
        if missing:
            raise ValueError(f"Reference CSV {reference} is missing columns: {missing}")
        columns = [c for c in SCHEMA_COLUMNS if c in reference_fields.columns and c != "domain_definition"]
        return _normalize_types(reference_fields[columns].copy())

    return get_dataset_schema(reference, layer=layer)


def compare_schema(
    test: Path | str,
    reference: Path | str,
    test_layer: str | None = None,
    reference_layer: str | None = None,
    check_field_order: bool | None = None,
    strictness: str | None = None,
    overrides: Overrides | None = None,
) -> SchemaDiff:
    """Compare a test dataset's schema against a reference schema.

    Args:
        test (Union[Path, str]): Dataset being vetted: anything `get_dataset_schema` accepts.
        reference (Union[Path, str]): Known-good schema to compare against: a YAML
            reference, anything `get_dataset_schema` accepts, or a CSV with "name",
            "type", and "length" columns.
        test_layer (Optional[str]): Layer name within `test`, if applicable.
        reference_layer (Optional[str]): Layer name within `reference`, if it is a
            dataset.
        check_field_order (Optional[bool]): When True, also flag fields present in both
            schemas whose position differs between them. When None (the default), a
            YAML reference's own check_field_order setting decides; otherwise it's off.
        strictness (Optional[str]): strict, standard or lenient (see strictness.py).
            When None (the default), a YAML reference's own strictness decides;
            otherwise it's standard.
        overrides (Optional[Overrides]): per-rule adjustments to the level.

    Returns:
        SchemaDiff: every difference, graded. `passed` is True when nothing failed.

    Raises:
        ValueError: a dataset or reference can't be read, or an unknown strictness.
    """
    test_schema = get_dataset_schema(test, layer=test_layer)
    if _is_yaml_reference(reference):
        reference_file = reference_schema.load_reference(reference)
        reference_fields = reference_file.fields
        check_field_order = reference_file.check_field_order if check_field_order is None else check_field_order
        strictness = strictness or reference_file.strictness
    else:
        reference_fields = load_reference_schema(reference, layer=reference_layer)

    diff = diff_schemas(
        test_schema,
        reference_fields,
        check_field_order=bool(check_field_order),
        strictness=strictness or DEFAULT_STRICTNESS,
        overrides=overrides,
    )
    return replace(
        diff,
        test=str(test),
        test_layer=test_layer,
        reference=str(reference),
        reference_layer=reference_layer,
        checked_at=datetime.datetime.now().isoformat(timespec="seconds"),
    )
