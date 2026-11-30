import sys

from dcpgis.cli import CLI, CLIArgument
from dcpgis.validate.compare import compare_schema

COMPARE_SCHEMA_ARGS: list[CLIArgument] = [
    CLIArgument(
        name_or_flag="--test",
        required=True,
        help_msg="Dataset being vetted: a shapefile or .gdb path, the full path to an OS-authentication "
        ".sde connection file, an ArcGIS REST layer or service URL, or an ArcGIS Online item ID.",
    ),
    CLIArgument(
        name_or_flag="--reference",
        required=True,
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
        name_or_flag="--strict-order",
        required=False,
        help_msg="Also flag fields present in both schemas whose position differs between them. Without "
        "this flag, a YAML reference's own check_field_order setting decides; otherwise it's off.",
        action="store_true",
        default=None,
    ),
]


def main():
    cli = CLI(default_args=[])  # --env isn't meaningful for this utility
    cli.add_arguments(COMPARE_SCHEMA_ARGS)
    args = cli.parse_args()

    try:
        diff = compare_schema(
            test=args.test,
            reference=args.reference,
            test_layer=args.test_layer,
            reference_layer=args.reference_layer,
            check_field_order=args.strict_order,
        )
    except ValueError as exc:
        # Exit 2 means the comparison couldn't run (e.g. a missing dataset or a bad
        # reference file), so scripts can tell it apart from exit 1, a failed check.
        print(f"Comparison could not be run: {exc}", file=sys.stderr)
        sys.exit(2)

    print(diff)
    # Warnings and notes don't fail the check.
    sys.exit(0 if diff.passed else 1)


if __name__ == "__main__":
    main()
