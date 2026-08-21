"""mistral_ocr.py -- OCR fallback for PDFs the local text extractor cannot read.

pdf-inspector (and Marker) read a PDF's *text layer*. A scanned or image-based
paper has none, so those engines return empty markdown and the paper is recorded
`failed` forever. This module is the fallback: it ships the PDF to Mistral's
document OCR endpoint (`mistral-ocr-latest`) and writes the returned per-page
markdown in the same shape `pdf_to_md` writes, frontmatter included, so nothing
downstream (extractor, ingest) can tell the difference beyond `converter:`.

Deliberately plain `requests` rather than the `mistralai` SDK — the toolkit has
no SDK dependency and the three calls used here are trivial:

    POST /v1/files            (multipart, purpose=ocr)  -> file id
    GET  /v1/files/{id}/url                             -> signed url
    POST /v1/ocr              (document_url = signed)   -> {"pages": [...]}
    DELETE /v1/files/{id}                               -> cleanup

The upload route is used rather than a base64 data URI so a 20 MB scan does not
have to be inlined into a JSON body.

This is the one place in the pipeline that sends corpus PDFs to a third party,
and it costs money per page — so it is opt-in at the call site (convert.py's
`--ocr`) and never runs on a PDF whose text layer already converted.

Docs: https://docs.mistral.ai/studio-api/document-processing/basic_ocr
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

import requests

from bio_toolkit.config import mistral_api_key
from bio_toolkit.pdf.pdf_to_md import (
    build_frontmatter,
    compute_output_path,
    compute_source_relative,
    resolve_output,
)

logger = logging.getLogger(__name__)

BASE_URL = "https://api.mistral.ai/v1"
OCR_MODEL = "mistral-ocr-latest"
CONVERTER_NAME = "mistral-ocr"

# Mistral rejects documents past this size; checking locally turns a wasted
# upload of a 60 MB scan into an instant, clearly-worded failure.
MAX_BYTES = 50 * 1024 * 1024

DEFAULT_TIMEOUT = 300.0     # per HTTP call; a 40-page scan OCRs in well under this


# Even with include_image_base64=False the OCR markdown keeps a placeholder link per
# figure (`![img-0.jpeg](img-0.jpeg)`) pointing at a file that is never written. The
# corpus deliberately holds no images, so these are dangling links the extractor
# would read as content; drop them.
_IMG_REF = re.compile(r"^!\[[^\]]*\]\(img-\d+\.[a-z]+\)\s*$", re.MULTILINE)


class MistralOCRError(RuntimeError):
    """Raised when the OCR endpoint cannot produce markdown for a PDF."""


class MistralAccountError(MistralOCRError):
    """Account-level failure: bad key (401) or exhausted credit / no subscription (402).

    Distinct from a per-PDF failure because retrying is pointless — every remaining
    paper in the wave will fail identically. Callers should stop OCR outright rather
    than upload the rest of the corpus one doomed file at a time.
    """


def is_available() -> bool:
    """True when an API key is configured (env or `config/mistral_api_key.secret`)."""
    return bool(mistral_api_key())


def _headers() -> dict:
    key = mistral_api_key()
    if not key:
        raise MistralOCRError(
            "Mistral API key not found. Set MISTRAL_API_KEY or create "
            "tools/config/mistral_api_key.secret (gitignored).")
    return {"Authorization": f"Bearer {key}"}


def _raise_for_status(resp: requests.Response, what: str) -> None:
    if resp.status_code in (401, 402):
        raise MistralAccountError(
            f"{what} failed [{resp.status_code}]: {resp.text.strip()[:300]} "
            "-- OCR disabled for the rest of this run; fix the account, then re-run.")
    if resp.status_code >= 400:
        # The body carries Mistral's actual complaint (bad key, too many pages,
        # unsupported file); raise_for_status alone would throw it away.
        raise MistralOCRError(
            f"{what} failed [{resp.status_code}]: {resp.text.strip()[:400]}")


def _upload(pdf_path: Path, timeout: float) -> str:
    with pdf_path.open("rb") as fh:
        resp = requests.post(
            f"{BASE_URL}/files",
            headers=_headers(),
            files={"file": (pdf_path.name, fh, "application/pdf")},
            data={"purpose": "ocr"},
            timeout=timeout,
        )
    _raise_for_status(resp, "file upload")
    file_id = resp.json().get("id")
    if not file_id:
        raise MistralOCRError(f"upload returned no file id: {resp.text[:200]}")
    return file_id


def _signed_url(file_id: str, timeout: float) -> str:
    resp = requests.get(f"{BASE_URL}/files/{file_id}/url",
                        headers=_headers(), params={"expiry": 1}, timeout=timeout)
    _raise_for_status(resp, "signed url")
    url = resp.json().get("url")
    if not url:
        raise MistralOCRError(f"no signed url returned: {resp.text[:200]}")
    return url


def _delete(file_id: str, timeout: float) -> None:
    try:
        requests.delete(f"{BASE_URL}/files/{file_id}",
                        headers=_headers(), timeout=timeout)
    except Exception as e:      # cleanup is best-effort; never fail a good OCR on it
        logger.warning("Could not delete uploaded file %s: %s", file_id, e)


def ocr_pdf(pdf_path: Path, timeout: float = DEFAULT_TIMEOUT) -> str:
    """OCR *pdf_path* and return its markdown (pages joined, no frontmatter).

    Raises MistralOCRError on any API failure or when the result is empty.
    """
    size = pdf_path.stat().st_size
    if size > MAX_BYTES:
        raise MistralOCRError(
            f"{pdf_path.name} is {size / 1e6:.1f} MB, over the {MAX_BYTES / 1e6:.0f} MB limit")

    file_id = _upload(pdf_path, timeout)
    try:
        resp = requests.post(
            f"{BASE_URL}/ocr",
            headers={**_headers(), "Content-Type": "application/json"},
            json={
                "model": OCR_MODEL,
                "document": {"type": "document_url",
                             "document_url": _signed_url(file_id, timeout)},
                # Images would land as base64 blobs inside the markdown; the
                # extractor reads text only, so they are pure payload bloat.
                "include_image_base64": False,
            },
            timeout=timeout,
        )
        _raise_for_status(resp, "ocr")
        pages = resp.json().get("pages") or []
        markdown = "\n\n".join(
            (p.get("markdown") or "").strip() for p in pages).strip()
        markdown = re.sub(r"\n{3,}", "\n\n", _IMG_REF.sub("", markdown)).strip()
        if not markdown:
            raise MistralOCRError(f"OCR returned no text ({len(pages)} pages)")
        logger.info("OCR: %s -> %d pages, %d chars",
                    pdf_path.name, len(pages), len(markdown))
        return markdown
    finally:
        _delete(file_id, timeout)


def convert_single_mistral(
    pdf_path: Path,
    pdfs_dir: Path,
    output_dir: Path,
    topic: str | None = None,
    force: bool = False,
    write_images: bool = False,
    timeout: float | None = DEFAULT_TIMEOUT,
    citekey: str | None = None,
    zotero_key: str | None = None,
) -> dict:
    """OCR one PDF to markdown, mirroring `convert_single_inspector`'s contract.

    Same signature and same result dict, so convert.py can swap engines without
    special-casing. *write_images* is accepted for parity and ignored (image
    blobs are not requested).
    """
    result = {"path": str(pdf_path), "success": False, "error": None,
              "skipped": False, "timed_out": False}
    output_path, source_rel = resolve_output(pdf_path, pdfs_dir, output_dir, citekey)

    if output_path.exists() and not force:
        logger.info("Skipped (already exists): %s", pdf_path.name)
        result["skipped"] = True
        return result

    try:
        logger.info("Converting (%s): %s", CONVERTER_NAME, pdf_path.name)
        raw_text = ocr_pdf(pdf_path, timeout or DEFAULT_TIMEOUT)
        frontmatter = build_frontmatter(
            source_rel,
            CONVERTER_NAME, topic, pdf_type="scanned", zotero_key=zotero_key)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(frontmatter + "\n\n" + raw_text, encoding="utf-8")
        logger.info("Converted: %s -> %s", pdf_path.name, output_path)
        result["success"] = True
        result["output"] = str(output_path)
        result["pdf_type"] = "scanned"
    except MistralAccountError:
        raise           # not this PDF's fault — let the caller stop the whole wave
    except requests.exceptions.Timeout as e:
        logger.error("OCR timed out on %s: %s", pdf_path.name, e)
        result["error"] = str(e)
        result["timed_out"] = True
    except Exception as e:
        logger.error("OCR failed on %s: %s", pdf_path.name, e)
        result["error"] = str(e)
    return result
