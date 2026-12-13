"""Tests for the health OCR pipeline.

The pipeline is multi-stage:
* text extraction (PDF / image) — exercises the dispatch path.
* LLM extraction — mocked via a fake ``_call_brain``.
* Sanity-check warnings — pure function on extracted dicts.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from istota.health import db as health_db
from istota.health import ocr as health_ocr
from istota.health._migrate import ensure_initialised
from istota.health.workspace import synthesize_health_context


@pytest.fixture
def ctx(tmp_path):
    c = synthesize_health_context("alice", tmp_path / "workspace")
    ensure_initialised(c)
    return c


def _seed_pdf_source(ctx) -> int:
    """Panel + dummy .pdf source file (content irrelevant — we mock the parsers)."""
    with health_db.connect(ctx.db_path) as conn:
        pid = health_db.insert_panel(
            conn, drawn_at="2026-05-08", lab_name="Quest",
            source_mime="application/pdf", draft=True,
        )
        panel_dir = ctx.uploads_dir / str(pid)
        panel_dir.mkdir(parents=True, exist_ok=True)
        target = panel_dir / "original.pdf"
        target.write_bytes(b"%PDF-1.4\n")
        rel = str(target.relative_to(ctx.uploads_dir))
        conn.execute("UPDATE panels SET source_file = ? WHERE id = ?", (rel, pid))
        conn.commit()
    return pid


def _seed_image_source(ctx) -> int:
    """Panel + dummy .png source file."""
    with health_db.connect(ctx.db_path) as conn:
        pid = health_db.insert_panel(
            conn, drawn_at="2026-05-08", lab_name="Quest",
            source_mime="image/png", draft=True,
        )
        panel_dir = ctx.uploads_dir / str(pid)
        panel_dir.mkdir(parents=True, exist_ok=True)
        target = panel_dir / "original.png"
        target.write_bytes(b"\x89PNG\r\n\x1a\n")  # PNG magic, not a real image
        rel = str(target.relative_to(ctx.uploads_dir))
        conn.execute("UPDATE panels SET source_file = ? WHERE id = ?", (rel, pid))
        conn.commit()
    return pid


def _seed_panel_with_source(ctx, *, text: str = "") -> int:
    """Create a panel + a fake source file on disk."""
    with health_db.connect(ctx.db_path) as conn:
        pid = health_db.insert_panel(
            conn,
            drawn_at="2026-05-08",
            lab_name="Quest",
            source_mime="text/plain",
            draft=True,
        )
        panel_dir = ctx.uploads_dir / str(pid)
        panel_dir.mkdir(parents=True, exist_ok=True)
        target = panel_dir / "original.txt"
        target.write_text(text)
        rel = str(target.relative_to(ctx.uploads_dir))
        conn.execute(
            "UPDATE panels SET source_file = ? WHERE id = ?", (rel, pid),
        )
        conn.commit()
    return pid


class TestParseLlmJson:
    def test_fenced_json_with_leading_prose(self):
        raw = (
            "Here are the biomarkers I extracted from the lab report:\n\n"
            "```json\n"
            '{"biomarkers": [{"name": "WBC", "value": 6.1, "unit": "10^3/uL"}]}\n'
            "```"
        )
        out = health_ocr._parse_llm_json(raw)
        assert out and out[0]["name"] == "WBC"

    def test_bare_fence_without_lang_tag(self):
        raw = '```\n{"biomarkers": [{"name": "HGB", "value": 14.6, "unit": "g/dL"}]}\n```'
        out = health_ocr._parse_llm_json(raw)
        assert out and out[0]["name"] == "HGB"

    def test_only_the_fence_arm_can_parse_this_one(self):
        """The discriminating case the two above are missing.

        Both of them pass with the fenced-block arm of
        ``llm_json.candidate_json_blocks`` removed entirely, because the
        widest-``{...}`` and widest-``[...]`` fallbacks rescue them — so
        neither can fail for the reason it was written. Found by running
        exactly that as a control while F38 was extracted.

        Here the trailing prose carries a ``[`` and a ``{`` of its own, so
        both fallback arms span past the fence and produce invalid JSON.
        The fence is the only route to a parse.
        """
        raw = (
            "Here are the biomarkers:\n\n"
            "```json\n"
            '{"biomarkers": [{"name": "HGB", "value": 14.6, "unit": "g/dL"}]}\n'
            "```\n\n"
            "Note: the printed range [4.0-11.0] was {illegible} on page 2.\n"
        )
        out = health_ocr._parse_llm_json(raw)
        assert out and out[0]["name"] == "HGB"


    def test_object_with_biomarkers_key(self):
        raw = '{"biomarkers": [{"name": "WBC", "value": 7, "unit": "10^3/uL"}]}'
        out = health_ocr._parse_llm_json(raw)
        assert out == [{"name": "WBC", "value": 7, "unit": "10^3/uL"}]

    def test_bare_array(self):
        raw = '[{"name": "WBC", "value": 7, "unit": "10^3/uL"}]'
        out = health_ocr._parse_llm_json(raw)
        assert out[0]["name"] == "WBC"

    def test_object_in_prose(self):
        raw = (
            'Here is the JSON:\n'
            '{"biomarkers": [{"name": "Hemoglobin", "value": 14, "unit": "g/dL"}]}'
        )
        out = health_ocr._parse_llm_json(raw)
        assert out[0]["name"] == "Hemoglobin"

    def test_garbage_returns_empty(self):
        assert health_ocr._parse_llm_json("not json at all") == []

    def test_an_inner_array_is_not_taken_as_the_whole_payload(self):
        """ISSUE-455. The prose in front carries a ``{`` of its own.

        The widest-``{...}`` span reaches from that brace into the JSON and
        does not parse, and the widest-``[...]`` arm then matches the panel's
        *inner* biomarker array. Taking that through the bare-list branch
        returned the biomarkers with ``drawn_at``, ``lab_name`` and
        ``panel_type`` dropped and nothing said about it. The empty payload
        is the better answer: the extract path turns it into a warning the
        user reads, and a panel silently missing its date is not recoverable
        by anyone downstream.
        """
        raw = (
            "The row {x} was unclear. "
            '{"drawn_at": "2026-05-08", "lab_name": "Acme Labs", '
            '"panel_type": "CBC", '
            '"biomarkers": [{"name": "HGB", "value": 14.6}]}'
        )
        assert health_ocr._parse_llm_response(raw) == {
            "biomarkers": [],
            "drawn_at": None,
            "lab_name": None,
            "panel_type": None,
            "specimen": None,
        }

    def test_specimen_is_read_and_held_to_the_set(self):
        """#599. The model's word is normalised; anything off the list is None."""
        def parsed(specimen):
            raw = json.dumps({
                "drawn_at": "2026-05-08", "specimen": specimen,
                "biomarkers": [{"name": "Urine_pH", "value": 6.0, "unit": ""}],
            })
            return health_ocr._parse_llm_response(raw)["specimen"]

        assert parsed(" Urine ") == "urine"
        assert parsed("plasma") is None
        assert parsed(["urine"]) is None
        assert parsed(None) is None

    def test_a_truncated_object_does_not_come_back_as_its_inner_array(self):
        """The same loss with no prose at all — the model stopped early.

        Worth its own case because the two widest spans *overlap* here
        rather than nest: the object span runs from the first ``{`` to the
        last ``}``, which sits inside the array. A rule that only dropped a
        bracket span nested inside the other would still hand this one back
        as a complete panel.
        """
        raw = (
            '{"drawn_at": "2026-05-08", "lab_name": "Acme Labs", '
            '"biomarkers": [{"name": "HGB", "value": 14.6}]'
        )
        assert health_ocr._parse_llm_response(raw)["biomarkers"] == []

    def test_a_bare_array_in_prose_still_extracts(self):
        """The other side of ISSUE-455's guard, and the reason it is
        positional rather than per-arm.

        Nothing outside the array could have enclosed it, so this is the
        whole answer with a sentence in front of it — the mirror of
        ``test_object_in_prose``, which has always worked. Refusing every
        bracket-scan candidate would have taken this shape with it, and no
        test in the tree would have failed.
        """
        raw = 'Here are the biomarkers:\n[{"name": "WBC", "value": 7}]'
        out = health_ocr._parse_llm_json(raw)
        assert out[0]["name"] == "WBC"

    def test_a_fenced_bare_array_still_extracts(self):
        """A fenced block is whole by arm, prose around it or not."""
        raw = 'The row {x} was unclear:\n```json\n[{"name": "WBC"}]\n```'
        out = health_ocr._parse_llm_json(raw)
        assert out[0]["name"] == "WBC"


class TestSanityCheck:
    def test_obviously_wrong_value_warns(self):
        refs_by_name = {
            "WBC": {"ref_range_low": 4.0, "ref_range_high": 11.0},
        }
        # 200 is far above 11 × 10 → warning.
        warnings = health_ocr._sanity_check(
            [{"name": "WBC", "value": 200, "unit": "10^3/uL"}],
            refs_by_name,
        )
        assert warnings and "WBC" in warnings[0]

    def test_in_range_no_warning(self):
        refs_by_name = {
            "WBC": {"ref_range_low": 4.0, "ref_range_high": 11.0},
        }
        assert health_ocr._sanity_check(
            [{"name": "WBC", "value": 7.5, "unit": "10^3/uL"}],
            refs_by_name,
        ) == []

    def test_unknown_biomarker_no_warning(self):
        # Unknown names don't trip the sanity check — the user owns the call.
        assert health_ocr._sanity_check(
            [{"name": "MyUnusualMarker", "value": 1000, "unit": "x"}],
            {},
        ) == []


class TestExtractFromPanel:
    def test_no_source_file_returns_empty_with_warning(self, ctx):
        # Panel exists but has no source_file column set.
        with health_db.connect(ctx.db_path) as conn:
            pid = health_db.insert_panel(
                conn, drawn_at="2026-05-08", draft=True,
            )
            conn.commit()
            panel = health_db.get_panel(conn, pid)
        result = health_ocr.extract_from_panel(ctx, panel)
        assert result["biomarkers"] == []
        assert any("manually" in w.lower() for w in result["warnings"])

    def test_extraction_text_mode_with_pdf(self, ctx):
        # Text-native PDF path: pdftotext returns enough chars to keep us in
        # text mode, the brain returns parseable JSON.
        pid = _seed_pdf_source(ctx)
        with health_db.connect(ctx.db_path) as conn:
            panel = health_db.get_panel(conn, pid)

        fake_response = (
            '{"biomarkers": ['
            '{"name": "Hemoglobin", "value": 14.8, "unit": "g/dL", '
            '"ref_range_low": 13.5, "ref_range_high": 17.5}, '
            '{"name": "WBC", "value": 7.2, "unit": "10^3/uL"}'
            ']}'
        )

        with patch.object(
            health_ocr, "_pdftotext",
            return_value="Hemoglobin 14.8 g/dL\nWBC 7.2 10^3/uL\n" * 20,
        ), patch.object(health_ocr, "_call_brain", return_value=fake_response):
            result = health_ocr.extract_from_panel(ctx, panel)

        assert result["mode"] == "text"
        names = {b["name"] for b in result["biomarkers"]}
        assert names == {"Hemoglobin", "WBC"}
        with health_db.connect(ctx.db_path) as conn:
            panel = health_db.get_panel(conn, pid)
        assert (panel.ocr_text or "").startswith("Hemoglobin")

    def test_extraction_vision_mode_for_image(self, ctx):
        # Image source: pdftotext is bypassed; we go straight to vision mode,
        # naming the document as the one path Read may touch (ISSUE-395).
        pid = _seed_image_source(ctx)
        with health_db.connect(ctx.db_path) as conn:
            panel = health_db.get_panel(conn, pid)

        fake_response = (
            '{"biomarkers": [{"name": "HGB", "value": 14.6, "unit": "g/dL"}]}'
        )
        captured: dict = {}

        def _fake_brain(prompt, config, *, read_path=None, user_id=""):
            captured["read_path"] = read_path
            captured["bytes"] = read_path.read_bytes()
            captured["prompt"] = prompt
            return fake_response

        with patch.object(health_ocr, "_call_brain", side_effect=_fake_brain):
            result = health_ocr.extract_from_panel(ctx, panel)

        assert result["mode"] == "vision"
        # A daemon-side copy of the source, never the workspace path (ISSUE-781).
        assert captured["bytes"] == (ctx.uploads_dir / panel.source_file).read_bytes()
        assert not captured["read_path"].is_relative_to(ctx.workspace_root)
        # Vision prompt references the source path so the brain knows what
        # to Read.
        assert "Read the lab report" in captured["prompt"]
        assert result["biomarkers"][0]["name"] == "HGB"

    def test_extraction_when_brain_unavailable(self, ctx):
        pid = _seed_pdf_source(ctx)
        with health_db.connect(ctx.db_path) as conn:
            panel = health_db.get_panel(conn, pid)
        with patch.object(
            health_ocr, "_pdftotext", return_value="some lab text " * 50,
        ), patch.object(health_ocr, "_call_brain", return_value=None):
            result = health_ocr.extract_from_panel(ctx, panel)
        assert result["biomarkers"] == []
        assert any("LLM" in w for w in result["warnings"])
        assert "lab text" in result["raw_text"]


def _text_pdf(path, line: str, lines: int = 12) -> None:
    """Write a minimal one-page text-native PDF holding `line` repeated.

    Built by hand so the test needs no PDF library: one Helvetica content
    stream, with the xref offsets computed rather than hardcoded.
    """
    ops = "BT /F1 10 Tf 14 TL 40 760 Td " + " ".join(
        f"({line}) Tj T*" for _ in range(lines)
    ) + " ET"
    objs = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        "/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Length {len(ops)} >>\nstream\n{ops}\nendstream",
    ]
    out = b"%PDF-1.4\n"
    offsets = []
    for i, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{body}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref}\n%%EOF\n"
    ).encode()
    path.write_bytes(out)


