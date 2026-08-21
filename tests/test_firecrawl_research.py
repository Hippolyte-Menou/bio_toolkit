"""Unit tests for bio_toolkit.clients.firecrawl_research. HTTP mocked, no network."""

from unittest.mock import patch

import pytest

from bio_toolkit.clients.firecrawl_research import (
    FirecrawlResearchClient,
    _encode_id,
)


def _client() -> FirecrawlResearchClient:
    # api_key="" -> no Authorization header, no secret-file read in tests
    return FirecrawlResearchClient(api_key="", delay=0)


def _result(pmid="38439828", doi="10.1016/j.heliyon.2024.e27052", **extra):
    return {
        "paperId": "1347462922046294126",
        "primaryId": f"pmid:{pmid}",
        "ids": {"doi": [doi], "pmid": [pmid], "pmcid": ["PMC10909740"]},
        "title": "Variants in the ZNF469 gene",
        "abstract": "Background: Brittle cornea syndrome...",
        "score": 0.96,
        **extra,
    }


# --- pure helpers ---

def test_encode_id_escapes_doi_slashes():
    # A raw DOI splits the URL path and 404s; the slash must survive as %2F.
    assert _encode_id("doi:10.1016/j.heliyon.2024.e27052") == (
        "doi%3A10.1016%2Fj.heliyon.2024.e27052"
    )
    assert _encode_id(" pmid:123 ") == "pmid%3A123"


def test_extract_ids_take_first_of_list():
    r = _result()
    assert FirecrawlResearchClient.extract_pmid(r) == "38439828"
    assert FirecrawlResearchClient.extract_doi(r) == "10.1016/j.heliyon.2024.e27052"
    assert FirecrawlResearchClient.extract_pmid({"ids": {}}) is None


def test_extract_doi_normalises_url_and_case():
    r = {"ids": {"doi": ["https://doi.org/10.1016/J.Heliyon"]}}
    assert FirecrawlResearchClient.extract_doi(r) == "10.1016/j.heliyon"


def test_result_to_record_shape_matches_openalex_keys():
    rec = FirecrawlResearchClient.result_to_record(_result())
    # pmid/doi/title are the keys OpenAlexClient.work_to_record also emits, so
    # candidates from both sources dedupe without translation.
    assert rec["pmid"] == "38439828"
    assert rec["doi"] == "10.1016/j.heliyon.2024.e27052"
    assert rec["title"] == "Variants in the ZNF469 gene"
    assert rec["source"] == "firecrawl"
    # the index's abstract is truncated -- it must never masquerade as 'abstract'
    assert "abstract" not in rec
    assert rec["abstract_truncated"].startswith("Background:")


def test_result_to_record_accepts_an_inspect_response():
    rec = FirecrawlResearchClient.result_to_record({"paper": _result()})
    assert rec["pmid"] == "38439828"


# --- search ---

def test_search_papers_passes_k_through_when_unfiltered():
    client = _client()
    with patch.object(FirecrawlResearchClient, "_get", return_value={"results": [_result()]}) as m:
        client.search_papers("brittle cornea", k=7)
    assert m.call_args.args[1] == {"query": "brittle cornea", "k": 7}


def test_search_papers_oversamples_and_truncates_when_date_filtered():
    """from/to are API-side POST-filters over the ranked top-k, so a filtered
    search must over-fetch or it silently returns far fewer than k."""
    client = _client()
    page = {"results": [_result(pmid=str(i)) for i in range(30)]}
    with patch.object(FirecrawlResearchClient, "_get", return_value=page) as m:
        out = client.search_papers("keratoconus", k=5, from_date="2023-01-01")
    assert m.call_args.args[1]["k"] == 25          # 5 * default oversample
    assert m.call_args.args[1]["from"] == "2023-01-01"
    assert len(out) == 5                            # truncated back to k


