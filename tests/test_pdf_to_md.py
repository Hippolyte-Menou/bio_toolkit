"""Unit tests for bio_toolkit.pdf.pdf_to_md.

Tests pure path/frontmatter logic and the two convert functions with the
heavyweight converters mocked. NO real PDF conversion, NO network.
"""

from datetime import date
from pathlib import Path

import pytest

from bio_toolkit.pdf import pdf_to_md


# --- frontmatter ---

def test_build_frontmatter_basic():
    fm = pdf_to_md.build_frontmatter("articles/x.pdf", "pdf-inspector")
    assert fm.startswith("---")
    assert fm.endswith("---")
    assert 'source-pdf: "articles/x.pdf"' in fm
    assert "converter: pdf-inspector" in fm
    assert f"converted: {date.today().isoformat()}" in fm
    assert "  - source/pdf-conversion" in fm
    # no topic line when topic omitted
    assert "topic/" not in fm
    # no pdf-type line when the engine didn't classify
    assert "pdf-type:" not in fm


def test_build_frontmatter_with_topic():
    fm = pdf_to_md.build_frontmatter("a.pdf", "marker", topic="X-linked-RD")
    assert "  - topic/X-linked-RD" in fm


# --- path computation ---

def test_compute_output_path_mirrors_subfolders(tmp_path):
    pdfs_dir = tmp_path / "pdfs"
    out_dir = tmp_path / "out"
    pdf = pdfs_dir / "articles" / "2002_Munier.pdf"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"%PDF-1.4")

    out = pdf_to_md.compute_output_path(pdf, pdfs_dir, out_dir)
    assert out == out_dir / "articles" / "2002_Munier.md"


def test_compute_output_path_outside_input_goes_flat(tmp_path):
    pdfs_dir = tmp_path / "pdfs"
    pdfs_dir.mkdir()
    out_dir = tmp_path / "out"
    elsewhere = tmp_path / "elsewhere" / "paper.pdf"
    elsewhere.parent.mkdir(parents=True)
    elsewhere.write_bytes(b"%PDF-1.4")

    out = pdf_to_md.compute_output_path(elsewhere, pdfs_dir, out_dir)
    assert out == out_dir / "paper.md"


def test_compute_source_relative_inside_uses_forward_slashes(tmp_path):
    pdfs_dir = tmp_path / "pdfs"
    pdf = pdfs_dir / "articles" / "p.pdf"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"%PDF-1.4")
    rel = pdf_to_md.compute_source_relative(pdf, pdfs_dir)
    assert rel == "articles/p.pdf"


def test_compute_source_relative_outside_uses_name(tmp_path):
    pdfs_dir = tmp_path / "pdfs"
    pdfs_dir.mkdir()
    pdf = tmp_path / "other" / "p.pdf"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"%PDF-1.4")
    assert pdf_to_md.compute_source_relative(pdf, pdfs_dir) == "p.pdf"


# --- collect_pdfs ---

def test_collect_pdfs_single_file(tmp_path):
    pdf = tmp_path / "x.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    assert pdf_to_md.collect_pdfs(pdf) == [pdf]


def test_collect_pdfs_directory_recursive(tmp_path):
    (tmp_path / "a.pdf").write_bytes(b"%PDF")
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "b.pdf").write_bytes(b"%PDF")
    (tmp_path / "note.txt").write_text("not a pdf")
    found = pdf_to_md.collect_pdfs(tmp_path)
    assert {p.name for p in found} == {"a.pdf", "b.pdf"}


def test_collect_pdfs_invalid_returns_empty(tmp_path):
    assert pdf_to_md.collect_pdfs(tmp_path / "nope.pdf") == []


# --- _safe_copy ---

def test_safe_copy_no_change_returns_none(tmp_path):
    pdf = tmp_path / "plain-name.pdf"
    pdf.write_bytes(b"%PDF")
    assert pdf_to_md._safe_copy(pdf, str(tmp_path)) is None


