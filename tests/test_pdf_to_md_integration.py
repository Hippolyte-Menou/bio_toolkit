"""Integration tests for the pdf-inspector engine -- the real converter, not a mock.

The unit tests in ``test_pdf_to_md.py`` stub ``pdf_inspector`` so they run anywhere.
These exercise the actual Rust extension, so they skip when it is not installed:

    python -m pip install pdf-inspector

The fixture PDF is generated here rather than committed, so the suite carries no
binary and the input stays readable.
"""
import subprocess
import sys

import pytest

from bio_toolkit.pdf import pdf_to_md

pytest.importorskip("pdf_inspector")


def _make_pdf(path, text="Hello Genetics Lab"):
    """Write a minimal one-page PDF containing *text* (empty page when text is '')."""
    stream = f"BT /F1 24 Tf 72 700 Td ({text}) Tj ET".encode() if text else b""
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objs, 1):
        offsets.append(len(out))
        out += str(i).encode() + b" 0 obj\n" + obj + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 " + str(len(objs) + 1).encode() + b"\n0000000000 65535 f \n"
    for off in offsets:
        out += ("%010d 00000 n \n" % off).encode()
    out += (b"trailer\n<< /Size " + str(len(objs) + 1).encode() + b" /Root 1 0 R >>\n"
            b"startxref\n" + str(xref).encode() + b"\n%%EOF\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(out))
    return path


def test_real_conversion_in_process(tmp_path):
    pdfs_dir = tmp_path / "pdfs"
    out_dir = tmp_path / "out"
    pdf = _make_pdf(pdfs_dir / "articles" / "p.pdf")

    res = pdf_to_md.convert_single_inspector(pdf, pdfs_dir, out_dir, topic="lens")

    assert res["success"] is True, res["error"]
    assert res["pdf_type"] == "text_based"
    content = (out_dir / "articles" / "p.md").read_text(encoding="utf-8")
    assert "converter: pdf-inspector" in content
    assert "pdf-type: text_based" in content
    assert "  - topic/lens" in content
    assert "Hello Genetics Lab" in content


def test_real_conversion_through_the_worker(tmp_path):
    """A generous timeout still routes through the subprocess -- JSON round-trip and all."""
    pdfs_dir = tmp_path / "pdfs"
    out_dir = tmp_path / "out"
    pdf = _make_pdf(pdfs_dir / "p.pdf", text="Worker round trip")

    res = pdf_to_md.convert_single_inspector(pdf, pdfs_dir, out_dir, timeout=120)

    assert res["success"] is True, res["error"]
    assert res["timed_out"] is False
    assert "Worker round trip" in (out_dir / "p.md").read_text(encoding="utf-8")


def test_real_conversion_no_text_layer_fails(tmp_path):
    """An empty page yields no markdown; that is a failure, not an empty note."""
    pdfs_dir = tmp_path / "pdfs"
    out_dir = tmp_path / "out"
    pdf = _make_pdf(pdfs_dir / "blank.pdf", text="")

    res = pdf_to_md.convert_single_inspector(pdf, pdfs_dir, out_dir)

    assert res["success"] is False
    assert "no text extracted" in res["error"]
    assert not (out_dir / "blank.md").exists()


def test_worker_module_is_runnable(tmp_path):
    """The worker's CLI contract (input pdf -> result json) holds when run for real."""
    pdf = _make_pdf(tmp_path / "w.pdf", text="Worker CLI")
    result_json = tmp_path / "result.json"

    proc = subprocess.run(
        [sys.executable, "-m", "bio_toolkit.pdf._pdfi_worker", str(pdf), str(result_json)],
        # DEVNULL stdin: under pytest's capture the inherited stdin handle is invalid
        # and Popen fails before the worker ever starts.
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    import json
    payload = json.loads(result_json.read_text(encoding="utf-8"))
    assert payload["pdf_type"] == "text_based"
    assert "Worker CLI" in payload["markdown"]
