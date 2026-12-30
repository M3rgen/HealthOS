"""The drill names the error lines of `healthos verify` that carry a raw row's id."""

import pytest

from scripts.recovery_limits import VerifyErrors

RAW_ID = "00000000-0000-4000-8000-0000000000a1"


@pytest.mark.parametrize(
    ("line", "name"),
    [
        (f"current version of raw row {RAW_ID} repeats the previous payload", "repeated version"),
        (f"version 3 of raw row {RAW_ID} repeats the previous payload", "repeated version"),
        (
            f"raw row {RAW_ID} has an identity-merged event but no supersession link ",
            "supersession link",
        ),
        (f"supersession of raw row {RAW_ID} does not match its rows", "supersession link"),
        (
            f"version numbers not contiguous for raw row {RAW_ID}: 2 history row(s) numbered 1..3",
            "version numbers not contiguous",
        ),
    ],
)
def test_a_line_that_names_a_raw_row_by_its_uuid_is_counted_under_its_name(line, name):
    errors = VerifyErrors()
    errors.add(line.encode() + b"\n")
    assert errors.names == {name: 1}
    assert errors.unknown == 0


def test_a_line_with_another_id_in_the_place_of_the_uuid_stays_unnamed():
    errors = VerifyErrors()
    errors.add(b"version 3 of raw row 17 repeats the previous payload\n")
    assert errors.unknown == 1
    assert not errors.names
