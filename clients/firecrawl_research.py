"""Firecrawl Research index client — semantic paper search + passage reads.

https://docs.firecrawl.dev/features/research

A ~43M-abstract index over PubMed, PMC, bioRxiv/medRxiv and arXiv, exposing
three things the existing clients do not:

- **semantic** ranked search (OpenAlex/PubMed here are lexical/boolean),
- **passage-level reads** of full text for a paper you do not hold locally,
- **intent-steered** citation expansion (`similar` / `citers` / `references`).

Complements, never replaces, `openalex.py`: OpenAlex stays the canonical source
for `papers.openalex_id` and the `citations` table. Records produced here carry
`source="firecrawl"`.

Behaviours established by probing the live API (2026-08-14) — they are not in
the docs and they shape the method signatures:

1. **Paper ids must be URL-encoded.** `doi:10.1016/j.heliyon.2024.e27052` has
   slashes that otherwise split the path and 404. `_encode_id` handles it.
   Accepted forms: `pmid:`, `pmcid:`, `doi:`, `arxiv:`, or a bare `paperId`.
2. **`from`/`to` are POST-filters over the ranked top-k, not pre-filters.**
   Same query, window 2023–2024: k=3 -> 1 hit, k=100 -> 57. So a date-filtered
   search must over-fetch; `search_papers` does that automatically via
   `oversample` and truncates back to `k`.
3. **`categories` and `authors` returned 0 results for every value tried**
   (`pubmed`, `medrxiv`, `biorxiv`, `arxiv`, an author surname). Treated as
   unsupported and deliberately not exposed — filter client-side instead.
4. **Abstracts come back truncated** (~300 chars, trailing "…") in both search
   and inspect responses. Fine for ranking/triage, NOT a substitute for the
   real abstract — re-fetch from PubMed/OpenAlex before storing as text.
5. **Passages are arXiv-only in practice.** Measured by
   `literature/facts/scripts/probe_firecrawl.py` on 2026-08-14: 18/20 of our
   corpus papers resolve in the index, 0 of those 18 return any passage; 0/4
   bioRxiv/medRxiv DOIs return passages; 4/4 arXiv papers do. Coverage of our
   literature is therefore metadata-only. See `read_passages`.

Dates are `YYYY-MM-DD`; anything else is a 400.
"""

import logging
import time
from urllib.parse import quote

import requests

from bio_toolkit.config import firecrawl_api_key
from bio_toolkit.util.retry import retry_on_failure

logger = logging.getLogger(__name__)

BASE_URL = "https://api.firecrawl.dev/v2"

# Ranked-similarity modes for find_related().
RELATED_MODES = ("similar", "citers", "references")

# Id prefixes the index resolves; anything else is assumed to be a bare paperId.
ID_PREFIXES = ("pmid:", "pmcid:", "doi:", "arxiv:")


def _encode_id(paper_id: str) -> str:
    """Percent-encode a paper id for use as a path segment.

    DOIs contain '/' and would otherwise break the route (observed: 404 with an
    Express "Cannot GET" HTML body, not a JSON error).
    """
    return quote(str(paper_id).strip(), safe="")


