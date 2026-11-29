"""
Zotero group-library WRITE client (thin).

A self-contained subset of the zotero-bot's ZoteroGroupClient — just the pieces
assess-genes' write-back needs — so assess-genes depends only on bio_toolkit,
not on the nested zotero-bot repo. Group-sink only: writes go to the machine
group (ZOTERO_GROUP_ID), never the hand-curated personal library.

Dedup is against ACTIVE + TRASHED identifiers, so a paper the user deliberately
deleted is never re-added. Credentials come from bio_toolkit.config.

Requires the optional `pyzotero` dependency (`pip install -e ".[zotero]"` in tools/).
"""

from __future__ import annotations

import json
import re
import time
import logging
from dataclasses import dataclass

from pyzotero import zotero

from bio_toolkit import config
from bio_toolkit.util.cache import zotero_index_path

logger = logging.getLogger(__name__)

_PMID_RE = re.compile(r"(?:pmid|pubmed\s*id)\s*:?\s*(\d+)", re.IGNORECASE)
_PUBMED_URL_RE = re.compile(r"(?:pubmed\.ncbi\.nlm\.nih\.gov|ncbi\.nlm\.nih\.gov/pubmed)/(\d+)")
_DOI_TEXT_RE = re.compile(r"doi\s*:?\s*(10\.\S+)", re.IGNORECASE)
_DOI_URL_RE = re.compile(r"doi\.org/(10\.\S+)")
_TYPE_TAG_MAP = {"review": "review", "editorial": "editorial",
                 "letter": "letter", "erratum": "erratum"}

# Upper bound on pages for _all(). 2000 * 100 = 200k items, far above the
# ~24k-item group library; guards against an endpoint that never short-pages.
_ALL_MAX_PAGES = 2000


@dataclass(frozen=True)
class DedupBaseline:
    """Identifiers already represented in the group library (active + trashed)."""
    pmid_to_key: dict
    doi_to_key: dict
    trashed_pmids: frozenset = frozenset()
    trashed_dois: frozenset = frozenset()
    library_size: int = 0

    @property
    def existing_pmids(self) -> set:
        return set(self.pmid_to_key) | set(self.trashed_pmids)

    @property
    def existing_dois(self) -> set:
        return set(self.doi_to_key) | set(self.trashed_dois)


def _extract_pmid(data: dict) -> str:
    """Bare PMID from a Zotero item's ``data``, or "".

    Source order and patterns match zotero-bot's genebot/identifiers.py, which is the
    canonical rule set shared by dedup, PDF fetching and the audit bot. Kept in step
    deliberately: bio_toolkit cannot import from the nested zotero-bot repo (the
    dependency runs the other way), so the rules are mirrored, not shared. Every
    source below is a FALLBACK — a fuller search can only find more identifiers,
    which for dedup means fewer duplicates.
    """
    for field in ("extra", "url"):
        text = data.get(field, "") or ""
        if not text:
            continue
        m = _PMID_RE.search(text) if field == "extra" else None
        if m:
            return m.group(1)
        m = _PUBMED_URL_RE.search(text)
        if m:
            return m.group(1)
    extra = data.get("extra", "") or ""
    m = _PUBMED_URL_RE.search(extra)
    return m.group(1) if m else ""


def _extract_doi(data: dict) -> str:
    """Bare lowercase DOI from a Zotero item's ``data``, or "". See _extract_pmid."""
    raw = (data.get("DOI", "") or "").strip()
    if not raw:
        m = _DOI_TEXT_RE.search(data.get("extra", "") or "")
        raw = m.group(1) if m else ""
    if not raw:
        m = _DOI_URL_RE.search(data.get("url", "") or "")
        raw = m.group(1) if m else ""
    return (raw.replace("https://doi.org/", "")
               .replace("http://doi.org/", "").strip().lower())


