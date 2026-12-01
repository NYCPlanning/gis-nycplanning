"""Command line for schema checks.

    python -m dcpgis.compare_schema compare <test> <reference> [--test-layer L] [--reference-layer L] [--strictness S]
    python -m dcpgis.compare_schema write <dataset> <reference.schema.yml> [--layer L] [--strictness S] [--overwrite]

compare exits 0 when nothing failed, 1 when something failed, 2 when the comparison couldn't run.
write exits 0 when the reference was written, 2 when it wasn't.
"""

import argparse
import sys

from dcpgis.validate.compare import compare_schema
from dcpgis.validate.reference_schema import DEFAULT_REFERENCE_STRICTNESS, write_reference_schema
from dcpgis.validate.strictness import LEVELS

_DATASET_HELP = (
    "a shapefile or .gdb path, the full path to an OS-authentication .sde connection file, "
    "an ArcGIS REST layer or service URL, or an ArcGIS Online item ID"
)
_LAYER_HELP = "for a .gdb, a REST service or item ID (name or numeric ID), or an .sde file (SCHEMA.TABLE)"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m dcpgis.compare_schema")
    commands = parser.add_subparsers(dest="command", required=True)

    compare = commands.add_parser("compare", help="Compare a dataset's schema against a reference.")
    compare.add_argument("test", help=f"Dataset to check: {_DATASET_HELP}.")
    compare.add_argument("reference", help="Known-good schema: a .schema.yml reference, or any dataset.")
    compare.add_argument("--test-layer", help=f"Layer within test, {_LAYER_HELP}.")
    compare.add_argument("--reference-layer", help="Layer within reference, if it's a dataset.")
    compare.add_argument(
        "--strictness",
        choices=list(LEVELS),
        help="Default: a YAML reference's own level, otherwise standard. Only strict checks field order.",
    )

    write = commands.add_parser("write", help="Save a dataset's schema as a reference.")
    write.add_argument("dataset", help=f"Dataset to capture: {_DATASET_HELP}.")
    write.add_argument("path", help="Reference file to write, ending in .schema.yml.")
    write.add_argument("--layer", help=f"Layer within dataset, {_LAYER_HELP}.")
    write.add_argument(
        "--strictness",
        choices=list(LEVELS),
        default=DEFAULT_REFERENCE_STRICTNESS,
        help="Level stored in the reference (default %(default)s).",
    )
    write.add_argument("--overwrite", action="store_true", help="Replace an existing reference.")
    return parser


def _compare(args: argparse.Namespace) -> int:
    try:
        diff = compare_schema(args.test, args.reference, args.test_layer, args.reference_layer, args.strictness)
    except ValueError as exc:
        # Exit 2 means the comparison couldn't run, so scripts can tell it apart from exit 1, a failed check.
        print(f"Comparison could not be run: {exc}", file=sys.stderr)
        return 2
    print(diff)
    return 0 if diff.passed else 1


def _write(args: argparse.Namespace) -> int:
    try:
        path = write_reference_schema(
            args.dataset, args.path, args.layer, strictness=args.strictness, overwrite=args.overwrite
        )
    except ValueError as exc:
        print(f"Reference not written: {exc}", file=sys.stderr)
        return 2
    print(f"Wrote {path}")
    return 0


def main() -> None:
    args = _parser().parse_args()
    sys.exit(_compare(args) if args.command == "compare" else _write(args))


if __name__ == "__main__":
    main()
