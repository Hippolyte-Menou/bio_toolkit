"""Worker entry point: one pdf-inspector conversion, then exit.

Run as `python -m bio_toolkit.pdf._pdfi_worker <input_pdf> <result_json>` so a caller
can bound it with a timeout and kill it. pdf-inspector is a Rust extension called
in-process: the conversion is one blocking call that cannot be interrupted from
Python, so a killable child process is the only way to bound a pathological PDF.

A subprocess is used rather than multiprocessing: `spawn` re-imports the parent's
__main__, which recursively re-runs any caller that lacks a main guard.

The result (``{"pdf_type", "markdown"}``) is written as JSON to *result_json* rather
than to stdout, so a partially-written result is never mistaken for a complete one.
"""
import json
import sys
from pathlib import Path

from bio_toolkit.pdf.pdf_to_md import _inspector_convert


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2:
        print("usage: python -m bio_toolkit.pdf._pdfi_worker <input_pdf> <result_json>",
              file=sys.stderr)
        return 2
    result = _inspector_convert(args[0])
    Path(args[1]).write_text(json.dumps(result), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
