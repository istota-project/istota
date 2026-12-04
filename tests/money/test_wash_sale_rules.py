"""The wash-sale rules the report applies, each against its primary source.

#1051  the sold lot's own purchase is not its replacement (26 U.S.C. §1091(a), (d);
       Rev. Rul. 56-602 for part of a single lot)
#1052  the 61-day period includes the day of the sale (§1091(a); 26 CFR 1.1091-1(a))
#1053  a transfer between the user's own accounts is not an acquisition
       (26 CFR 1.1091-1(f); 26 CFR 1.6045-1(d)(6)(iii)(B))
#1054  only the loss on as many shares as were bought back is disallowed, matched in
       order, each bought share used once (26 CFR 1.1091-1(b)-(e), (h) Example 2;
       Pub. 550 (2025), chapter 4, "More or less stock bought than sold")

Every case goes through a real ledger and the pinned bean-query, since the lot
and transfer facts these rules need come from the query, not from the caller.
"""

import pytest

from istota.money.core.ledger import run_bean_check, wash_sales

HEADER = """\
option "operating_currency" "USD"
2025-01-01 open Assets:A:Cash USD
2025-01-01 open Assets:A:Stock
2025-01-01 open Assets:B:Stock
2025-01-01 open Assets:C:Stock
2025-01-01 open Income:CapitalGains USD
2025-01-01 open Income:Dividends USD
"""


def _report(tmp_path, body, year=2026):
    ledger = tmp_path / "main.beancount"
    ledger.write_text(HEADER + body)
    ok, errors = run_bean_check(ledger)
    assert ok, errors
    result = wash_sales(ledger, year)
    assert result["status"] == "ok", result
    return result


def _buy(day, units, cost, account="Assets:A:Stock"):
    return f"""
{day} * "Buy ACME"
  {account}   {units} ACME {{{cost} USD}}
  Assets:A:Cash  {-units * cost:.2f} USD
"""


def _sell(day, units, cost, price, account="Assets:A:Stock"):
    return f"""
{day} * "Sell ACME"
  {account}  -{units} ACME {{{cost} USD}} @ {price} USD
  Assets:A:Cash    {units * price:.2f} USD
  Income:CapitalGains  {units * (cost - price):.2f} USD
"""


def _move(day, units, cost, source, target):
    return f"""
{day} * "Move ACME"
  {source}  -{units} ACME {{{cost} USD}}
  {target}   {units} ACME {{{cost} USD}}
"""


class TestTheSoldLotIsNotItsOwnReplacement:
    """#1051. No primary source states this case by example; the conclusion rests
    on §1091(a) and (d): shares that are themselves sold cannot carry the
    disallowed loss as basis, so they are not "the stock ... the acquisition of
    which resulted in the nondeductibility of the loss"."""

    def test_buying_and_selling_the_same_shares_is_no_wash_sale(self, tmp_path):
        result = _report(tmp_path, _buy("2026-03-01", 10, 100) + _sell("2026-03-20", 10, 100, 70))
        assert result["sales_with_losses"] == 1
        assert result["violations"] == []

    def test_selling_part_of_a_single_lot_is_no_wash_sale(self, tmp_path):
        # Rev. Rul. 56-602: a loss on part of the shares bought in one lot less
        # than 30 days before the sale is not disallowed.
        result = _report(tmp_path, _buy("2026-03-01", 10, 100) + _sell("2026-03-20", 6, 100, 70))
        assert result["violations"] == []

    def test_two_lots_sold_together_do_not_replace_each_other(self, tmp_path):
        body = (
            _buy("2026-01-02", 10, 100) + _buy("2026-03-01", 10, 90)
            + """
2026-03-20 * "Sell all ACME"
  Assets:A:Stock  -10 ACME {100 USD} @ 70 USD
  Assets:A:Stock  -10 ACME {90 USD} @ 70 USD
  Assets:A:Cash    1400.00 USD
  Income:CapitalGains  500.00 USD
"""
        )
        assert _report(tmp_path, body)["violations"] == []

    def test_a_lot_moved_between_accounts_is_still_the_sold_lot(self, tmp_path):
        body = (
            _buy("2026-03-01", 10, 100)
            + _move("2026-03-05", 10, 100, "Assets:A:Stock", "Assets:B:Stock")
            + _sell("2026-03-20", 10, 100, 70, account="Assets:B:Stock")
        )
        assert _report(tmp_path, body)["violations"] == []

    def test_another_lot_bought_in_the_window_is_a_replacement(self, tmp_path):
        # 26 CFR 1.1091-1(h) Example 2: the December lots replace the September lot.
        body = _buy("2026-01-02", 10, 100) + _buy("2026-03-01", 10, 90) + _sell("2026-03-20", 10, 100, 70)
        result = _report(tmp_path, body)
        assert len(result["violations"]) == 1
        assert result["violations"][0]["triggering_purchases"][0]["date"] == "2026-03-01"


