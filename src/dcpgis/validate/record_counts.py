from pathlib import Path

from dcpgis.validate.schema import open_layer


def get_record_count_comparison(
    dataset_1: Path | str,
    dataset_2: Path | str,
    layer_1: str | None = None,
    layer_2: str | None = None,
) -> tuple[int, int]:
    """
    Compares the record count of an input dataset to an output dataset.

    Args:
        dataset_1 (Union[Path, str]): Path to the input dataset.
        dataset_2 (Union[Path, str]): Path to the output dataset.
        layer_1 (Optional[str]): Layer name within `dataset_1`, if applicable.
        layer_2 (Optional[str]): Layer name within `dataset_2`, if applicable.

    Returns:
        tuple[int, int]: Record counts for dataset_1 and dataset_2.

    Raises:
        ValueError: a dataset is an SDE connection file, which isn't supported yet.
    """
    for dataset in (dataset_1, dataset_2):
        if str(dataset).lower().endswith(".sde"):
            raise ValueError(f"Record counts aren't supported for SDE yet: {dataset}")

    _ds_1, lyr_1 = open_layer(dataset_1, layer_1)
    _ds_2, lyr_2 = open_layer(dataset_2, layer_2)

    return lyr_1.GetFeatureCount(), lyr_2.GetFeatureCount()
