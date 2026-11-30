"""Command line for schema checks: compare a dataset against a reference, or write a reference.

Compare (exit 0: nothing failed, 1: something failed, 2: the comparison couldn't run):
    python -m dcpgis.compare_schema --test <dataset> --reference <dataset, .schema.yml or .csv>
        [--test-layer L] [--reference-layer L] [--strictness strict|standard|lenient]
        [--ignore-fields A,B] [--ignore-properties P] [--fail-on R] [--warn-on R]
        [--strict-order] [--format text|json]

Write a reference (exit 0: written, 2: not written):
    python -m dcpgis.compare_schema --write-reference --dataset <dataset> --product P --role source|output
        [--layer L] [--name N] [--strictness S] [--strict-order] [--overwrite] [--schemas-root DIR]
"""

import argparse
import sys

from dcpgis.cli import CLI, CLIArgument
from dcpgis.validate.compare import compare_schema
from dcpgis.validate.reference_schema import (
    DEFAULT_REFERENCE_STRICTNESS,
    DEFAULT_SCHEMAS_ROOT,
    ROLES,
    write_reference_schema,
)
from dcpgis.validate.strictness import LEVELS, RULES, Overrides

_LIST_HELP = "Comma-separated, e.g. A,B."
_RULES_HELP = f"Rules: {', '.join(RULES)}."

COMPARE_SCHEMA_ARGS: list[CLIArgument] = [
    CLIArgument(
        name_or_flag="--test",
        required=False,
        help_msg="Dataset to check: a shapefile or .gdb path, the full path to an OS-authentication "
        ".sde connection file, an ArcGIS REST layer or service URL, or an ArcGIS Online item ID.",
    ),
    CLIArgument(
        name_or_flag="--reference",
        required=False,
        help_msg="Known-good schema to compare against: a YAML reference (.schema.yml), any dataset "
        "--test accepts, or a CSV with name/type/length columns.",
    ),
    CLIArgument(
        name_or_flag="--test-layer",
        required=False,
        help_msg="Layer within --test, for a multi-layer source: a File Geodatabase, REST service URL "
        "or item ID (REST layers also accept a numeric ID), or an .sde file (SCHEMA.TABLE).",
    ),
    CLIArgument(
        name_or_flag="--reference-layer",
        required=False,
        help_msg="Layer within --reference, if it is a multi-layer dataset (same rules as --test-layer).",
    ),
    CLIArgument(
        name_or_flag="--strictness",
        required=False,
        choices=list(LEVELS),
        help_msg="Comparing: the level to check at; without it, a YAML reference's own level, otherwise "
        f"standard. Writing: the level stored in the reference (default {DEFAULT_REFERENCE_STRICTNESS}).",
    ),
    CLIArgument(
        name_or_flag="--ignore-fields",
        required=False,
        help_msg=f"Fields whose differences are only noted, never failed or warned. {_LIST_HELP}",
    ),
    CLIArgument(
        name_or_flag="--ignore-properties",
        required=False,
        help_msg=f"Rules only noted for every field. Prefer --ignore-fields. {_LIST_HELP} {_RULES_HELP}",
    ),
    CLIArgument(
        name_or_flag="--fail-on",
        required=False,
        help_msg=f"Rules that fail at any level. {_LIST_HELP} {_RULES_HELP}",
    ),
    CLIArgument(
        name_or_flag="--warn-on",
        required=False,
        help_msg=f"Rules that warn at any level. {_LIST_HELP} {_RULES_HELP}",
    ),
    CLIArgument(
        name_or_flag="--strict-order",
        required=False,
        help_msg="Comparing: also flag fields whose position differs; without it, a YAML reference's own "
        "check_field_order setting decides, otherwise it's off. Writing: store check_field_order: true.",
        action="store_true",
        default=None,
    ),
    CLIArgument(
        name_or_flag="--format",
        required=False,
        choices=["text", "json"],
        help_msg="Report format for a comparison (default text).",
    ),
    CLIArgument(
        name_or_flag="--write-reference",
        required=False,
        help_msg="Write a reference from --dataset instead of comparing.",
        action="store_true",
        default=False,
    ),
    CLIArgument(
        name_or_flag="--dataset",
        required=False,
        help_msg="With --write-reference: the dataset to capture (anything --test accepts).",
    ),
    CLIArgument(
        name_or_flag="--layer",
        required=False,
        help_msg="With --write-reference: the layer within --dataset (same rules as --test-layer).",
    ),
    CLIArgument(
        name_or_flag="--product",
        required=False,
        help_msg="With --write-reference: the product folder the reference belongs in.",
    ),
    CLIArgument(
        name_or_flag="--role",
        required=False,
        choices=list(ROLES),
        help_msg="With --write-reference: source or output.",
    ),
    CLIArgument(
        name_or_flag="--name",
        required=False,
        help_msg="With --write-reference: the reference's name. Defaults to the layer's table name or the "
        "dataset's file name.",
    ),
    CLIArgument(
        name_or_flag="--overwrite",
        required=False,
        help_msg="With --write-reference: replace an existing reference.",
        action="store_true",
        default=None,
    ),
    CLIArgument(
        name_or_flag="--schemas-root",
        required=False,
        help_msg=f"With --write-reference: the folder holding each product's folder (default {DEFAULT_SCHEMAS_ROOT}).",
    ),
]

