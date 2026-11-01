"""Corpus location resolution -- the only module that knows where PDF bytes live.

Zotero owns the bytes; `zotero-bot/build_manifest.py` publishes a citekey -> path
manifest; everything downstream reads it through here.

Nothing outside this module may glob for PDFs or recover a citekey from a path.
That derivation is unsound for this corpus: Zotero's storage/ is keyed by opaque
item keys, 2,181 citekeys hold more than one PDF attachment, and 45 attachments
share the filename '_.pdf'. Identity is carried, never inferred.

    from bio_toolkit.util.corpus import iter_corpus, pdf_for, md_for
"""

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Iterator

from bio_toolkit.util.cache import _genetics_root, corpus_manifest_path, md_corpus_dir


@dataclass(frozen=True)
class CorpusEntry:
    citekey: str
    pdf: Path
    zotero_key: str
    bytes: int


@lru_cache(maxsize=1)
def manifest() -> dict:
    """Load the manifest. Cached: it is a snapshot, not a live view.

    Raises FileNotFoundError naming the builder, because an absent manifest is
    an operator error with one obvious fix and the message should say so.
    """
    path = corpus_manifest_path()
    if not path.is_file():
        raise FileNotFoundError(
            f"no corpus manifest at {path}. Build it with:\n"
            f"    python zotero-bot/build_manifest.py"
        )
    return json.loads(path.read_text(encoding="utf-8"))


def reload() -> dict:
    """Drop the cached manifest and read it again (after a rebuild)."""
    manifest.cache_clear()
    return manifest()


def data_dir() -> Path:
    """The Zotero data directory the manifest was built against.

    Recorded relative to the Genetics root, so one manifest in OneDrive resolves
    on every machine whatever its Windows username. Older manifests carry an
    absolute path, which is still honoured.
    """
    recorded = Path(manifest()["data_dir"])
    return recorded if recorded.is_absolute() else _genetics_root() / recorded


def pdf_for(citekey: str) -> Path | None:
    """Absolute path to a paper's PDF, or None if the corpus has no bytes for it."""
    entry = manifest()["papers"].get(citekey)
    return data_dir() / entry["pdf"] if entry else None


def md_for(citekey: str) -> Path:
    """Absolute path to a paper's converted markdown.

    Flat: mds/<citekey>.md. Deliberately not mirrored from the PDF's location --
    under storage/ that would produce mds/<ITEMKEY>/<file>.md.
    """
    return md_corpus_dir() / f"{citekey}.md"


def iter_corpus() -> Iterator[CorpusEntry]:
    """Every paper with usable bytes, in citekey order."""
    root = data_dir()
    for citekey, entry in manifest()["papers"].items():
        yield CorpusEntry(
            citekey=citekey,
            pdf=root / entry["pdf"],
            zotero_key=entry["zotero_key"],
            bytes=entry["bytes"],
        )