class TestTheSaleDayIsInThePeriod:
    """#1052. §1091(a): from 30 days before the date of the sale to 30 days after."""

    def test_a_same_day_repurchase_is_a_wash_sale(self, tmp_path):
        body = _buy("2026-01-02", 10, 100) + _sell("2026-03-20", 10, 100, 70) + _buy("2026-03-20", 10, 72)
        result = _report(tmp_path, body)
        assert len(result["violations"]) == 1
        assert result["violations"][0]["triggering_purchases"][0]["days_from_sale"] == 0

    def test_the_window_ends_thirty_days_out(self, tmp_path):
        body = (
            _buy("2026-01-02", 10, 100) + _sell("2026-03-20", 10, 100, 70)
            + _buy("2026-04-19", 1, 72) + _buy("2026-04-20", 1, 72)
        )
        result = _report(tmp_path, body)
        assert [p["date"] for p in result["violations"][0]["triggering_purchases"]] == ["2026-04-19"]


class TestATransferIsNotAPurchase:
    """#1053. 26 CFR 1.1091-1(f): acquired "by purchase or by an exchange upon
    which the entire amount of gain or loss was recognized"."""

    def test_moving_shares_between_accounts_is_no_wash_sale(self, tmp_path):
        body = (
            _buy("2026-01-02", 10, 100) + _buy("2026-01-02", 5, 100, account="Assets:B:Stock")
            + _sell("2026-03-20", 10, 100, 70)
            + _move("2026-03-25", 5, 100, "Assets:B:Stock", "Assets:C:Stock")
        )
        assert _report(tmp_path, body)["violations"] == []

    def test_a_reinvested_dividend_is_a_purchase(self, tmp_path):
        # Pub. 550 (2025), chapter 4: buying substantially identical stock.
        body = _buy("2026-01-02", 10, 100) + _sell("2026-03-20", 10, 100, 70) + """
2026-03-25 * "Dividend reinvested"
  Assets:A:Stock   1 ACME {72 USD}
  Income:Dividends  -72.00 USD
"""
        result = _report(tmp_path, body)
        assert len(result["violations"]) == 1


