import pytest

from dcpgis.validate.record_counts import get_record_count_comparison


def test_get_record_count_comparison_refuses_sde(temp_shp_nonzipped):
    with pytest.raises(ValueError, match="aren't supported for SDE yet"):
        get_record_count_comparison(dataset_1="connections/reader.sde", dataset_2=temp_shp_nonzipped)


def test_get_record_count_comparison_gdb(temp_gdb_nonzipped):
    dataset_1, dataset_2 = get_record_count_comparison(
        dataset_1=temp_gdb_nonzipped,
        dataset_2=temp_gdb_nonzipped,
        layer_1="nyzd_one_row",
        layer_2="nyzd_one_row",
    )

    assert dataset_1 == 1
    assert dataset_2 == 1


def test_get_record_count_comparison_shp(temp_shp_nonzipped):
    dataset_1, dataset_2 = get_record_count_comparison(
        dataset_1=temp_shp_nonzipped,
        dataset_2=temp_shp_nonzipped,
    )

    assert dataset_1 == 1
    assert dataset_2 == 1