class TestPdfTextExtraction:
    """#696: the image had no poppler-utils, and the pypdf fallback had no
    dependency behind it, so every PDF silently went to vision mode."""

    def test_a_missing_pdftotext_is_logged(self, tmp_path, monkeypatch, caplog):
        from istota.health import encounter_ocr, immunization_ocr
        from istota.lib import pdf_text

        pdf = tmp_path / "report.pdf"
        _text_pdf(pdf, "Hemoglobin 14.8 g/dL")
        monkeypatch.setattr(pdf_text.shutil, "which", lambda name: None)
        for mod in (health_ocr, encounter_ocr, immunization_ocr):
            caplog.clear()
            with caplog.at_level("WARNING", logger=mod.__name__):
                assert mod._pdftotext(pdf) is None
            assert "health_pdftotext_missing" in caplog.text, mod.__name__
            assert "poppler-utils" in caplog.text, mod.__name__

    @pytest.mark.skipif(
        __import__("shutil").which("pdftotext") is None,
        reason="poppler-utils not installed",
    )
    def test_a_text_native_pdf_goes_through_text_mode(self, ctx):
        """The real binary on a real PDF, through the route the upload uses."""
        pid = _seed_pdf_source(ctx)
        with health_db.connect(ctx.db_path) as conn:
            panel = health_db.get_panel(conn, pid)
        _text_pdf(ctx.uploads_dir / panel.source_file, "Hemoglobin 14.8 g/dL WBC 7.2")

        fake_response = (
            '{"biomarkers": [{"name": "Hemoglobin", "value": 14.8, "unit": "g/dL"}]}'
        )
        with patch.object(health_ocr, "_call_brain", return_value=fake_response) as brain:
            result = health_ocr.extract_from_panel(ctx, panel)

        assert result["mode"] == "text"
        prompt = brain.call_args.args[0]
        assert "Hemoglobin 14.8 g/dL WBC 7.2" in prompt
