import pytest

from easycat.bundles.bundle import checkpoint_id


def test_a_checkpoint_id_names_a_record_by_its_sequence() -> None:
    assert checkpoint_id(87) == "cp_87"

    with pytest.raises(ValueError, match="non-negative"):
        checkpoint_id(-1)