# Flags for one mode only. Using one in the other mode is an error.
_COMPARE_FLAGS = [
    "test",
    "reference",
    "test_layer",
    "reference_layer",
    "ignore_fields",
    "ignore_properties",
    "fail_on",
    "warn_on",
    "format",
]
_WRITE_FLAGS = ["dataset", "layer", "product", "role", "name", "overwrite", "schemas_root"]


def _flag(dest: str) -> str:
    return "--" + dest.replace("_", "-")


def _check_flags(
    parser: argparse.ArgumentParser, args: argparse.Namespace, mode: str, required: list[str], not_allowed: list[str]
) -> None:
    """Exit 2 with a usage message if a required flag is missing or another mode's flag is given."""
    missing = [_flag(dest) for dest in required if getattr(args, dest) is None]
    extra = [_flag(dest) for dest in not_allowed if getattr(args, dest) is not None]
    if missing:
        parser.error(f"{mode} needs {', '.join(missing)}")
    if extra:
        parser.error(f"{', '.join(extra)} can't be used with {mode}")


def _split(value: str | None) -> list[str]:
    return [item.strip() for item in (value or "").split(",") if item.strip()]


def _compare(args: argparse.Namespace) -> int:
    try:
        overrides = Overrides.of(
            ignore_fields=_split(args.ignore_fields),
            ignore_properties=_split(args.ignore_properties),
            fail_on=_split(args.fail_on),
            warn_on=_split(args.warn_on),
        )
        diff = compare_schema(
            test=args.test,
            reference=args.reference,
            test_layer=args.test_layer,
            reference_layer=args.reference_layer,
            check_field_order=args.strict_order,
            strictness=args.strictness,
            overrides=overrides,
        )
    except ValueError as exc:
        # Exit 2 means the comparison couldn't run (e.g. a missing dataset or a bad
        # reference file), so scripts can tell it apart from exit 1, a failed check.
        print(f"Comparison could not be run: {exc}", file=sys.stderr)
        return 2

    print(diff.to_json() if args.format == "json" else diff)
    # Warnings and notes don't fail the check.
    return 0 if diff.passed else 1


def _write_reference(args: argparse.Namespace) -> int:
    try:
        path = write_reference_schema(
            args.dataset,
            args.layer,
            product=args.product,
            role=args.role,
            name=args.name,
            schemas_root=args.schemas_root or DEFAULT_SCHEMAS_ROOT,
            check_field_order=bool(args.strict_order),
            strictness=args.strictness or DEFAULT_REFERENCE_STRICTNESS,
            overwrite=bool(args.overwrite),
        )
    except ValueError as exc:
        print(f"Reference not written: {exc}", file=sys.stderr)
        return 2

    print(f"Wrote {path}")
    return 0


def main() -> None:
    cli = CLI(default_args=[])  # --env isn't meaningful for this utility
    cli.add_arguments(COMPARE_SCHEMA_ARGS)
    args = cli.parse_args()

    if args.write_reference:
        _check_flags(cli.parser, args, "--write-reference", ["dataset", "product", "role"], _COMPARE_FLAGS)
        sys.exit(_write_reference(args))

    _check_flags(cli.parser, args, "a comparison", ["test", "reference"], _WRITE_FLAGS)
    sys.exit(_compare(args))


if __name__ == "__main__":
    main()
