"""Bead hjtln.7: the sentence the delete tools append for lost Journal rows."""
import pytest

from tools._journal_residue import unwritten_note


@pytest.mark.parametrize("result", [
    None,  # an older backend's body-free 204
    [],
    {},
    {"journalRowsUnwritten": 0},
    {"journalRowsUnwritten": True},
    {"journalRowsUnwritten": "1"},
])
def test_nothing_to_report(result):
    assert unwritten_note(result) == ""


def test_one_row():
    assert unwritten_note({"journalRowsUnwritten": 1}) == (
        " The Journal row recording this could not be written; "
        "the change landed, so do not retry it."
    )


def test_several_rows():
    assert unwritten_note({"journalRowsUnwritten": 3}) == (
        " 3 Journal rows recording this could not be written; "
        "the change landed, so do not retry it."
    )
