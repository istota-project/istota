"""The quoted history of a mail (`reading/quotes.py`)."""

import time

import pytest

from istota.reading.quotes import new_text, split_new_text

OLD = "Zorg, when did we last meet them?"


class TestAttributionLines:
    """What is above the cut authorizes sends, so a wrong cut matters both ways."""

    @pytest.mark.parametrize("attribution", [
        "W dniu 5.01.2026 o 12:00, Jan Morgen pisze:",
        "W dniu pon., 5 sty 2026 o 12:00 Jan Morgen <jan@example.com> napisał(a):",
        "W dniu poniedziałek Hanna <hanna@example.com> napisała:",
        "pon., 5 sty 2026 o 12:00 Jan Morgen <jan@example.com> napisał(a):",
        "El lun, 5 ene 2026 a las 12:00, Carmen Sol (<carmen@example.com>) escribió:",
        "EL 5/1/26 A LAS 12:00, CARMEN SOL ESCRIBIÓ:",
        "Il giorno lun 5 gen 2026 alle ore 12:00 Gina Lollo <gina@example.com> ha scritto:",
        "Il 05/01/2026 12:00, Gina Lollo ha scritto: ",
        # Wrapped, the evidence on either line.
        "W dniu 5.01.2026 r.\nJan Morgen pisze:",
        "W dniu poniedziałek, Jan Morgen\n<jan@example.com>\nnapisał(a):",
        "pon., 5 sty 2026 o 12:00 Jan Morgen\n<jan@example.com> napisał(a):",
        "2026-01-05 12:00 Jan Morgen\nnapisał:",
        "El lun, 5 ene 2026 a las 12:00 p. m.\nCarmen Sol escribió:",
        "Il lunedì, Gina Lollo\n<gina@example.com> ha scritto:",
    ])
    def test_the_history_below_one_is_cut(self, attribution):
        body = f"Ok.\n\n{attribution}\n{OLD}"
        assert new_text(body) == "Ok.\n"
        assert split_new_text(body) == ("Ok.", f"{attribution}\n{OLD}")

    @pytest.mark.parametrize("body", [
        "Il medico ha scritto:", "El profesor escribió:", "Mama napisała:", "W dniu ślubu Jan pisze:",
        # No line above is where one of these began.
        "Il 5 maggio siamo usciti.\nPoi Gina ha scritto:",
        "El lunes 5 fuimos al puerto.\nCarmen escribió:",
        "El 5 de enero\nEl profesor escribió:",
        "Spotkanie jest 5 maja\nMama napisała:", "12 osób przyszło, a\nMama napisała:",
        # Another language's first line.
        "On 5 May we met\nGina ha scritto:", "Il 5 maggio\nCarmen escribió:",
        "> Il 5 maggio\nGina ha scritto:",
    ])
    def test_an_ordinary_sentence_cuts_nothing(self, body):
        body = f"{body}\n{OLD}"
        assert split_new_text(body) == (body, "")

    def test_one_inside_a_quote_does_not_end_the_answers(self):
        body = "> pon., 5 sty 2026 Jan napisał(a):\n> Kiedy?\nJutro."
        assert new_text(body) == "Jutro."

    @pytest.mark.parametrize("line", [
        "Am " + "schrieb " * 100_000, "a" + " " * 800_000 + "x:", "W dniu " + "napisał (a) " * 60_000 + ":",
        "El 5\n" * 100_000, "-" * 800_000, "_" * 800_000 + "x",
    ], ids=lambda line: line[:8])
    def test_a_long_line_is_linear(self, line):
        started = time.monotonic()
        split_new_text(line)
        assert time.monotonic() - started < 4
