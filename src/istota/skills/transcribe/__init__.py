"""OCR transcription using Tesseract.

Provides a CLI for extracting text from images:
    python -m istota.skills.transcribe ocr /path/to/image.png
    python -m istota.skills.transcribe ocr /path/to/image.png --preprocess
    python -m istota.skills.transcribe ocr /path/to/image.png --lang TAG,TAG

The OCR itself runs in the confined decode child, as it does for an attachment
(`out_of_process`).
"""

import argparse
import os
from pathlib import Path

from istota.i18n import document_languages
from istota.sandbox.host_paths import stage_resolved
from istota.skills._cli import parse_and_resolve, run_skill_cli
from istota.skills._hostpath import READ, host_path
from istota.skills._turn_access import calling_task_id, calling_turn_passes

from .out_of_process import ocr_image_out_of_process

__all__ = [
    "cmd_ocr",
    "build_parser",
    "main",
]


def cmd_ocr(args) -> dict:
    """Run Tesseract OCR on an image file.

    A thin adapter over `ocr_image_out_of_process`, on a private copy of a file
    the task could still change.
    """
    config = _load_config()
    user_id = os.environ.get("ISTOTA_USER_ID", "")
    requested = None
    if args.lang is not None:
        try:
            requested = document_languages.parse_requested(args.lang)
        except ValueError as exc:
            return {"status": "error", "error": str(exc)}
    chosen = document_languages.resolve(config, user_id, requested)
    try:
        with stage_resolved(args.image_path) as source:
            result = ocr_image_out_of_process(
                str(source), preprocess=args.preprocess, languages=chosen.codes, config=config,
            )
    except OSError:
        return {"status": "error", "error": "Image file not found or unsafe"}
    if result["status"] != "ok":
        return result
    # The user's own choice is not told on a turn somebody else wrote, such as a
    # stranger's mail, which runs as that user.
    if requested is not None or calling_task_id() is None or calling_turn_passes(user_id, config=config):
        result["languages"] = list(chosen.languages)
        if chosen.missing:
            result["languages_not_installed"] = list(chosen.missing)
    return result


def _load_config():
    """The daemon's config, or None, with which the decode is still confined."""
    from istota.config import load_config

    path = os.environ.get("ISTOTA_CONFIG_PATH", "")
    try:
        return load_config(Path(path) if path else None)
    except Exception:  # noqa: BLE001 - `decode_worker.must_confine` reads it again and logs why
        return None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m istota.skills.transcribe",
        description="OCR transcription skill",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # ocr command
    ocr_parser = sub.add_parser("ocr", help="Extract text from image using OCR")
    host_path(ocr_parser, "image_path", mode=READ, help="Path to image file")
    ocr_parser.add_argument(
        "--preprocess",
        action="store_true",
        help="Apply preprocessing (grayscale + contrast) for better results",
    )
    ocr_parser.add_argument(
        "--lang",
        metavar="TAG[,TAG]",
        help=(
            "Languages of the text, the main one first, in place of the user's document "
            f"languages (at most {document_languages.MAX_LANGUAGES}; English is added)"
        ),
    )

    return parser


def main(argv=None):
    parser = build_parser()
    args = parse_and_resolve(parser, argv)

    commands = {
        "ocr": cmd_ocr,
    }

    run_skill_cli(commands, args)


if __name__ == "__main__":
    main()
