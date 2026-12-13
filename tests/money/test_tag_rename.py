"""A tag renamed in the text of every ledger entry carrying it (ISSUE-1294).

The ledgers are invented; each test writes a real file and the rename
bean-checks it.
"""

from __future__ import annotations

from istota.money.core.tag_rename import rename_tag_in_ledgers, rename_tag_in_text

OPENS = "2020-01-01 open Assets:Cash\n2020-01-01 open Expenses:Tools\n"


def entry(header_tags="#business", extra="", meta='  id: "e-1"\n'):
    return (
        f'2026-11-02 * "Tool Shop" "Tools #business" {header_tags}\n'
        f"{meta}{extra}"
        "  Expenses:Tools  10.00 USD ; paid for #business\n"
        "  Assets:Cash\n"
    )


class TestRenameTagInText:
    def test_the_tag_and_only_the_tag(self):
        text, count = rename_tag_in_text(entry("#business #business-trip"), "business", "studio")
        assert count == 1
        assert '"Tools #business"' in text
        assert "; paid for #business" in text
        assert "#studio #business-trip" in text

    def test_an_indented_tag_line_and_a_pushtag(self):
        text = (
            "pushtag #business\n"
            + entry("", extra="  #business ^invoice-1\n")
            + "poptag #business\n"
        )
        renamed, count = rename_tag_in_text(text, "business", "studio")
        assert count == 3
        assert renamed.startswith("pushtag #studio\n")
        assert "  #studio ^invoice-1\n" in renamed
        assert renamed.endswith("poptag #studio\n")

    def test_undated_lines_are_left_alone(self):
        text = 'option "title" "#business"\n* #business heading\n#business note\n'
        assert rename_tag_in_text(text, "business", "studio") == (text, 0)


class TestRenameTagInLedgers:
    def test_an_edited_entry_keeps_its_stamp_and_the_rest(self, tmp_path):
        path = tmp_path / "studio.beancount"
        path.write_text(OPENS + entry(extra='  edited: "2026-12-12"\n'))

        result = rename_tag_in_ledgers([{"name": "studio", "path": path}], "business", "studio")

        assert result == {"in_place": 1, "left": []}
        assert path.read_text() == (
            OPENS + entry(extra='  edited: "2026-12-12"\n').replace(
                '" #business\n', '" #studio\n',
            )
        )

    def test_entries_under_a_pushtag_count_once_each(self, tmp_path):
        path = tmp_path / "studio.beancount"
        path.write_text(
            OPENS + "pushtag #business\n" + entry("") + entry("", meta='  id: "e-2"\n')
            + "poptag #business\n"
        )
        result = rename_tag_in_ledgers([{"name": "studio", "path": path}], "business", "studio")
        assert result == {"in_place": 2, "left": []}

    def test_a_ledger_with_errors_is_left_and_named(self, tmp_path):
        path = tmp_path / "studio.beancount"
        broken = OPENS + entry(meta="") + '2026-11-03 * "x"\n  Expenses:Nowhere  1 USD\n  Assets:Cash\n'
        path.write_text(broken)
        result = rename_tag_in_ledgers([{"name": "studio", "path": path}], "business", "studio")
        assert result == {
            "in_place": 0,
            "left": [{"ledger": "studio", "entry": "studio.beancount:3", "reason": "invalid"}],
        }
        assert path.read_text() == broken

    def test_a_ledger_that_raises_is_restored_and_the_next_still_goes(
        self, tmp_path, monkeypatch,
    ):
        from istota.money.core import tag_rename

        first = tmp_path / "a" / "first.beancount"
        second = tmp_path / "b" / "second.beancount"
        for path in (first, second):
            path.parent.mkdir()
            path.write_text(OPENS + entry())
        before = first.read_text()
        real = tag_rename._atomic_write

        def write(path, text):
            if path == first:
                raise OSError(5, "Input/output error")
            real(path, text)

        monkeypatch.setattr(tag_rename, "_atomic_write", write)
        result = rename_tag_in_ledgers(
            [{"name": "first", "path": first}, {"name": "second", "path": second}],
            "business", "studio",
        )

        assert result == {
            "in_place": 1, "left": [{"ledger": "first", "entry": "", "reason": "error"}],
        }
        assert first.read_text() == before
        assert '" #studio\n' in second.read_text()

    def test_a_ledger_without_the_tag_is_not_written(self, tmp_path):
        path = tmp_path / "household.beancount"
        path.write_text(OPENS + entry("#home"))
        before = path.stat().st_mtime_ns
        result = rename_tag_in_ledgers([{"name": "household", "path": path}], "business", "studio")
        assert result == {"in_place": 0, "left": []}
        assert path.stat().st_mtime_ns == before
        assert not (tmp_path / "backups").exists()
