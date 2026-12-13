"""The account suggestion read off a statement's filename."""

import pytest

from istota.money.core.conversion import hints


@pytest.mark.parametrize(
    ("filename", "hint"),
    [
        ("Example5309_Activity_20261213.csv", "Example …5309"),
        ("example_card_4821_statement.pdf", "Example …4821"),
        ("Statement-x4821-2026-11.csv", "…4821"),
        ("transactions 11.30.2026.csv", ""),
        ("statement_2026-11.csv", ""),
        ("export_20261213.csv", ""),
        ("", ""),
    ],
)
def test_from_filename(filename, hint):
    assert hints.from_filename(filename) == hint


def test_an_existing_account_is_matched_by_its_last_four():
    known = ["Other Bank …1111", "Example Card 5309"]
    assert hints.from_filename("Example5309_Activity.csv", known) == "Example Card 5309"


def test_the_existing_account_naming_the_institution_first():
    known = ["Other …5309", "Example Card 5309"]
    assert hints.account_hint("Example", "5309", known) == "Example Card 5309"