def test_safe_copy_sanitizes_unicode_dash(tmp_path):
    # U+2013 EN DASH in the filename
    pdf = tmp_path / "a–b.pdf"
    pdf.write_bytes(b"%PDF")
    dest = tmp_path / "copies"
    dest.mkdir()
    out = pdf_to_md._safe_copy(pdf, str(dest))
    assert out is not None
    assert out.name == "a-b.pdf"
    assert out.exists()


# --- convert_single_inspector with the converter mocked ---

def _fake_pdf_inspector(monkeypatch, markdown, pdf_type="text_based"):
    """Install a stub ``pdf_inspector`` module returning *markdown* / *pdf_type*."""
    import sys
    import types

    fake = types.ModuleType("pdf_inspector")

    class _Result:
        def __init__(self):
            self.markdown = markdown
            self.pdf_type = pdf_type

    fake.process_pdf = lambda path: _Result()
    monkeypatch.setitem(sys.modules, "pdf_inspector", fake)
    return fake


def test_convert_inspector_skips_existing(tmp_path, monkeypatch):
    pdfs_dir = tmp_path / "pdfs"
    out_dir = tmp_path / "out"
    pdf = pdfs_dir / "p.pdf"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"%PDF")
    # pre-create output so it is skipped
    existing = out_dir / "p.md"
    existing.parent.mkdir(parents=True)
    existing.write_text("already")

    import sys
    import types

    fake = types.ModuleType("pdf_inspector")

    def _should_not_run(*a, **k):
        raise AssertionError("process_pdf should not be called when output exists")

    fake.process_pdf = _should_not_run
    monkeypatch.setitem(sys.modules, "pdf_inspector", fake)

    res = pdf_to_md.convert_single_inspector(pdf, pdfs_dir, out_dir, force=False)
    assert res["skipped"] is True
    assert res["success"] is False


def test_convert_inspector_success_mocked(tmp_path, monkeypatch):
    pdfs_dir = tmp_path / "pdfs"
    out_dir = tmp_path / "out"
    pdf = pdfs_dir / "articles" / "p.pdf"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"%PDF")

    _fake_pdf_inspector(monkeypatch, "# Body\n\nReal content here.")

    res = pdf_to_md.convert_single_inspector(pdf, pdfs_dir, out_dir)
    assert res["success"] is True
    assert res["pdf_type"] == "text_based"
    out_file = out_dir / "articles" / "p.md"
    assert out_file.is_file()
    content = out_file.read_text(encoding="utf-8")
    assert content.startswith("---")
    assert "converter: pdf-inspector" in content
    assert "pdf-type: text_based" in content
    assert "Real content here." in content


def test_convert_inspector_empty_text_is_a_failure(tmp_path, monkeypatch):
    """A scanned PDF yields no text (pdf-inspector does no OCR) -- don't write a stub."""
    pdfs_dir = tmp_path / "pdfs"
    out_dir = tmp_path / "out"
    pdf = pdfs_dir / "p.pdf"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"%PDF")

    _fake_pdf_inspector(monkeypatch, "   \n", pdf_type="scanned")

    res = pdf_to_md.convert_single_inspector(pdf, pdfs_dir, out_dir)
    assert res["success"] is False
    assert "scanned" in res["error"]
    assert not (out_dir / "p.md").exists()


# --- convert_single_marker with injected (mock) converter callables ---

class _FakeImage:
    def __init__(self, data):
        self.data = data

    def save(self, path):
        Path(path).write_bytes(self.data)


def test_convert_marker_success_mocked(tmp_path):
    pdfs_dir = tmp_path / "pdfs"
    out_dir = tmp_path / "out"
    pdf = pdfs_dir / "p.pdf"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"%PDF")

    def fake_converter(path):
        return {"rendered": path}

    def fake_text_from_rendered(rendered):
        return "Marker body text", {}, {"fig1.png": _FakeImage(b"PNGDATA")}

    res = pdf_to_md.convert_single_marker(
        pdf, pdfs_dir, out_dir, fake_converter, fake_text_from_rendered,
        write_images=True,
    )
    assert res["success"] is True
    out_file = out_dir / "p.md"
    content = out_file.read_text(encoding="utf-8")
    assert "converter: marker" in content
    assert "Marker body text" in content
    # image written
    assert (out_dir / "p_images" / "fig1.png").read_bytes() == b"PNGDATA"


