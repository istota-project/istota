"""A posting is found by its amount as a number, not as text (ISSUE-1036).

The web editor sends bean-query's rendering of the posting (` 10.00 USD`) as
`old_position`, and the ledger text can differ from it: an integer amount, or a
trailing comment. Matching the text refused those edits with "not found".
"""

from __future__ import annotations

from istota.money.core.edit import edit_transaction
from istota.money.core.ledger import run_bean_check


def _ledger(tmp_path, posting: str):
    ledger = tmp_path / "main.beancount"
    ledger.write_text(
        "2024-01-01 open Assets:Bank:Checking\n"
        "2024-01-01 open Expenses:Food\n"
        "2024-01-01 open Expenses:Meals\n\n"
        '2024-02-01 * "Cafe" "Lunch"\n'
        '  id: "t1"\n'
        f"  {posting}\n"
        "  Assets:Bank:Checking\n"
    )
    return ledger


def _postings(ledger):
    block = ledger.read_text().split('id: "t1"\n', 1)[1]
    return [line.strip() for line in block.splitlines() if line.startswith("  ") and ":" in line.split()[0]]


def test_an_integer_amount_is_found_by_the_web_form_rendering(tmp_path):
    ledger = _ledger(tmp_path, "Expenses:Food  10 USD")

    result = edit_transaction(
        ledger, "t1", old_account="Expenses:Food", old_position=" 10.00 USD",
        new_account="Expenses:Meals", new_position=" 10.00 USD",
    )

    assert result["status"] == "ok", result
    assert _postings(ledger)[0] == "Expenses:Meals  10 USD"
    assert run_bean_check(ledger)[0]


def test_a_posting_with_a_trailing_comment_is_found_and_keeps_it(tmp_path):
    ledger = _ledger(tmp_path, "Expenses:Food  12.00 USD ; lunch")

    result = edit_transaction(
        ledger, "t1", old_account="Expenses:Food", old_position=" 12.00 USD",
        new_account="Expenses:Meals", new_position=" 12.00 USD",
    )

    assert result["status"] == "ok", result
    assert _postings(ledger)[0] == "Expenses:Meals  12.00 USD ; lunch"
    assert run_bean_check(ledger)[0]


def test_an_amount_change_keeps_the_trailing_comment(tmp_path):
    ledger = _ledger(tmp_path, "Expenses:Food  12.00 USD ; lunch")

    result = edit_transaction(
        ledger, "t1", old_account="Expenses:Food", old_position=" 12.00 USD",
        new_position="15.00 USD",
    )

    assert result["status"] == "ok", result
    assert _postings(ledger)[0] == "Expenses:Food  15.00 USD ; lunch"
    assert run_bean_check(ledger)[0]


def test_a_different_amount_is_still_not_found(tmp_path):
    ledger = _ledger(tmp_path, "Expenses:Food  10 USD")
    before = ledger.read_text()

    result = edit_transaction(
        ledger, "t1", old_account="Expenses:Food", old_position=" 11.00 USD",
        new_account="Expenses:Meals",
    )

    assert result["status"] == "error"
    assert "not found" in result["error"]
    assert ledger.read_text() == before


def _rendered(ledger, account):
    """The posting's position as bean-query renders it, which is what the web page sends."""
    from istota.money.core.ledger import run_bean_query

    rows = run_bean_query(ledger, f"SELECT account, position WHERE account = '{account}'")
    return rows[0]["position"]


def test_more_places_than_the_display_precision_are_matched_and_kept(tmp_path):
    ledger = tmp_path / "main.beancount"
    ledger.write_text(
        "2024-01-01 open Assets:Bank:Checking\n"
        "2024-01-01 open Expenses:Food\n"
        "2024-01-01 open Expenses:Meals\n\n"
        + "".join(
            f'2024-01-{day:02d} * "Shop" "Other"\n'
            "  Expenses:Food  20.00 USD\n"
            "  Assets:Bank:Checking  -20.00 USD\n\n"
            for day in range(10, 16)
        )
        + '2024-02-01 * "Cafe" "Lunch"\n'
        '  id: "t1"\n'
        "  Expenses:Meals  10.555 USD\n"
        "  Assets:Bank:Checking\n"
    )
    shown = _rendered(ledger, "Expenses:Meals")
    assert shown.strip() != "10.555 USD"

    result = edit_transaction(
        ledger, "t1", old_account="Expenses:Meals", old_position=shown,
        new_account="Expenses:Food", new_position=shown,
    )

    assert result["status"] == "ok", result
    assert _postings(ledger)[0] == "Expenses:Food  10.555 USD"


def test_a_priced_posting_takes_an_account_only_edit(tmp_path):
    ledger = tmp_path / "main.beancount"
    ledger.write_text(
        "2024-01-01 open Assets:Bank:Checking\n"
        "2024-01-01 open Expenses:Food\n"
        "2024-01-01 open Expenses:Meals\n\n"
        '2024-02-01 * "Cafe" "Lunch"\n'
        '  id: "t1"\n'
        "  Expenses:Food  10.00 EUR @ 1.10 USD\n"
        "  Assets:Bank:Checking\n"
    )
    shown = _rendered(ledger, "Expenses:Food")

    result = edit_transaction(
        ledger, "t1", old_account="Expenses:Food", old_position=shown,
        new_account="Expenses:Meals", new_position=shown,
    )

    assert result["status"] == "ok", result
    assert _postings(ledger)[0] == "Expenses:Meals  10.00 EUR @ 1.10 USD"


def test_an_at_sign_in_a_comment_is_not_a_price(tmp_path):
    ledger = _ledger(tmp_path, "Expenses:Food  12.00 USD   ; paid alice@example.com")

    result = edit_transaction(
        ledger, "t1", old_account="Expenses:Food", old_position=" 12.00 USD",
        new_position="15.00 USD",
    )

    assert result["status"] == "ok", result
    assert _postings(ledger)[0] == "Expenses:Food  15.00 USD   ; paid alice@example.com"


def test_a_number_with_a_trailing_point_is_matched(tmp_path):
    ledger = _ledger(tmp_path, "Expenses:Food  10. USD")

    result = edit_transaction(
        ledger, "t1", old_account="Expenses:Food", old_position=" 10.00 USD",
        new_account="Expenses:Meals", new_position=" 10.00 USD",
    )

    assert result["status"] == "ok", result
    assert _postings(ledger)[0] == "Expenses:Meals  10. USD"


def test_the_sign_picks_the_leg(tmp_path):
    ledger = tmp_path / "main.beancount"
    ledger.write_text(
        "2024-01-01 open Expenses:Food\n"
        "2024-01-01 open Expenses:Meals\n\n"
        '2024-02-01 * "Cafe" "Refund"\n'
        '  id: "t1"\n'
        "  Expenses:Food  10 USD\n"
        "  Expenses:Food  -10 USD\n"
    )

    result = edit_transaction(
        ledger, "t1", old_account="Expenses:Food", old_position=" -10.00 USD",
        new_account="Expenses:Meals", new_position=" -10.00 USD",
    )

    assert result["status"] == "ok", result
    assert _postings(ledger) == ["Expenses:Food  10 USD", "Expenses:Meals  -10 USD"]
