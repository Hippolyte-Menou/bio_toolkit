"""Offline HGNC nomenclature index — the single owner of `hgnc_complete_set.txt`.

Resolves an arbitrary gene mention (approved symbol, previous symbol, alias, or
full name) to the APPROVED HGNC symbol, entirely from the local complete-set TSV.
No network, no cache.

Why offline. `clients.hgnc.resolve_symbol` did fetch -> fuzzy search -> a
*precision guard* that accepted the search hit only when the query exactly matched
that gene's approved symbol, full name, alias, or previous symbol. The search
endpoint was only a candidate generator; the guard was the real semantics. The
complete set carries all four of those columns for every approved gene, so a local
index over them is a SUPERSET of what the endpoint could produce — no round trip
can surface a candidate the full table does not contain.

Measured against the 3937 REST-derived answers banked by the cache this module
replaces: 96.6% agreement. The disagreements are concentrated in short ambiguous
aliases where REST was not a gold standard either — its exclusive hits included
ng2->RNF5, lam->TSC1, drp1->UTRN (fuzzy false positives that slipped past the
guard), while this index's exclusive hits included il-6->IL6, rab6->RAB6A,
cytochrome b->MT-CYB. Cost went from 2-7 s per uncached mention to ~0.45 us, i.e.
a 100-paper ingest wave's gene resolution from 7-20 min to ~3 s.

Precedence and ambiguity. A string can name one gene approvedly and another by
alias (`FGF2` is the approved symbol of FGF2 and an alias of FGF13). Keys are
therefore tiered — approved symbol beats previous symbol beats alias beats full
name — and the best tier wins outright. A key still claimed by two genes AT THAT
tier resolves to None rather than guessing: callers treat None as unresolved and
route the fact to human review (see facts.normalize), which is the safe failure.
Guessing writes a plausible wrong entity_id silently.

Staleness. The TSV is a dated snapshot; genes approved after it will not resolve.
HGNC nomenclature moves on a scale of years, so an annual refresh is enough — see
`refresh_path()` for where the file lives and `bio_toolkit.clients.hgnc` for the
live API when a caller genuinely needs newer-than-snapshot data.

    from bio_toolkit.refdata.hgnc_index import resolve_symbol
    resolve_symbol("rhodopsin")     # -> "RHO"
    resolve_symbol("visual pigment")  # -> None
"""

from __future__ import annotations

import csv
import functools
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

# Canonical home: alongside the rest of the gene reference data. The vault copy
# under Ophtalmogenetics/_assets/code/gene-generation/data is the legacy location
# and is still read by unmigrated vault scripts; it is the fallback, not the
# source of truth.
_LAB_TSV = Path("C:/Users/hippo/OneDrive/Documents/Genetics/lab/genes/hgnc_complete_set.txt")
_VAULT_TSV = Path(
    "C:/Users/hippo/OneDrive/Documents/Genetics/Ophtalmogenetics/_assets/code"
    "/gene-generation/data/hgnc_complete_set.txt"
)

# Tier order — lower wins. Splitting on '|' is HGNC's own multi-value convention.
_TIERS = (("symbol", 0), ("prev_symbol", 1), ("alias_symbol", 2),
          ("name", 3), ("prev_name", 4), ("alias_name", 4))

_AMBIGUOUS = object()   # sentinel: key claimed by >1 gene at its best tier


@functools.lru_cache(maxsize=1)
def _default_tsv() -> Path:
    """Which of the two known locations to read. Memoized: the `.exists()` probe
    is a filesystem stat on a OneDrive path, and at ~150 us it would otherwise
    dominate every single resolve_symbol call."""
    return _LAB_TSV if _LAB_TSV.exists() else _VAULT_TSV


def tsv_path() -> Path:
    """Location of the complete-set TSV. Override with HGNC_COMPLETE_SET_PATH."""
    env = os.environ.get("HGNC_COMPLETE_SET_PATH")
    return Path(env) if env else _default_tsv()


def _key(value: str) -> str:
    return (value or "").strip().casefold()