class TestOnlyTheMatchedSharesLoseTheirLoss:
    """#1054. 26 CFR 1.1091-1(c)-(e) and (h) Example 2."""

    def test_one_share_bought_back_disallows_one_shares_loss(self, tmp_path):
        body = _buy("2026-01-02", 10, 100) + _sell("2026-03-20", 10, 100, 70) + _buy("2026-03-25", 1, 72)
        violation = _report(tmp_path, body)["violations"][0]
        assert violation["loss_amount"] == -300.0
        assert violation["units_disallowed"] == 1
        assert violation["disallowed_loss"] == -30.0
        assert violation["deductible_loss"] == -270.0

    def test_the_regulations_example_two(self, tmp_path):
        # 100 shares bought 2025-09-21 for $5,000; 50 bought 2025-12-21 for $2,750 and
        # 25 bought 2025-12-27 for $1,125; the 100 sold 2026-01-03 for $4,000. The loss
        # on 75 shares ($750) is disallowed, the loss on 25 ($250) is deductible.
        body = (
            _buy("2025-09-21", 100, 50) + _buy("2025-12-21", 50, 55) + _buy("2025-12-27", 25, 45)
            + _sell("2026-01-03", 100, 50, 40)
        )
        violation = _report(tmp_path, body)["violations"][0]
        assert violation["loss_amount"] == -1000.0
        assert violation["units_disallowed"] == 75
        assert violation["disallowed_loss"] == -750.0
        assert violation["deductible_loss"] == -250.0
        assert [(p["date"], p["units_matched"]) for p in violation["triggering_purchases"]] == [
            ("2025-12-21", 50), ("2025-12-27", 25),
        ]

    def test_more_bought_than_sold_matches_the_earliest_purchases(self, tmp_path):
        # 26 CFR 1.1091-1(h) Example 3: the first 100 shares bought replace the 100 sold.
        body = (
            _buy("2026-01-02", 100, 50) + _sell("2026-03-01", 100, 50, 40)
            + "".join(_buy(f"2026-03-{d}", 50, 40) for d in (15, 16, 17, 18))
        )
        violation = _report(tmp_path, body)["violations"][0]
        assert violation["units_disallowed"] == 100
        assert violation["disallowed_loss"] == -1000.0
        assert [(p["date"], p["units_matched"]) for p in violation["triggering_purchases"]] == [
            ("2026-03-15", 50), ("2026-03-16", 50),
        ]

    def test_a_purchase_replaces_only_one_loss(self, tmp_path):
        # 26 CFR 1.1091-1(e): an acquisition used for one loss is disregarded for
        # any other; (b): losses are taken in the order of disposition.
        body = (
            _buy("2026-01-02", 10, 100) + _buy("2026-01-03", 10, 100, account="Assets:B:Stock")
            + _sell("2026-03-20", 10, 100, 70)
            + _sell("2026-03-22", 10, 100, 70, account="Assets:B:Stock")
            + _buy("2026-03-25", 10, 72)
        )
        violations = _report(tmp_path, body)["violations"]
        assert [(v["sale_date"], v["units_disallowed"]) for v in violations] == [("2026-03-20", 10)]

    @pytest.mark.parametrize("year", [2026])
    def test_a_sale_with_no_replacement_reports_nothing(self, tmp_path, year):
        body = _buy("2026-01-02", 10, 100) + _sell("2026-03-20", 10, 100, 70)
        assert _report(tmp_path, body, year)["violations"] == []


EQUITY = "2025-01-01 open Equity:Opening\n"


def _report_with_equity(tmp_path, body, year=2026):
    return _report(tmp_path, EQUITY + body, year)


