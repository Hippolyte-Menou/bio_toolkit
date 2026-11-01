"""
Resolvers for the shared, disease-blind substrate folders.

`literature/` is a top-level sibling of `lab/` under the Genetics root; the
gene-evidence cache lives at `lab/genes/`. All are OneDrive-synced and never
git-tracked; clients write them, every project reads them. Locations are
env-overridable (handy for tests and CI).

    from bio_toolkit.util.cache import gene_cache_dir, literature_dir, incoming_dir
"""

import os
from pathlib import Path


def _genetics_root() -> Path:
    """Genetics workspace root. Override with GENETICS_ROOT; else inferred.

    This file lives at <root>/lab/tools/util/cache.py, so the root is four
    parents up (util -> tools -> lab -> Genetics).
    """
    env = os.environ.get("GENETICS_ROOT")
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[3]


def literature_dir() -> Path:
    """Shared literature base dir = the Zotero Linked Attachment Base Directory.

    Override with LITERATURE_DIR. Parents the converted-markdown tree
    (`md_corpus_dir()`), the download staging area (`incoming_dir()`), the
    published corpus manifest, and the facts store. The PDF bytes themselves
    live in Zotero, not here.
    """
    env = os.environ.get("LITERATURE_DIR")
    return Path(env) if env else _genetics_root() / "literature"


def incoming_dir() -> Path:
    """Staging dir for freshly downloaded PDFs (literature/incoming/).

    The bot writes here; attach_pdfs.py uploads from here into Zotero, which owns
    the corpus. Deliberately not a corpus: nothing reads papers from this folder,
    and a file here has not been filed yet. Override with INCOMING_DIR.
    """
    env = os.environ.get("INCOMING_DIR")
    return Path(env) if env else literature_dir() / "incoming"


def gene_cache_dir() -> Path:
    """Shared disease-blind gene-evidence cache dir (lab/genes/). Override with GENE_CACHE_DIR."""
    env = os.environ.get("GENE_CACHE_DIR")
    return Path(env) if env else _genetics_root() / "lab" / "genes"


def gene_api_data_dir() -> Path:
    """Raw API cache subtree (lab/genes/api_data/), grouped by source.

    Writers compose gene_api_data_dir() / <source> / f"{GENE}.txt". Follows the
    GENE_CACHE_DIR override so tests/CI relocate the whole cache in one place.
    """
    return gene_cache_dir() / "api_data"


def md_corpus_dir() -> Path:
    """Converted-markdown corpus dir (literature/mds/). Override with MD_CORPUS_DIR.

    Stage A writes it; the extractor subagents read it. Flat: one <citekey>.md
    per paper, never mirroring the PDF's location.
    """
    env = os.environ.get("MD_CORPUS_DIR")
    return Path(env) if env else literature_dir() / "mds"


def facts_dir() -> Path:
    """The literature-facts project + data dir (literature/facts/). Override with FACTS_DIR.

    Root of the self-contained project git repo; also holds the sqlite data file
    (gitignored within it). Sibling of pdfs/ and mds/.
    """
    env = os.environ.get("FACTS_DIR")
    return Path(env) if env else literature_dir() / "facts"


def facts_db_path() -> Path:
    """The SQLite fact/claim store (literature/facts/facts.sqlite). Override with FACTS_DB_PATH."""
    env = os.environ.get("FACTS_DB_PATH")
    return Path(env) if env else facts_dir() / "facts.sqlite"


def zotero_index_path() -> Path:
    """Cache file for the Zotero citationKey -> metadata index.

    Lives beside the facts store rather than in the OneDrive corpus: it is a derived
    cache, cheap to rebuild, and it must never look like corpus content.
    """
    return facts_dir() / "cache" / "zotero_citekey_index.json"


def corpus_manifest_path() -> Path:
    """The citekey -> PDF manifest (literature/cache/corpus_manifest.json).

    Zotero owns the PDF bytes; this manifest publishes where they are. Built by
    zotero-bot/build_manifest.py, read by bio_toolkit.util.corpus. Override with
    CORPUS_MANIFEST.
    """
    env = os.environ.get("CORPUS_MANIFEST")
    return Path(env) if env else literature_dir() / "cache" / "corpus_manifest.json"


def orphans_dir() -> Path:
    """PDFs with no matching Zotero item, parked for manual triage.

    Populated once during the corpus-single-source migration; a file landing here
    means Zotero has no record of it, not that it is worthless.
    """
    env = os.environ.get("ORPHANS_DIR")
    return Path(env) if env else literature_dir() / "orphans"


def zotero_data_dir() -> Path:
    """Zotero's data directory (<root>/zotero/). Override with ZOTERO_DATA_DIR.

    Lives inside the Genetics root so it travels with OneDrive. zotero.sqlite is
    excluded from sync -- each machine keeps its own database rebuilt by Zotero
    sync -- while storage/ is shared, keyed by item keys that are identical on
    every machine.
    """
    env = os.environ.get("ZOTERO_DATA_DIR")
    return Path(env) if env else _genetics_root() / "zotero"
