"""Unit tests for bio_toolkit.util.corpus. No Zotero, no real corpus."""

import json

import pytest

from bio_toolkit.util import corpus


@pytest.fixture
def fake_corpus(tmp_path, monkeypatch):
    """A manifest plus the files it points at, wired up via env overrides."""
    data_dir = tmp_path / "Zotero"
    for key, name in [("AAAA", "2001_alpha.pdf"), ("BBBB", "2002_beta.pdf")]:
        d = data_dir / "storage" / key
        d.mkdir(parents=True)
        (d / name).write_bytes(b"%PDF-1.4\n")

    manifest = {
        "built": "2026-08-20T00:00:00Z",
        "library": 6432168,
        "data_dir": data_dir.as_posix(),
        "count": 2,
        "papers": {
            "2001_alpha": {"pdf": "storage/AAAA/2001_alpha.pdf",
                           "zotero_key": "AAAA", "bytes": 9},
            "2002_beta": {"pdf": "storage/BBBB/2002_beta.pdf",
                          "zotero_key": "BBBB", "bytes": 9},
        },
    }
    path = tmp_path / "corpus_manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")

    monkeypatch.setenv("CORPUS_MANIFEST", str(path))
    monkeypatch.setenv("MD_CORPUS_DIR", str(tmp_path / "mds"))
    corpus.manifest.cache_clear()
    yield tmp_path
    corpus.manifest.cache_clear()


def test_pdf_for_returns_an_existing_absolute_path(fake_corpus):
    p = corpus.pdf_for("2001_alpha")
    assert p.is_absolute() and p.is_file()


def test_pdf_for_miss_returns_none(fake_corpus):
    assert corpus.pdf_for("does_not_exist") is None


def test_md_for_is_flat(fake_corpus):
    """Never mirrored from the PDF location -- that would give mds/<ITEMKEY>/x.md."""
    assert corpus.md_for("2001_alpha").name == "2001_alpha.md"
    assert corpus.md_for("2001_alpha").parent.name == "mds"


def test_md_for_does_not_require_a_manifest_entry(fake_corpus):
    """A paper can have markdown without the corpus holding its PDF."""
    assert corpus.md_for("orphan_paper").name == "orphan_paper.md"


def test_iter_corpus_is_sorted_and_complete(fake_corpus):
    entries = list(corpus.iter_corpus())
    assert [e.citekey for e in entries] == ["2001_alpha", "2002_beta"]
    assert all(e.pdf.is_file() for e in entries)
    assert entries[0].zotero_key == "AAAA"


def test_paths_resolve_relative_to_the_recorded_data_dir(fake_corpus):
    assert corpus.data_dir() == fake_corpus / "Zotero"
    assert corpus.pdf_for("2001_alpha").is_relative_to(corpus.data_dir())


def test_missing_manifest_names_the_builder(tmp_path, monkeypatch):
    monkeypatch.setenv("CORPUS_MANIFEST", str(tmp_path / "absent.json"))
    corpus.manifest.cache_clear()
    with pytest.raises(FileNotFoundError, match="build_manifest.py"):
        corpus.manifest()


def test_manifest_is_cached_until_reloaded(fake_corpus):
    first = corpus.manifest()
    path = fake_corpus / "corpus_manifest.json"
    edited = json.loads(path.read_text())
    edited["count"] = 999
    path.write_text(json.dumps(edited), encoding="utf-8")

    assert corpus.manifest()["count"] == first["count"]   # snapshot, not live
    assert corpus.reload()["count"] == 999


# -- conversion output resolution -------------------------------------------

from pathlib import Path                                    # noqa: E402

from bio_toolkit.pdf import pdf_to_md                        # noqa: E402


def test_resolve_output_with_citekey_is_flat(tmp_path):
    """The storage/ case: a nested PDF must still yield mds/<citekey>.md."""
    pdf = tmp_path / "Zotero" / "storage" / "22DXJJ6Y" / "whatever.pdf"
    out, src = pdf_to_md.resolve_output(pdf, tmp_path, tmp_path / "mds",
                                        citekey="2005_bredrup")
    assert out == tmp_path / "mds" / "2005_bredrup.md"
    assert src == "2005_bredrup.pdf"


def test_resolve_output_without_citekey_keeps_legacy_mirroring(tmp_path):
    pdfs = tmp_path / "pdfs"
    pdf = pdfs / "2005_bredrup.pdf"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"%PDF-1.4\n")
    out, src = pdf_to_md.resolve_output(pdf, pdfs, tmp_path / "mds")
    assert out == tmp_path / "mds" / "2005_bredrup.md"
    assert src == "2005_bredrup.pdf"


def test_frontmatter_zotero_key_is_additive():
    without = pdf_to_md.build_frontmatter("x.pdf", "eng")
    with_key = pdf_to_md.build_frontmatter("x.pdf", "eng", zotero_key="22DXJJ6Y")
    assert "zotero-key" not in without
    assert "zotero-key: 22DXJJ6Y" in with_key
    assert 'source-pdf: "x.pdf"' in with_key      # unchanged shape


def test_relative_data_dir_resolves_against_the_genetics_root(fake_corpus, monkeypatch):
    """One manifest in OneDrive must resolve on machines with different usernames."""
    path = fake_corpus / "corpus_manifest.json"
    m = json.loads(path.read_text())
    m["data_dir"] = "Zotero"                      # root-relative, as build_manifest now writes
    path.write_text(json.dumps(m), encoding="utf-8")
    monkeypatch.setenv("GENETICS_ROOT", str(fake_corpus))
    corpus.manifest.cache_clear()
    assert corpus.data_dir() == fake_corpus / "Zotero"
    assert corpus.pdf_for("2001_alpha").is_file()


def test_zotero_data_dir_defaults_inside_the_root(monkeypatch, tmp_path):
    from bio_toolkit.util import cache
    monkeypatch.delenv("ZOTERO_DATA_DIR", raising=False)
    monkeypatch.setenv("GENETICS_ROOT", str(tmp_path))
    assert cache.zotero_data_dir() == tmp_path / "zotero"