def test_convert_marker_writes_no_images_by_default(tmp_path):
    """Images are opt-in: the default leaves no <stem>_images/ folder behind."""
    pdfs_dir = tmp_path / "pdfs"
    out_dir = tmp_path / "out"
    pdf = pdfs_dir / "p.pdf"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"%PDF")

    res = pdf_to_md.convert_single_marker(
        pdf,
        pdfs_dir,
        out_dir,
        lambda p: None,
        lambda r: ("text", {}, {"fig.png": _FakeImage(b"X")}),
    )
    assert res["success"] is True
    assert not (out_dir / "p_images").exists()


def test_convert_marker_failure_captured(tmp_path):
    pdfs_dir = tmp_path / "pdfs"
    out_dir = tmp_path / "out"
    pdf = pdfs_dir / "p.pdf"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"%PDF")

    def boom(path):
        raise RuntimeError("model exploded")

    res = pdf_to_md.convert_single_marker(pdf, pdfs_dir, out_dir, boom, lambda r: r)
    assert res["success"] is False
    assert "model exploded" in res["error"]


# -- conversion timeout -------------------------------------------------------

def _sleeper_popen(seconds: int):
    """Replacement Popen that launches a plain sleeping python, ignoring the real cmd."""
    import subprocess
    import sys

    real_popen = subprocess.Popen

    def _fake(cmd, **kw):
        # Drop the caller's stdio wiring: under pytest's capture the temp-file handle
        # can't be inherited. Only the deadline behaviour is under test here.
        kw.pop("stdout", None)
        kw.pop("stderr", None)
        kw.pop("stdin", None)
        return real_popen([sys.executable, "-c", f"import time; time.sleep({seconds})"],
                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, **kw)

    return _fake


def test_convert_with_timeout_kills_the_worker(monkeypatch):
    """The deadline is enforced, and enforcing it doesn't take much longer than it."""
    import subprocess
    import time

    monkeypatch.setattr(subprocess, "Popen", _sleeper_popen(120))
    start = time.time()
    with pytest.raises(TimeoutError, match="exceeded 2s"):
        pdf_to_md._convert_with_timeout("in.pdf", "out_dir", 2)
    assert time.time() - start < 30          # deadline + kill grace, not the 120s sleep


def test_convert_single_reports_timed_out(tmp_path, monkeypatch):
    """A timed-out PDF comes back as a failure flagged timed_out, not an exception."""
    def _boom(input_path, result_path, timeout):
        raise TimeoutError(f"conversion exceeded {timeout:g}s")

    monkeypatch.setattr(pdf_to_md, "_convert_with_timeout", _boom)
    pdf = tmp_path / "slow.pdf"
    pdf.write_bytes(b"%PDF fake")

    result = pdf_to_md.convert_single_inspector(
        pdf, tmp_path, tmp_path / "out", timeout=5)

    assert result["timed_out"] is True
    assert result["success"] is False
    assert "exceeded 5s" in result["error"]


def test_convert_single_without_timeout_runs_in_process(tmp_path, monkeypatch):
    """timeout=None keeps the old in-process call — no subprocess overhead."""
    calls = []

    def _record(input_path):
        calls.append(input_path)
        return {"pdf_type": "text_based", "markdown": "body"}

    monkeypatch.setattr(pdf_to_md, "_inspector_convert", _record)
    monkeypatch.setattr(pdf_to_md, "_convert_with_timeout",
                        lambda *a: pytest.fail("must not spawn a worker"))
    pdf = tmp_path / "p.pdf"
    pdf.write_bytes(b"%PDF fake")

    pdf_to_md.convert_single_inspector(pdf, tmp_path, tmp_path / "out")

    assert len(calls) == 1