class TestReviewFindings:
    """Cases a review reproduced against the first version of this fix."""

    def test_a_lot_partly_moved_and_partly_bought_is_still_the_sold_lot(self, tmp_path):
        body = _buy("2026-01-02", 10, 100) + """
2026-03-05 * "Move ACME and top up"
  Assets:A:Stock  -10 ACME {100 USD}
  Assets:B:Stock   12 ACME {100 USD}
  Assets:A:Cash  -200.00 USD
""" + _sell("2026-03-20", 12, 100, 70, account="Assets:B:Stock")
        assert _report(tmp_path, body)["violations"] == []

    def test_lots_sold_the_same_day_in_separate_entries_do_not_replace_each_other(self, tmp_path):
        body = (
            _buy("2026-01-02", 10, 100) + _buy("2026-03-01", 10, 90)
            + _sell("2026-03-20", 10, 100, 70) + _sell("2026-03-20", 10, 90, 70)
        )
        assert _report(tmp_path, body)["violations"] == []

    def test_a_merged_transfer_still_finds_the_real_replacement(self, tmp_path):
        body = _buy("2026-01-02", 10, 100) + _buy("2026-03-01", 10, 100) + """
2026-03-05 * "Move both lots"
  Assets:A:Stock  -10 ACME {100 USD, 2026-01-02}
  Assets:A:Stock  -10 ACME {100 USD, 2026-03-01}
  Assets:B:Stock   20 ACME {100 USD}
""" + _sell("2026-03-20", 10, 100, 70, account="Assets:B:Stock")
        violations = _report(tmp_path, body)["violations"]
        assert [(v["units_disallowed"], v["triggering_purchases"][0]["date"]) for v in violations] == [
            (10, "2026-03-01"),
        ]

    def test_opening_lots_are_not_purchases(self, tmp_path):
        body = _buy("2026-01-02", 10, 100) + """
2026-03-01 * "Opening lots"
  Assets:B:Stock   10 ACME {90 USD}
  Equity:Opening  -900.00 USD
""" + _sell("2026-03-20", 10, 100, 70)
        assert _report_with_equity(tmp_path, body)["violations"] == []

    def test_opening_lots_are_counted(self, tmp_path):
        body = _buy("2026-01-02", 10, 100) + """
2026-03-01 * "Shares moved in from another broker"
  Assets:B:Stock   10 ACME {90 USD, 2025-05-01}
  Equity:Opening  -900.00 USD
""" + _sell("2026-03-20", 10, 100, 70)
        result = _report_with_equity(tmp_path, body)
        assert result["violations"] == []
        assert result["acquisitions_not_purchases"] == 1

    def test_a_purchase_is_dated_by_its_lot(self, tmp_path):
        # Entered at settlement with the trade date in the cost: acquired 03-19,
        # inside the window; brought in from a cash account with a 2025 date,
        # outside it.
        body = _buy("2026-01-02", 10, 100) + _sell("2026-03-20", 10, 100, 70) + """
2026-04-21 * "Buy ACME, settled"
  Assets:A:Stock   1 ACME {72 USD, 2026-04-19}
  Assets:A:Cash  -72.00 USD

2026-03-25 * "Old shares paid in from cash"
  Assets:B:Stock   1 ACME {50 USD, 2025-05-01}
  Assets:A:Cash  -50.00 USD
"""
        violation = _report(tmp_path, body)["violations"][0]
        assert [(p["date"], p["days_from_sale"]) for p in violation["triggering_purchases"]] == [
            ("2026-04-19", 30),
        ]

    def test_a_split_is_not_a_purchase(self, tmp_path):
        body = _buy("2026-01-02", 10, 100) + _buy("2026-01-02", 10, 120, account="Assets:B:Stock") + """
2026-03-01 * "ACME 2:1 split"
  Assets:B:Stock  -10 ACME {120 USD}
  Assets:B:Stock   20 ACME {60 USD}
""" + _sell("2026-03-20", 10, 100, 70)
        assert _report(tmp_path, body)["violations"] == []

    def test_a_transfer_written_with_a_price_is_not_a_sale(self, tmp_path):
        body = _buy("2026-01-02", 10, 100) + """
2026-03-20 * "Move ACME, noting its value"
  Assets:A:Stock  -10 ACME {100 USD} @ 70 USD
  Assets:B:Stock   10 ACME {100 USD}
"""
        result = _report(tmp_path, body)
        assert result["sales_with_losses"] == 0
        assert result["violations"] == []

    def test_an_earlier_chain_of_sales_uses_up_the_purchases(self, tmp_path):
        # S0 takes P1 and S1 takes P2 (1.1091-1(b), (e)), so S2 has no replacement.
        body = (
            _buy("2025-01-02", 30, 100)
            + _sell("2025-10-20", 10, 100, 70) + _buy("2025-11-05", 10, 75)
            + _sell("2025-11-10", 10, 100, 70) + _buy("2025-12-05", 10, 75)
            + _sell("2026-01-03", 10, 100, 70)
        )
        assert _report(tmp_path, body)["violations"] == []

    def test_fractional_units_are_reported_as_written(self, tmp_path):
        body = (
            _buy("2026-01-02", 0.3, 100) + _sell("2026-03-20", 0.3, 100, 70)
            + _buy("2026-03-25", 0.1, 72) + _buy("2026-03-26", 0.2, 72)
        )
        violation = _report(tmp_path, body)["violations"][0]
        assert [p["units_matched"] for p in violation["triggering_purchases"]] == [0.1, 0.2]
        assert violation["units_disallowed"] == 0.3