class FirecrawlResearchClient:
    """Client for the Firecrawl research endpoints."""

    def __init__(
        self,
        api_key: str | None = None,
        delay: float = 0.1,
        timeout: int = 60,
    ):
        self.session = requests.Session()
        self.delay = delay
        self.timeout = timeout
        # Optional: the index answers unauthenticated requests at a lower rate
        # limit, so a missing key degrades throughput rather than failing.
        key = firecrawl_api_key() if api_key is None else api_key
        if key:
            self.session.headers["Authorization"] = f"Bearer {key}"
        else:
            logger.warning(
                "No Firecrawl API key configured — running on the anonymous "
                "rate tier. Set FIRECRAWL_API_KEY or create "
                "tools/config/firecrawl_api_key.secret."
            )
        self.session.headers["User-Agent"] = "bio_toolkit/firecrawl-research"
        self._failed_requests = 0

    @property
    def failed_request_count(self) -> int:
        return self._failed_requests

    # ------------------------------------------------------------------
    # Low-level HTTP
    # ------------------------------------------------------------------

    @retry_on_failure(max_retries=2, base_delay=1.0)
    def _request(self, url: str, params: dict) -> requests.Response:
        """Single GET, retried on transient connection errors.

        Returns the raw Response so _get() can branch on status itself (404 ->
        None, 429 -> explicit backoff) rather than letting the decorator retry.
        """
        return self.session.get(url, params=params, timeout=self.timeout)

    def _get(self, endpoint: str, params: dict | None = None) -> dict | None:
        """GET {BASE_URL}{endpoint}; returns parsed JSON, or None on failure.

        None means "no usable answer" for every reason (404, exhausted retries,
        non-JSON body) — callers must not distinguish "missing" from "broken"
        on the return value alone; check failed_request_count for the latter.
        """
        url = f"{BASE_URL}{endpoint}"
        attempt = 0
        rate_limit_waits = 0
        while attempt < 3:
            try:
                resp = self._request(url, params or {})
                if resp.status_code == 429:
                    rate_limit_waits += 1
                    if rate_limit_waits > 5:
                        logger.error("Firecrawl rate limited too many times, giving up")
                        self._failed_requests += 1
                        return None
                    wait = 2 ** rate_limit_waits
                    logger.warning(
                        f"Firecrawl rate limited (429), waiting {wait}s "
                        f"(retry {rate_limit_waits}/5)"
                    )
                    time.sleep(wait)
                    continue  # Do NOT increment attempt
                if resp.status_code == 404:
                    return None
                resp.raise_for_status()
                time.sleep(self.delay)
                try:
                    return resp.json()
                except ValueError:
                    # Unknown routes answer with an HTML error page, not JSON.
                    logger.error(f"Firecrawl returned non-JSON for {endpoint}")
                    self._failed_requests += 1
                    return None
            except requests.exceptions.RequestException as e:
                attempt += 1
                if attempt < 3:
                    wait = 2 ** attempt
                    logger.warning(f"Firecrawl request failed ({e}), retrying in {wait}s")
                    time.sleep(wait)
                else:
                    logger.error(f"Firecrawl request failed after 3 attempts: {e}")
                    self._failed_requests += 1
                    return None
        self._failed_requests += 1
        return None

    # ------------------------------------------------------------------
    # Search
    # ------------------------------------------------------------------

    def search_papers(
        self,
        query: str,
        k: int = 20,
        from_date: str | None = None,
        to_date: str | None = None,
        oversample: int = 5,
    ) -> list[dict]:
        """Semantic search over the research index.

        `query` is natural language, not boolean — "ZNF469 variants causing
        brittle cornea syndrome" beats "ZNF469 AND cornea".

        from_date / to_date are YYYY-MM-DD and are applied by the API as a
        post-filter over the ranked top-k. To keep `k` meaningful under a date
        window, the request over-fetches `k * oversample` (capped at 100, the
        largest k that answered) and truncates. Set oversample=1 to opt out.

        Returns the raw result dicts: paperId, primaryId, ids{doi,pmid,pmcid},
        title, abstract (TRUNCATED — see module docstring), score.
        """
        if not query:
            return []
        params: dict = {"query": query}
        filtered = bool(from_date or to_date)
        params["k"] = min(k * oversample, 100) if filtered else k
        if from_date:
            params["from"] = from_date
        if to_date:
            params["to"] = to_date

        data = self._get("/search/research/papers", params)
        results = (data or {}).get("results", []) or []
        if filtered and len(results) < k:
            logger.info(
                f"Firecrawl date-filtered search returned {len(results)} < k={k} "
                f"(post-filter over top-{params['k']}); widen the window or raise "
                f"oversample for more"
            )
        logger.info(f"Firecrawl search '{query[:60]}': {len(results)} results")
        return results[:k]

    # ------------------------------------------------------------------
    # Inspect / read
    # ------------------------------------------------------------------

    def get_paper(self, paper_id: str) -> dict | None:
        """Fetch metadata for one paper. None if the index does not hold it.

        `paper_id` may be `pmid:…`, `pmcid:…`, `doi:…`, `arxiv:…` or a bare
        canonical paperId. Returns the inner `paper` object: paperId, title,
        abstract (truncated), authors (one comma-joined STRING, not a list),
        ids{}, createdDate, updateDate.
        """
        data = self._get(f"/search/research/papers/{_encode_id(paper_id)}")
        return (data or {}).get("paper")

    def read_passages(self, paper_id: str, query: str, k: int = 5) -> list[dict]:
        """Retrieve full-text passages from one paper that answer `query`.

        Returns passage dicts ({text, score}), or [] when the index holds no
        full text for the paper.

        COVERAGE WARNING: [] is the normal answer for PubMed/PMC/bioRxiv ids —
        it means "no indexed full text", NOT "the paper does not say that".
        Conflating the two would silently poison a provenance chase, so callers
        must branch on emptiness explicitly rather than treating [] as evidence
        of absence. Re-run `literature/facts/scripts/probe_firecrawl.py` before
        building on this method; it reports the current biomedical hit rate
        (0/18 when last measured).
        """
        if not query:
            raise ValueError("read_passages requires a query — omit it and the "
                             "endpoint returns metadata only, with no passages.")
        data = self._get(
            f"/search/research/papers/{_encode_id(paper_id)}",
            {"query": query, "k": k},
        )
        return (data or {}).get("passages", []) or []

    def find_related(
        self,
        paper_id: str,
        intent: str | None = None,
        mode: str = "similar",
        k: int = 20,
    ) -> list[dict]:
        """Find papers related to `paper_id`, ranked against `intent`.

        mode: 'similar' (semantic neighbours) | 'citers' (forward citations) |
        'references' (backward). `intent` is a natural-language description of
        what you are looking for and re-ranks the neighbourhood — passing the
        claim text is what makes this better than a raw reference list.

        Results carry the search fields plus `signals`
        {structural, semantic, articleRank, seedOverlap}.
        """
        if mode not in RELATED_MODES:
            raise ValueError(f"mode must be one of {RELATED_MODES}, got {mode!r}")
        params: dict = {"mode": mode, "k": k}
        if intent:
            params["intent"] = intent
        data = self._get(
            f"/search/research/papers/{_encode_id(paper_id)}/similar", params
        )
        results = (data or {}).get("results", []) or []
        logger.info(f"Firecrawl {mode} for {paper_id}: {len(results)} results")
        return results

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _first_id(result: dict, key: str) -> str:
        """First value of result['ids'][key] — the index stores id lists.

        A work can carry several DOIs (e.g. a preprint DOI plus the journal
        one); the first is the primary.
        """
        ids = (result.get("ids") or {}).get(key) or []
        if isinstance(ids, str):
            return ids
        return ids[0] if ids else ""

    @classmethod
    def extract_pmid(cls, result: dict) -> str | None:
        return cls._first_id(result, "pmid") or None

    @classmethod
    def extract_doi(cls, result: dict) -> str | None:
        doi = cls._first_id(result, "doi")
        return doi.replace("https://doi.org/", "").lower() or None

    @classmethod
    def result_to_record(cls, result: dict) -> dict:
        """Flatten a search/related result to the shared raw-record shape.

        Deliberately key-compatible with `OpenAlexClient.work_to_record` where
        the fields overlap (pmid, doi, title, abstract), so candidates from both
        sources dedupe against each other without a translation layer. Fields
        the index does not carry (authors as tuples, journal, year, MeSH) are
        absent rather than empty — fill them from OpenAlex/PubMed before writing
        to the facts store.
        """
        paper = result.get("paper") or result       # accept an inspect response too
        return {
            "pmid": cls.extract_pmid(paper) or "",
            "doi": cls.extract_doi(paper) or "",
            "pmcid": cls._first_id(paper, "pmcid"),
            "title": paper.get("title", "") or "",
            "abstract_truncated": paper.get("abstract", "") or "",
            "firecrawl_paper_id": paper.get("paperId", ""),
            "primary_id": paper.get("primaryId", ""),
            "score": result.get("score"),
            "signals": result.get("signals"),
            "source": "firecrawl",
        }
