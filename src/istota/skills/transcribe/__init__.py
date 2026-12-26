"""OCR transcription using Tesseract.

Provides a CLI for extracting text from images:
    python -m istota.skills.transcribe ocr /path/to/image.png
    python -m istota.skills.transcribe ocr /path/to/image.png --preprocess

The OCR itself runs in the confined decode child, as it does for an attachment
(`out_of_process`).
"""

import argparse

from istota.sandbox.host_paths import stage_resolved
from istota.skills._cli import parse_and_resolve, run_skill_cli
from istota.skills._hostpath import READ, host_path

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
    try:
        with stage_resolved(args.image_path) as source:
            return ocr_image_out_of_process(str(source), preprocess=args.preprocess)
    except OSError:
        return {"status": "error", "error": "Image file not found or unsafe"}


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