@functools.lru_cache(maxsize=4)
def _index(path_str: str) -> dict[str, str | object]:
    """Build {casefolded name -> approved symbol | _AMBIGUOUS} from the TSV.

    Keyed on the path string so a test that repoints HGNC_COMPLETE_SET_PATH gets
    its own index rather than the previous file's. ~3 s and ~190k keys for the
    full set, paid once per process on first lookup.
    """
    best: dict[str, tuple[int, str | object]] = {}
    with open(path_str, encoding="utf-8", newline="") as fh:
        reader = csv.reader(fh, delimiter="\t")
        header = next(reader, None)
        if not header:
            return {}
        col = {name: i for i, name in enumerate(header)}
        missing = [c for c, _ in _TIERS if c not in col] + \
                  [c for c in ("status",) if c not in col]
        if missing:
            raise ValueError(f"{path_str}: HGNC TSV missing columns {missing}")
        tiers = [(col[c], tier) for c, tier in _TIERS]
        i_symbol, i_status = col["symbol"], col["status"]
        for row in reader:
            if len(row) <= i_status or row[i_status] != "Approved":
                continue                       # withdrawn / phenotype-only entries
            symbol = row[i_symbol]
            if not symbol:
                continue
            for i, tier in tiers:
                for value in row[i].split("|"):
                    k = _key(value)
                    if not k:
                        continue
                    current = best.get(k)
                    if current is None or tier < current[0]:
                        best[k] = (tier, symbol)
                    elif tier == current[0] and current[1] != symbol:
                        best[k] = (tier, _AMBIGUOUS)
    index = {k: v for k, (_, v) in best.items()}
    logger.debug("HGNC index: %d keys from %s", len(index), path_str)
    return index


_active: dict[str, str | object] | None = None


def _active_index() -> dict[str, str | object]:
    """The built index for the configured TSV, resolved ONCE per process.

    Deliberately not re-reading HGNC_COMPLETE_SET_PATH per call: `os.environ.get`
    costs ~9 us here, which would be 20x the actual dict lookup and would put an
    ingest wave's 5000-odd mentions back into measurable time. Call `reset()`
    after changing the env var.
    """
    global _active
    if _active is None:
        _active = _index(str(tsv_path()))
    return _active


def reset() -> None:
    """Drop the built index and the cached path probe.

    Needed only when HGNC_COMPLETE_SET_PATH changes mid-process (tests) or after
    the TSV is refreshed in place by a long-lived process.
    """
    global _active
    _active = None
    _index.cache_clear()
    records.cache_clear()
    _default_tsv.cache_clear()


def resolve_symbol(query: str) -> str | None:
    """Resolve a gene mention to its approved HGNC symbol, or None.

    None means BOTH 'no such gene' and 'ambiguous between genes' — callers treat
    the two identically (unresolved -> review), so they are not distinguished.
    """
    k = _key(query)
    if not k:
        return None
    hit = _active_index().get(k)
    return None if hit is None or hit is _AMBIGUOUS else hit


def is_ambiguous(query: str) -> bool:
    """True when the mention names more than one gene at its best tier.

    Separated from `resolve_symbol` for triage — an ambiguous mention is a
    different review problem from an unrecognised one.
    """
    k = _key(query)
    return bool(k) and _active_index().get(k) is _AMBIGUOUS


@functools.lru_cache(maxsize=4)
def records(path_str: str | None = None) -> dict[str, dict]:
    """{upper(approved symbol) -> full TSV row dict} for callers that need the
    other nomenclature columns (hgnc_id, ensembl_gene_id, uniprot_ids, ...).

    This is the offline equivalent of `clients.hgnc.fetch_hgnc_record`; the TSV
    carries every field that endpoint returns.
    """
    path = Path(path_str) if path_str else tsv_path()
    out: dict[str, dict] = {}
    with open(path, encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh, delimiter="\t"):
            symbol = str(row.get("symbol") or "").upper()
            if symbol and symbol != "NAN":
                out[symbol] = dict(row)
    return out


def stats() -> dict:
    """Index shape — useful when auditing a refreshed TSV."""
    index = _active_index()
    ambiguous = sum(1 for v in index.values() if v is _AMBIGUOUS)
    return {"path": str(tsv_path()), "keys": len(index),
            "resolvable": len(index) - ambiguous, "ambiguous": ambiguous}
