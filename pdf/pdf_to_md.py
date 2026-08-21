"""
pdf_to_md.py -- Convert PDFs to markdown.

Default engine: pdf-inspector (fast, rule-based Rust, no OCR).
Quality override: Marker (ML-based, better tables/layout, ~54s/page on CPU).

Converts scientific PDFs from an input directory into clean markdown files in
an output directory, preserving subfolder structure. Adds YAML frontmatter with
source metadata and an optional topic tag.

Ported from the vault's ``pdf-conversion/pdf_to_md.py``. The original hard-coded
the vault's ``_assets/pdfs`` / ``_assets/pdfs-md`` layout; here the input and
output roots are explicit arguments so the converter is reusable.

The converters (pdf-inspector, Marker) are imported lazily inside the conversion
functions so this module imports cleanly without them installed. Install the fast
engine with ``python -m pip install pdf-inspector`` (PyPI ships prebuilt wheels,
so no Rust toolchain is needed).

Images are NOT written by default: the old opendataloader runs filled the corpus
with a ``<stem>_images/`` folder beside almost every note. Pass ``--images`` to
write them (Marker only — pdf-inspector extracts text and never images).

Usage:
    python -m bio_toolkit.pdf.pdf_to_md <path> --pdfs-dir IN --output-dir OUT
    python -m bio_toolkit.pdf.pdf_to_md <path> ... --marker          # high-quality (Marker ML)
    python -m bio_toolkit.pdf.pdf_to_md <path> ... --topic X         # tag output
    python -m bio_toolkit.pdf.pdf_to_md <path> ... --force           # reconvert existing
    python -m bio_toolkit.pdf.pdf_to_md <path> ... --images           # write images (Marker)
"""

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path
from unicodedata import category as unicode_category

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


def _safe_copy(pdf_path: Path, tmp_dir: str) -> Path | None:
    """If the filename contains non-ASCII dash/hyphen lookalikes, copy the PDF
    to *tmp_dir* with a sanitized name and return the new path.
    Returns None when no sanitization is needed (caller uses original path).

    Handles: U+2010 HYPHEN, U+2011 NON-BREAKING HYPHEN, U+2012 FIGURE DASH,
    U+2013 EN DASH, U+2014 EM DASH, U+2015 HORIZONTAL BAR, U+FE58 SMALL EM DASH,
    U+FF0D FULLWIDTH HYPHEN-MINUS, and any other Unicode Pd (Dash_Punctuation).
    """
    name = pdf_path.name
    safe = "".join(
        "-" if (ch != "-" and unicode_category(ch) == "Pd") else ch
        for ch in name
    )
    if safe == name:
        return None
    logger.info("Sanitized filename: %s -> %s", name, safe)
    dest = Path(tmp_dir) / safe
    shutil.copy2(str(pdf_path), str(dest))
    return dest


def build_frontmatter(
    source_relative: str,
    converter: str,
    topic: str | None = None,
    pdf_type: str | None = None,
    zotero_key: str | None = None,
) -> str:
    """Build YAML frontmatter for a converted markdown file.

    *pdf_type* is pdf-inspector's classification (text_based / scanned /
    image_based / mixed); a scanned PDF converts to little or no text, so
    recording it lets downstream tools spot conversions worth redoing.
    """
    lines = [
        "---",
        f'source-pdf: "{source_relative}"',
        f"converted: {date.today().isoformat()}",
        f"converter: {converter}",
    ]
    if zotero_key:
        # Where the bytes actually live. source-pdf stays citekey-shaped so the
        # 14,982 markdown files written before the corpus moved stay valid.
        lines.append(f"zotero-key: {zotero_key}")
    if pdf_type:
        lines.append(f"pdf-type: {pdf_type}")
    lines += [
        "tags:",
        "  - source/pdf-conversion",
    ]
    if topic:
        lines.append(f"  - topic/{topic}")
    lines.append("---")
    return "\n".join(lines)


def compute_output_path(pdf_path: Path, pdfs_dir: Path, output_dir: Path) -> Path:
    """Compute the output .md path, mirroring subfolder structure from *pdfs_dir*."""
    try:
        relative = pdf_path.resolve().relative_to(pdfs_dir.resolve())
    except ValueError:
        # PDF is outside the input root -- output goes flat into output_dir
        relative = Path(pdf_path.stem)
    return output_dir / relative.with_suffix(".md")


