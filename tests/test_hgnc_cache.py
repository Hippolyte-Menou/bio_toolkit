import pytest

from bio_toolkit.clients import hgnc_cache


@pytest.fixture(autouse=True)
def tmp_cache(tmp_path, monkeypatch):
    """Point the cache at a throwaway file (and reset the module connection)."""
    monkeypatch.setenv("HGNC_SYMBOL_CACHE_PATH", str(tmp_path / "c.sqlite"))
    hgnc_cache._conn = None
    hgnc_cache._conn_path = None
    yield
    if hgnc_cache._conn is not None:
        hgnc_cache._conn.close()
    hgnc_cache._conn = None
    hgnc_cache._conn_path = None


def _counting(monkeypatch, answers):
    calls = []

    def fake(query):
        calls.append(query)
        return answers.get(query)

    monkeypatch.setattr(hgnc_cache, "resolve_symbol", fake)
    return calls


def test_hit_is_fetched_once_then_cached(monkeypatch):
    calls = _counting(monkeypatch, {"rhodopsin": "RHO"})
    assert hgnc_cache.resolve_symbol_cached("rhodopsin") == "RHO"
    assert hgnc_cache.resolve_symbol_cached("rhodopsin") == "RHO"
    assert calls == ["rhodopsin"]


def test_miss_is_cached_too(monkeypatch):
    # The whole point: a non-gene phrase costs ~10 s at HGNC and never resolves.
    calls = _counting(monkeypatch, {})
    assert hgnc_cache.resolve_symbol_cached("visual pigment") is None
    assert hgnc_cache.resolve_symbol_cached("visual pigment") is None
    assert calls == ["visual pigment"]


def test_lookup_distinguishes_cached_miss_from_unknown(monkeypatch):
    _counting(monkeypatch, {})
    assert hgnc_cache.lookup("nope") == (False, None)
    hgnc_cache.resolve_symbol_cached("nope")
    assert hgnc_cache.lookup("nope") == (True, None)


def test_key_is_case_and_space_insensitive(monkeypatch):
    calls = _counting(monkeypatch, {"RHO": "RHO"})
    assert hgnc_cache.resolve_symbol_cached("RHO") == "RHO"
    assert hgnc_cache.resolve_symbol_cached("  rho ") == "RHO"
    assert calls == ["RHO"]


def test_network_failure_is_not_cached(monkeypatch):
    def boom(query):
        raise RuntimeError("connection reset")

    monkeypatch.setattr(hgnc_cache, "resolve_symbol", boom)
    assert hgnc_cache.resolve_symbol_cached("RHO") is None
    assert hgnc_cache.lookup("RHO") == (False, None)   # transient error not poisoned in

    calls = _counting(monkeypatch, {"RHO": "RHO"})
    assert hgnc_cache.resolve_symbol_cached("RHO") == "RHO"
    assert calls == ["RHO"]


def test_cache_persists_across_connections(monkeypatch):
    calls = _counting(monkeypatch, {"MYOC": "MYOC"})
    hgnc_cache.resolve_symbol_cached("MYOC")
    hgnc_cache._conn.close()                    # simulate the script exiting
    hgnc_cache._conn = None
    hgnc_cache._conn_path = None
    assert hgnc_cache.resolve_symbol_cached("MYOC") == "MYOC"
    assert calls == ["MYOC"]


def test_seed_warms_without_network_and_does_not_overwrite(monkeypatch):
    calls = _counting(monkeypatch, {"ABCA4": "SHOULD-NOT-BE-USED"})
    assert hgnc_cache.seed([("ABCA4", "ABCA4"), ("", "X")]) == 1
    assert hgnc_cache.resolve_symbol_cached("ABCA4") == "ABCA4"
    assert calls == []
    hgnc_cache.seed([("ABCA4", "OTHER")])
    assert hgnc_cache.resolve_symbol_cached("ABCA4") == "ABCA4"


def test_forget_forces_refetch(monkeypatch):
    calls = _counting(monkeypatch, {"RHO": "RHO"})
    hgnc_cache.resolve_symbol_cached("RHO")
    hgnc_cache.forget("RHO")
    hgnc_cache.resolve_symbol_cached("RHO")
    assert calls == ["RHO", "RHO"]


def test_stats(monkeypatch):
    _counting(monkeypatch, {"RHO": "RHO"})
    hgnc_cache.resolve_symbol_cached("RHO")
    hgnc_cache.resolve_symbol_cached("not a gene")
    assert hgnc_cache.stats() == {"total": 2, "resolved": 1, "misses": 1}


def test_empty_query_never_touches_network(monkeypatch):
    calls = _counting(monkeypatch, {})
    assert hgnc_cache.resolve_symbol_cached("   ") is None
    assert calls == []