def test_search_papers_caps_oversample_at_100():
    client = _client()
    with patch.object(FirecrawlResearchClient, "_get", return_value={"results": []}) as m:
        client.search_papers("x", k=50, to_date="2026-01-01")
    assert m.call_args.args[1]["k"] == 100


def test_search_papers_empty_query_short_circuits():
    client = _client()
    with patch.object(FirecrawlResearchClient, "_get") as m:
        assert client.search_papers("") == []
    m.assert_not_called()


# --- inspect / read ---

def test_get_paper_unwraps_and_returns_none_when_absent():
    client = _client()
    with patch.object(FirecrawlResearchClient, "_get", return_value={"paper": _result()}):
        assert client.get_paper("pmid:38439828")["title"] == "Variants in the ZNF469 gene"
    with patch.object(FirecrawlResearchClient, "_get", return_value=None):
        assert client.get_paper("pmid:999999999") is None


def test_read_passages_returns_empty_list_for_biomedical_ids():
    """The live index answers PubMed/PMC/bioRxiv ids with passages: [].
    [] must mean 'no indexed full text', never 'the paper is silent on this'."""
    client = _client()
    payload = {"paper": _result(), "passages": [], "query": "q"}
    with patch.object(FirecrawlResearchClient, "_get", return_value=payload):
        assert client.read_passages("pmid:38439828", "does it segregate?") == []


def test_read_passages_requires_a_query():
    # Without ?query= the endpoint returns metadata only -- a silent no-op.
    with pytest.raises(ValueError, match="requires a query"):
        _client().read_passages("arxiv:2005.14165", "")


def test_read_passages_sends_query_and_k():
    client = _client()
    with patch.object(
        FirecrawlResearchClient, "_get", return_value={"passages": [{"text": "t", "score": 0.1}]}
    ) as m:
        out = client.read_passages("arxiv:2005.14165", "main finding", k=3)
    assert out == [{"text": "t", "score": 0.1}]
    assert m.call_args.args[0] == "/search/research/papers/arxiv%3A2005.14165"
    assert m.call_args.args[1] == {"query": "main finding", "k": 3}


# --- related ---

def test_find_related_rejects_unknown_mode():
    with pytest.raises(ValueError, match="mode must be one of"):
        _client().find_related("pmid:1", mode="backward")


@pytest.mark.parametrize("mode", ["similar", "citers", "references"])
def test_find_related_builds_similar_route(mode):
    client = _client()
    with patch.object(FirecrawlResearchClient, "_get", return_value={"results": [_result()]}) as m:
        out = client.find_related("pmid:38439828", intent="ZNF469 cornea", mode=mode, k=4)
    assert len(out) == 1
    assert m.call_args.args[0] == "/search/research/papers/pmid%3A38439828/similar"
    assert m.call_args.args[1] == {"mode": mode, "k": 4, "intent": "ZNF469 cornea"}


def test_find_related_omits_intent_when_absent():
    client = _client()
    with patch.object(FirecrawlResearchClient, "_get", return_value={"results": []}) as m:
        client.find_related("pmid:1")
    assert "intent" not in m.call_args.args[1]


# --- transport ---

def test_get_returns_none_on_404():
    client = _client()
    resp = type("R", (), {"status_code": 404, "headers": {}})()
    with patch.object(FirecrawlResearchClient, "_request", return_value=resp):
        assert client._get("/search/research/papers/pmid%3A0") is None
    assert client.failed_request_count == 0      # missing != broken


def test_get_counts_non_json_body_as_failure():
    """Unknown routes answer with an HTML error page; that is a bug on our side,
    so it must show up in failed_request_count rather than looking like a miss."""
    class R:
        status_code = 200
        headers: dict = {}

        def raise_for_status(self):
            pass

        def json(self):
            raise ValueError("not json")

    client = _client()
    with patch.object(FirecrawlResearchClient, "_request", return_value=R()):
        assert client._get("/bogus") is None
    assert client.failed_request_count == 1
