"""Persistent HGNC symbol-resolution cache.

`hgnc.resolve_symbol` is a live REST call and rest.genenames.org is slow: ~3 s
for an already-approved symbol (one round trip), ~7 s for an alias and ~10 s for
a non-gene string (three round trips — fetch, search, fetch). `ingest_facts.py`
resolves every `gene` entity serially while holding the write lock, so a wave
spent minutes re-learning the same few hundred genes, and re-paying the 10 s
miss on the same non-gene phrases, on every single fire.

This module memoizes the mapping on disk so that cost is paid once, ever.
MISSES ARE CACHED TOO — they are the expensive case and they never resolve.

Disease-blind gene API data, so it lives with the rest of that cache
(`gene_cache_dir()/hgnc_symbol_cache.sqlite`), NOT in the fact store: ingest
holds a write transaction on facts.sqlite throughout, and a second connection to
that file would deadlock. Its own file also means every caller of
`resolve_symbol_cached` shares one cache, not just the facts pipeline.

    from bio_toolkit.clients.hgnc_cache import resolve_symbol_cached
    symbol = resolve_symbol_cached("rhodopsin")     # -> "RHO"

Entries never expire: HGNC nomenclature changes on a scale of years, and a stale
symbol is a far cheaper error than a 10 s stall per mention. Use `forget()` or
delete the file to re-resolve.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from pathlib import Path

from bio_toolkit.clients.hgnc import resolve_symbol
from bio_toolkit.util.cache import gene_cache_dir

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS hgnc_symbol_cache (
    query      TEXT PRIMARY KEY,   -- casefolded raw mention as the caller passed it
    symbol     TEXT,               -- approved HGNC symbol, or NULL for a cached miss
    fetched_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

_lock = threading.Lock()
_conn: sqlite3.Connection | None = None
_conn_path: Path | None = None


def cache_path() -> Path:
    """Location of the cache file. Override with HGNC_SYMBOL_CACHE_PATH."""
    env = os.environ.get("HGNC_SYMBOL_CACHE_PATH")
    return Path(env) if env else gene_cache_dir() / "hgnc_symbol_cache.sqlite"


def _connect() -> sqlite3.Connection:
    """Open (once) the cache connection, creating the file and schema if needed.

    Re-opens when cache_path() changes so a test that repoints the env var mid-
    process is not served the previous file's connection.
    """
    global _conn, _conn_path
    path = cache_path()
    if _conn is not None and _conn_path == path:
        return _conn
    if _conn is not None:
        _conn.close()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.executescript(_SCHEMA)
    conn.commit()
    _conn, _conn_path = conn, path
    return conn


def _key(query: str) -> str:
    return (query or "").strip().casefold()


def lookup(query: str) -> tuple[bool, str | None]:
    """Return (hit, symbol). `hit` distinguishes a cached miss (True, None) from
    an unknown query (False, None) — without it every non-gene phrase would be
    re-fetched forever, which is exactly the cost this cache exists to remove."""
    key = _key(query)
    if not key:
        return False, None
    with _lock:
        row = _connect().execute(
            "SELECT symbol FROM hgnc_symbol_cache WHERE query = ?", (key,)
        ).fetchone()
    return (True, row[0]) if row is not None else (False, None)


def remember(query: str, symbol: str | None) -> None:
    """Record a resolution (or a miss) for `query`."""
    key = _key(query)
    if not key:
        return
    with _lock:
        conn = _connect()
        conn.execute(
            "INSERT INTO hgnc_symbol_cache (query, symbol) VALUES (?, ?) "
            "ON CONFLICT(query) DO UPDATE SET symbol = excluded.symbol, "
            "fetched_at = datetime('now')",
            (key, symbol),
        )
        conn.commit()


def forget(query: str) -> None:
    """Drop one entry so the next call re-resolves it against HGNC."""
    key = _key(query)
    if not key:
        return
    with _lock:
        conn = _connect()
        conn.execute("DELETE FROM hgnc_symbol_cache WHERE query = ?", (key,))
        conn.commit()


def resolve_symbol_cached(query: str) -> str | None:
    """`hgnc.resolve_symbol` with a persistent disk cache in front of it.

    A network failure is NOT cached — only an authoritative answer from HGNC is,
    so a transient outage cannot poison the cache with permanent misses.
    """
    if not query or not query.strip():
        return None
    hit, symbol = lookup(query)
    if hit:
        return symbol
    try:
        symbol = resolve_symbol(query)
    except Exception:
        logger.warning("HGNC lookup failed for %r; not caching", query, exc_info=True)
        return None
    remember(query, symbol)
    return symbol


def seed(pairs) -> int:
    """Bulk-load known-good (query, symbol) pairs. Returns the number written.

    Used to warm the cache from resolutions already banked elsewhere (e.g. the
    distinct gene `entity_id`s in the fact store) so the first wave after this
    lands does not re-fetch what is already known.
    """
    rows = [(_key(q), s) for q, s in pairs if _key(q)]
    if not rows:
        return 0
    with _lock:
        conn = _connect()
        conn.executemany(
            "INSERT INTO hgnc_symbol_cache (query, symbol) VALUES (?, ?) "
            "ON CONFLICT(query) DO NOTHING",
            rows,
        )
        conn.commit()
    return len(rows)


def stats() -> dict:
    """{'total','resolved','misses'} — for the routine's report line."""
    with _lock:
        row = _connect().execute(
            "SELECT COUNT(*), COUNT(symbol) FROM hgnc_symbol_cache"
        ).fetchone()
    total, resolved = row[0], row[1]
    return {"total": total, "resolved": resolved, "misses": total - resolved}