def resolve_output(pdf_path: Path, pdfs_dir: Path, output_dir: Path,
                   citekey: str | None = None) -> tuple[Path, str]:
    """Return (output_path, source_relative) for a conversion.

    With *citekey* the answer comes from identity: mds/<citekey>.md and a
    source-pdf of <citekey>.pdf. Without it, both are derived from where the PDF
    sits under *pdfs_dir* -- the legacy behaviour, correct only when the corpus
    is a flat citekey-named tree. Under Zotero's storage/ it is not: paths there
    are storage/<ITEMKEY>/<file>.pdf, which would yield mds/<ITEMKEY>/<file>.md.
    """
    if citekey:
        return output_dir / f"{citekey}.md", f"{citekey}.pdf"
    return (compute_output_path(pdf_path, pdfs_dir, output_dir),
            compute_source_relative(pdf_path, pdfs_dir))


def compute_source_relative(pdf_path: Path, pdfs_dir: Path) -> str:
    """Compute the source-pdf field value (relative to *pdfs_dir*)."""
    try:
        return str(pdf_path.resolve().relative_to(pdfs_dir.resolve())).replace("\\", "/")
    except ValueError:
        return pdf_path.name


# -- pdf-inspector engine -----------------------------------------------------

CONVERTER_NAME = "pdf-inspector"

KILL_GRACE = 15.0     # seconds allowed for the reaper / the worker to actually die


def _inspector_convert(input_path: str) -> dict:
    """The bare pdf-inspector call. Module-level so the worker can import it.

    Returns ``{"pdf_type": str, "markdown": str}``. ``pdf_inspector`` is a Rust
    extension imported lazily so this module imports cleanly without it.
    """
    import pdf_inspector

    res = pdf_inspector.process_pdf(input_path)
    return {"pdf_type": getattr(res, "pdf_type", None) or "",
            "markdown": getattr(res, "markdown", None) or ""}


def _kill_process_tree(pid: int) -> None:
    """Kill a process and its descendants.

    pdf-inspector runs in-process (no child processes), so killing the worker is
    normally enough; this is the fallback for when it does not die on its own.
    """
    if sys.platform == "win32":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True, check=False, timeout=KILL_GRACE)
        except subprocess.TimeoutExpired:
            logger.warning("taskkill did not return within %gs for pid %s", KILL_GRACE, pid)
    else:
        try:
            os.killpg(os.getpgid(pid), 9)
        except (ProcessLookupError, PermissionError, AttributeError):
            try:
                os.kill(pid, 9)
            except ProcessLookupError:
                pass


def _convert_with_timeout(input_path: str, result_path: str, timeout: float) -> dict:
    """Run the pdf-inspector conversion in a child process, bounded by *timeout*.

    The conversion is a single blocking call into a Rust extension, so it cannot be
    interrupted in-process; isolation in a killable process is the only way to bound
    a pathological PDF. Raises TimeoutError when the budget is exceeded.

    A subprocess, not multiprocessing: `spawn` re-imports the parent's __main__, so a
    caller without a main guard would recursively re-run itself.

    The worker writes ``{"pdf_type", "markdown"}`` JSON to *result_path*; this
    function reads it back and returns it.
    """
    cmd = [sys.executable, "-m", "bio_toolkit.pdf._pdfi_worker", input_path, result_path]
    kwargs = {} if sys.platform == "win32" else {"start_new_session": True}
    # Output goes to a file, not a pipe: a pipe leaves the parent blocked on drain
    # if anything the worker spawned outlives the kill.
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as log:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,   # never read a console
                                stdout=log, stderr=subprocess.STDOUT, **kwargs)
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=KILL_GRACE)
            except subprocess.TimeoutExpired:
                _kill_process_tree(proc.pid)
            raise TimeoutError(f"conversion exceeded {timeout:g}s")
        if proc.returncode != 0:
            log.seek(0)
            raise RuntimeError(
                f"conversion worker exited {proc.returncode}: {log.read().strip()[-500:]}")

    return json.loads(Path(result_path).read_text(encoding="utf-8"))