class ZoteroWriter:
    def __init__(self, group_id: str | None = None, api_key: str | None = None,
                 delay: float = 1.0):
        gid = group_id or config.ZOTERO_GROUP_ID
        key = api_key or config.zotero_api_key()
        self.zot = zotero.Zotero(gid, "group", key)
        self.delay = delay
        self._collection_cache: dict[tuple[str, str | None], str] = {}

    # --- baseline -----------------------------------------------------------

    def _all(self, method, **kw) -> list[dict]:
        """Paginate a listing endpoint (100/page), bounded by _ALL_MAX_PAGES."""
        out: list[dict] = []
        start = 0
        for _ in range(_ALL_MAX_PAGES):
            page = method(limit=100, start=start, **kw)
            out.extend(page)
            if len(page) < 100:
                break
            start += 100
        else:
            logger.warning("_all hit the %d-page cap; results truncated at %d items",
                           _ALL_MAX_PAGES, len(out))
        return out

    def get_dedup_baseline(self, *, include_trashed: bool = True) -> DedupBaseline:
        pmid_to_key: dict[str, str] = {}
        doi_to_key: dict[str, str] = {}
        active = self._all(self.zot.items, itemType="-attachment")
        for it in active:
            data = it.get("data", {})
            key = data.get("key", "")
            pmid, doi = _extract_pmid(data), _extract_doi(data)
            if pmid and key:
                pmid_to_key[pmid] = key
            if doi and key:
                doi_to_key[doi] = key
        trashed_pmids: set[str] = set()
        trashed_dois: set[str] = set()
        if include_trashed:
            for it in self._all(self.zot.trash):
                data = it.get("data", {})
                p, d = _extract_pmid(data), _extract_doi(data)
                if p:
                    trashed_pmids.add(p)
                if d:
                    trashed_dois.add(d)
        return DedupBaseline(
            pmid_to_key=pmid_to_key, doi_to_key=doi_to_key,
            trashed_pmids=frozenset(trashed_pmids), trashed_dois=frozenset(trashed_dois),
            library_size=len(active),
        )

    # --- read: citekey -> metadata -----------------------------------------
    def citekey_index(self, *, use_cache: bool = True,
                      max_age_hours: float = 24.0) -> dict[str, dict]:
        """{citationKey: {doi, pmid, title, year, journal}} for the whole group library.

        The corpus PDFs are named `<citationKey>.pdf` by zotero-bot's
        export_group_pdfs, so the citation key is an EXACT join between a file on disk
        and its Zotero record — and that record already holds the DOI/PMID the bot got
        from OpenAlex when it added the paper. Anything downstream that re-derives
        those identifiers from the converted markdown is reconstructing, from OCR, data
        that exists upstream in structured form.

        A full sweep is ~275 requests / ~23 min against a 27k-item library, so the
        result is cached on disk and reused for `max_age_hours`. Pass use_cache=False
        to force a refresh after the bot has added papers.
        """
        cache = zotero_index_path()
        if use_cache and cache.exists():
            age_h = (time.time() - cache.stat().st_mtime) / 3600.0
            if age_h < max_age_hours:
                try:
                    idx = json.loads(cache.read_text(encoding="utf-8"))
                    logger.info("zotero citekey index: %d keys from cache (%.1fh old)",
                                len(idx), age_h)
                    return idx
                except (OSError, json.JSONDecodeError):
                    logger.warning("zotero index cache unreadable; refetching")

        idx: dict[str, dict] = {}
        for it in self._all(self.zot.items, itemType="-attachment"):
            data = it.get("data", {})
            ck = (data.get("citationKey") or "").strip()
            if not ck:
                continue
            date = (data.get("date") or "").strip()
            m = re.search(r"(1[5-9]\d{2}|20\d{2})", date)
            idx[ck] = {"doi": _extract_doi(data), "pmid": _extract_pmid(data),
                       "title": data.get("title", "") or "",
                       "year": int(m.group(1)) if m else None,
                       "journal": data.get("publicationTitle", "") or "",
                       "zotero_key": data.get("key", "")}
        logger.info("zotero citekey index: %d keys fetched", len(idx))
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(idx, ensure_ascii=False), encoding="utf-8")
        except OSError as e:                    # a cache we cannot write is not fatal
            logger.warning("could not write zotero index cache: %s", e)
        return idx


    # --- collections --------------------------------------------------------

    def _load_collection_cache(self) -> None:
        self._collection_cache = {}
        for c in self.zot.everything(self.zot.collections()):
            name = c["data"]["name"]
            parent = c["data"].get("parentCollection") or None
            self._collection_cache[(name, parent)] = c["data"]["key"]

    def get_or_create_collection(self, name: str, parent_key: str | None = None) -> str:
        if not self._collection_cache:
            self._load_collection_cache()
        ck = (name, parent_key)
        if ck in self._collection_cache:
            return self._collection_cache[ck]
        payload: dict = {"name": name}
        if parent_key:
            payload["parentCollection"] = parent_key
        resp = self.zot.create_collections([payload])
        if not resp.get("successful"):
            raise RuntimeError(f"Failed to create collection '{name}': {resp}")
        key = list(resp["successful"].values())[0]["data"]["key"]
        self._collection_cache[ck] = key
        logger.info("Created Zotero collection '%s' -> %s", name, key)
        return key

    # --- items --------------------------------------------------------------

    def get_collection_pmids(self, collection_key: str) -> list[str]:
        pmids: list[str] = []
        for it in self._all(lambda **kw: self.zot.collection_items(collection_key, **kw),
                            itemType="-attachment"):
            pmid = _extract_pmid(it.get("data", {}))
            if pmid:
                pmids.append(pmid)
        return pmids

    def add_papers(self, records: list[dict], collection_key: str | None = None,
                   gene_symbol: str | None = None, extra_tags: list[str] | None = None,
                   source_tag: str = "source:assess-genes") -> dict:
        """Create journalArticle items in batches of 50. Records are work_to_record shape."""
        stats = {"added": 0, "failed": 0, "skipped_no_data": 0, "pmid_to_key": {}}
        items: list[dict] = []
        ordered_pmids: list[str] = []
        for r in records:
            if not r.get("title"):
                stats["skipped_no_data"] += 1
                continue
            tags: list[str] = []
            if gene_symbol:
                tags.append(gene_symbol)
            for pt in r.get("publication_type", []):
                if pt in _TYPE_TAG_MAP:
                    tags.append(_TYPE_TAG_MAP[pt])
            if extra_tags:
                tags.extend(extra_tags)
            if source_tag:
                tags.append(source_tag)
            tags.extend(r.get("mesh_terms", []))
            seen: set[str] = set()
            uniq = [{"tag": t} for t in tags if not (t in seen or seen.add(t))]
            item = {
                "itemType": "journalArticle",
                "title": r["title"],
                "abstractNote": r.get("abstract", ""),
                "publicationTitle": r.get("journal", ""),
                "journalAbbreviation": r.get("journal_abbr", ""),
                "volume": r.get("volume", ""), "issue": r.get("issue", ""),
                "pages": r.get("pages", ""), "date": r.get("date_published", ""),
                "DOI": r.get("doi", ""),
                "url": (f"https://pubmed.ncbi.nlm.nih.gov/{r['pmid']}/" if r.get("pmid") else ""),
                "extra": (f"PMID: {r['pmid']}" if r.get("pmid") else ""),
                "creators": [{"creatorType": "author", "firstName": a[0], "lastName": a[1]}
                             for a in r.get("authors", [])
                             if isinstance(a, (tuple, list)) and len(a) >= 2],
                "tags": uniq,
            }
            if collection_key:
                item["collections"] = [collection_key]
            items.append(item)
            ordered_pmids.append(r.get("pmid") or "")

        for i in range(0, len(items), 50):
            batch = items[i:i + 50]
            try:
                resp = self.zot.create_items(batch)
                stats["added"] += len(resp.get("successful", {}))
                stats["failed"] += len(resp.get("failed", {}))
                for idx_str, item_data in resp.get("successful", {}).items():
                    key = item_data.get("data", {}).get("key", "")
                    pmid = ordered_pmids[i + int(idx_str)]
                    if key and pmid:
                        stats["pmid_to_key"][pmid] = key
            except Exception as e:  # noqa: BLE001 - defer batch to next run
                logger.error("Zotero batch upload failed: %s", e)
                stats["failed"] += len(batch)
            time.sleep(self.delay)
        return stats

    def verify_upload(self, collection_key: str, expected_pmids: set[str],
                      label: str = "") -> set[str]:
        if not expected_pmids:
            return set()
        actual = set(self.get_collection_pmids(collection_key))
        missing = expected_pmids - actual
        if missing:
            logger.warning("%sverify_upload: %d/%d PMIDs missing: %s",
                           f"{label}: " if label else "", len(missing),
                           len(expected_pmids), sorted(missing))
        return missing
