import pytest

from bio_toolkit.refdata import hgnc_index

COLUMNS = ["hgnc_id", "symbol", "name", "status", "alias_symbol", "alias_name",
           "prev_symbol", "prev_name", "uniprot_ids"]

# symbol, name, status, alias_symbol, alias_name, prev_symbol, prev_name, uniprot
ROWS = [
    # RHO: approved, full name "rhodopsin", previous symbol RP4.
    ("HGNC:10012", "RHO", "rhodopsin", "Approved", "OPN2", "", "RP4", "", "P08100"),
    # FGF2: approved symbol; also carried as an ALIAS of FGF13 below, so the
    # tier rule must keep "fgf2" -> FGF2 rather than losing it to the alias.
    ("HGNC:3676", "FGF2", "fibroblast growth factor 2", "Approved", "", "", "", "", "P09038"),
    ("HGNC:3670", "FGF13", "fibroblast growth factor 13", "Approved", "FGF2|FHF2", "", "", "", "Q92913"),
    # Two genes claiming the alias "ck1" at the same tier -> ambiguous.
    ("HGNC:2454", "CSNK1A1", "casein kinase 1 alpha 1", "Approved", "ck1", "", "", "", "P48729"),
    ("HGNC:2455", "CSNK1D", "casein kinase 1 delta", "Approved", "ck1", "", "", "", "P48730"),
    # Withdrawn entries must not be indexed at all.
    ("HGNC:9999", "MYP1", "myopia 1", "Entry Withdrawn", "", "", "", "", ""),
]


@pytest.fixture
def tsv(tmp_path, monkeypatch):
    path = tmp_path / "hgnc.txt"
    lines = ["\t".join(COLUMNS)]
    for r in ROWS:
        row = dict(zip(("hgnc_id", "symbol", "name", "status", "alias_symbol",
                        "alias_name", "prev_symbol", "prev_name", "uniprot_ids"), r))
        lines.append("\t".join(row[c] for c in COLUMNS))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setenv("HGNC_COMPLETE_SET_PATH", str(path))
    hgnc_index.reset()
    yield path
    hgnc_index.reset()


def test_approved_symbol(tsv):
    assert hgnc_index.resolve_symbol("RHO") == "RHO"


def test_case_and_whitespace_insensitive(tsv):
    assert hgnc_index.resolve_symbol("  rho ") == "RHO"


def test_full_name_resolves(tsv):
    assert hgnc_index.resolve_symbol("rhodopsin") == "RHO"


def test_alias_and_previous_symbol_resolve(tsv):
    assert hgnc_index.resolve_symbol("OPN2") == "RHO"
    assert hgnc_index.resolve_symbol("RP4") == "RHO"


def test_approved_symbol_beats_another_genes_alias(tsv):
    # The precedence rule this whole index turns on: FGF2 is approved for FGF2
    # and an alias of FGF13, and the approved sense must win.
    assert hgnc_index.resolve_symbol("FGF2") == "FGF2"
    assert hgnc_index.resolve_symbol("FHF2") == "FGF13"


def test_ambiguous_alias_resolves_to_none(tsv):
    # Two genes claim "ck1" as an alias; guessing either would silently write a
    # wrong entity_id, so the index declines.
    assert hgnc_index.resolve_symbol("ck1") is None
    assert hgnc_index.is_ambiguous("ck1")


def test_unknown_and_empty(tsv):
    assert hgnc_index.resolve_symbol("visual pigment") is None
    assert hgnc_index.resolve_symbol("") is None
    assert hgnc_index.resolve_symbol("   ") is None
    assert not hgnc_index.is_ambiguous("visual pigment")


def test_withdrawn_entries_excluded(tsv):
    assert hgnc_index.resolve_symbol("MYP1") is None


def test_records_exposes_full_row(tsv):
    recs = hgnc_index.records(str(tsv))
    assert recs["RHO"]["uniprot_ids"] == "P08100"
    assert recs["RHO"]["hgnc_id"] == "HGNC:10012"
    assert "MYP1" in recs        # records() is the raw row index, unfiltered


def test_stats(tsv):
    s = hgnc_index.stats()
    assert s["ambiguous"] == 1 and s["keys"] == s["resolvable"] + 1


def test_missing_tsv_raises(tmp_path, monkeypatch):
    # A missing reference file is a configuration fault, not a resolution miss:
    # it must not quietly turn every gene into an unresolved entity.
    monkeypatch.setenv("HGNC_COMPLETE_SET_PATH", str(tmp_path / "nope.txt"))
    hgnc_index.reset()
    with pytest.raises(OSError):
        hgnc_index.resolve_symbol("RHO")
    hgnc_index.reset()