def convert_single_inspector(
    pdf_path: Path,
    pdfs_dir: Path,
    output_dir: Path,
    topic: str | None = None,
    force: bool = False,
    write_images: bool = False,
    timeout: float | None = None,
    citekey: str | None = None,
    zotero_key: str | None = None,
) -> dict:
    """Convert a single PDF using pdf-inspector (fast, rule-based, no OCR).

    *timeout* (seconds) bounds the conversion: past it the worker is killed and the
    result comes back as a failure with ``timed_out`` set. Left None, the call runs
    in-process and can block indefinitely — a real corpus contains a few PDFs that
    never finish.

    *write_images* is accepted for signature parity with the Marker engine;
    pdf-inspector extracts text only, so there are never images to write.
    """
    result = {"path": str(pdf_path), "success": False, "error": None,
              "skipped": False, "timed_out": False}
    output_path, source_rel = resolve_output(pdf_path, pdfs_dir, output_dir, citekey)

    if output_path.exists() and not force:
        logger.info("Skipped (already exists): %s", pdf_path.name)
        result["skipped"] = True
        return result

    tmp_dir = None
    try:
        logger.info("Converting (%s): %s", CONVERTER_NAME, pdf_path.name)
        tmp_dir = tempfile.mkdtemp(prefix="pdfi_")

        safe_path = _safe_copy(pdf_path, tmp_dir) or pdf_path

        if timeout is None:
            converted = _inspector_convert(str(safe_path))
        else:
            converted = _convert_with_timeout(
                str(safe_path), str(Path(tmp_dir) / "result.json"), timeout)

        pdf_type = converted.get("pdf_type") or None
        raw_text = converted.get("markdown") or ""
        if not raw_text.strip():
            # A scanned PDF has no text layer; pdf-inspector does no OCR, so this is
            # a real failure for the fast path -- Marker is the fallback.
            raise ValueError(f"no text extracted (pdf_type={pdf_type or 'unknown'})")

        # Build final content with frontmatter
        frontmatter = build_frontmatter(source_rel, CONVERTER_NAME, topic, pdf_type,
                                        zotero_key=zotero_key)
        content = frontmatter + "\n\n" + raw_text

        # Write markdown
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(content, encoding="utf-8")

        logger.info("Converted: %s -> %s", pdf_path.name, output_path)
        result["success"] = True
        result["output"] = str(output_path)
        result["pdf_type"] = pdf_type

    except TimeoutError as e:
        logger.error("Timed out converting %s: %s", pdf_path.name, e)
        result["error"] = str(e)
        result["timed_out"] = True

    except Exception as e:
        logger.error("Failed to convert %s: %s", pdf_path.name, e)
        result["error"] = str(e)

    finally:
        if tmp_dir and os.path.exists(tmp_dir):
            shutil.rmtree(tmp_dir, ignore_errors=True)

    return result


# -- Marker engine ------------------------------------------------------------

def convert_single_marker(
    pdf_path: Path,
    pdfs_dir: Path,
    output_dir: Path,
    converter,
    text_from_rendered,
    topic: str | None = None,
    force: bool = False,
    write_images: bool = False,
    citekey: str | None = None,
    zotero_key: str | None = None,
) -> dict:
    """Convert a single PDF using Marker (ML-based, high quality).

    Images are written only when *write_images* is set; the default keeps the
    output tree free of ``<stem>_images/`` folders.

    The Marker *converter* and *text_from_rendered* callables are passed in by
    the caller (loaded lazily in ``main``), so this function has no hard import
    of the heavyweight ML package.
    """
    result = {"path": str(pdf_path), "success": False, "error": None, "skipped": False}
    output_path, source_rel = resolve_output(pdf_path, pdfs_dir, output_dir, citekey)

    if output_path.exists() and not force:
        logger.info("Skipped (already exists): %s", pdf_path.name)
        result["skipped"] = True
        return result

    marker_tmp = None
    try:
        logger.info("Converting (marker): %s", pdf_path.name)
        marker_tmp = tempfile.mkdtemp(prefix="marker_san_")
        safe_path = _safe_copy(pdf_path, marker_tmp) or pdf_path
        rendered = converter(str(safe_path))
        text, _, images = text_from_rendered(rendered)

        # Build final content with frontmatter
        frontmatter = build_frontmatter(source_rel, "marker", topic,
                                        zotero_key=zotero_key)
        content = frontmatter + "\n\n" + text

        # Write markdown
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(content, encoding="utf-8")

        # Write images if any
        if images and write_images:
            images_dir = output_path.parent / (output_path.stem + "_images")
            images_dir.mkdir(parents=True, exist_ok=True)
            for img_name, img_data in images.items():
                img_path = images_dir / img_name
                img_data.save(str(img_path))
                logger.debug("Saved image: %s", img_path)

        logger.info("Converted: %s -> %s", pdf_path.name, output_path)
        result["success"] = True
        result["output"] = str(output_path)

    except Exception as e:
        logger.error("Failed to convert %s: %s", pdf_path.name, e)
        result["error"] = str(e)

    finally:
        if marker_tmp and os.path.exists(marker_tmp):
            shutil.rmtree(marker_tmp, ignore_errors=True)

    return result


# -- Shared logic -------------------------------------------------------------

def collect_pdfs(path: Path) -> list[Path]:
    """Collect PDF files from a path (single file or directory)."""
    if path.is_file() and path.suffix.lower() == ".pdf":
        return [path]
    elif path.is_dir():
        pdfs = sorted(path.rglob("*.pdf"))
        logger.info("Found %d PDF files in %s", len(pdfs), path)
        return pdfs
    else:
        logger.error("Not a valid PDF file or directory: %s", path)
        return []


def main(argv: list[str] | None = None):
    parser = argparse.ArgumentParser(
        description="Convert PDFs to markdown. Default: pdf-inspector (fast). Use --marker for ML quality.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("path", help="Path to a PDF file or folder of PDFs")
    parser.add_argument(
        "--pdfs-dir",
        required=True,
        help="Input root; output mirrors subfolder structure relative to this dir",
    )
    parser.add_argument(
        "--output-dir",
        required=True,
        help="Output root for converted .md files",
    )
    parser.add_argument(
        "--marker",
        action="store_true",
        help="Use Marker (ML-based) instead of pdf-inspector (rule-based)",
    )
    parser.add_argument(
        "--topic",
        default=None,
        help="Topic tag to add to output frontmatter (e.g. X-linked-RD)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Reconvert even if markdown already exists",
    )
    parser.add_argument(
        "--images",
        action="store_true",
        help="Write extracted images to <stem>_images/ (Marker engine only). "
             "Off by default -- notes are text-only.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Per-PDF conversion budget in seconds (pdf-inspector engine); "
             "the worker is killed past it. Default: unbounded",
    )
    args = parser.parse_args(argv)

    pdfs_dir = Path(args.pdfs_dir).resolve()
    output_dir = Path(args.output_dir).resolve()

    input_path = Path(args.path).resolve()
    pdfs = collect_pdfs(input_path)
    if not pdfs:
        logger.error("No PDFs found at: %s", input_path)
        sys.exit(1)

    use_marker = args.marker

    converter = None
    text_from_rendered = None
    if use_marker:
        # Lazy import -- only load heavy ML models when explicitly requested
        logger.info("Loading Marker models...")
        from marker.converters.pdf import PdfConverter
        from marker.models import create_model_dict
        from marker.output import text_from_rendered

        converter = PdfConverter(artifact_dict=create_model_dict())
        logger.info("Models loaded.")
    else:
        logger.info("Using %s (fast mode)", CONVERTER_NAME)

    # Convert
    results = []
    for pdf in pdfs:
        if use_marker:
            r = convert_single_marker(
                pdf,
                pdfs_dir,
                output_dir,
                converter,
                text_from_rendered,
                topic=args.topic,
                force=args.force,
                write_images=args.images,
            )
        else:
            r = convert_single_inspector(
                pdf,
                pdfs_dir,
                output_dir,
                topic=args.topic,
                force=args.force,
                write_images=args.images,
                timeout=args.timeout,
            )
        results.append(r)

    # Summary
    engine = "marker" if use_marker else CONVERTER_NAME
    successes = [r for r in results if r["success"]]
    skipped = [r for r in results if r["skipped"]]
    failures = [r for r in results if not r["success"] and not r["skipped"]]

    print(f"\n--- Summary ({engine}) ---")
    print(f"Converted: {len(successes)}")
    print(f"Skipped:   {len(skipped)}")
    print(f"Failed:    {len(failures)}")

    if failures:
        print("\nFailed files:")
        for r in failures:
            print(f"  {r['path']}: {r['error']}")
        sys.exit(1)


if __name__ == "__main__":
    main()
