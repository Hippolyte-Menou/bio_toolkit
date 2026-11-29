"""
Shared configuration for bio_toolkit: non-secret constants + secret accessors.

The Zotero group id is public (it's in the bot's CLAUDE.md); the API key is a
secret and comes from the environment or a gitignored local file — never tracked.
"""

import os
from pathlib import Path

# Public — the curated ophthalmo-genetics Zotero group library the bot writes to.
ZOTERO_GROUP_ID = "6432168"

# Canonical base URLs for the bio_toolkit clients (one place to repoint).
API_ENDPOINTS = {
    "hgnc": "https://rest.genenames.org",
    "uniprot": "https://rest.uniprot.org",
    "ebi_proteins": "https://www.ebi.ac.uk/proteins/api",
    "ncbi_eutils": "https://eutils.ncbi.nlm.nih.gov/entrez/eutils",
    "panelapp": "https://panelapp.genomicsengland.co.uk/api/v1",
    "mygene": "https://mygene.info/v3",
    "gwas_catalog": "https://www.ebi.ac.uk/gwas/rest/api",
    "openalex": "https://api.openalex.org",
    "hpa": "https://www.proteinatlas.org",
    "impc": "https://www.ebi.ac.uk/mi/impc/solr",
    "zfin": "https://zfin.org",
    "firecrawl": "https://api.firecrawl.dev/v2",
}

# UniProtKB entry-as-JSON template (one accession -> its UniProtKB record).
# Canonical home for the gene-note pipeline's protein endpoints (moved here from
# the vault's gene-generation/settings.APIConfig); the uniprot client reads these.
UNIPROT_KB_URL = "https://rest.uniprot.org/uniprotkb/{}.json"

# EBI Proteins / InterPro / AlphaFold per-data-type endpoint templates.
EBI_ENDPOINTS = {
    "variation": "https://www.ebi.ac.uk/proteins/api/variation/{}?format=json",
    "mutagenesis": "https://www.ebi.ac.uk/proteins/api/mutagenesis/{}?format=json",
    "coordinates": "https://www.ebi.ac.uk/proteins/api/coordinates/{}?format=json",
    "ptm": "https://www.ebi.ac.uk/proteins/api/proteomics/ptm/{}?format=json",
    "hpp": "https://www.ebi.ac.uk/proteins/api/proteomics/hpp/{}?format=json",
    "interpro": (
        "https://www.ebi.ac.uk/interpro/api/entry/all/protein/uniprot/{}"
        "?format=json&page_size=100&type=domain"
    ),
    "alphafold": "https://alphafold.ebi.ac.uk/files/AF-{}-F1-aa-substitutions.csv",
}


class MissingSecretError(RuntimeError):
    """Raised when a required secret is not configured."""


def zotero_api_key() -> str:
    """Return the Zotero API key.

    Looks first at the ZOTERO_API_KEY env var (used by CI), then a gitignored
    local file `tools/config/zotero_api_key.secret`. Raises MissingSecretError
    if neither is present — never returns an empty string silently.
    """
    key = os.environ.get("ZOTERO_API_KEY")
    if key:
        return key
    secret = Path(__file__).with_name("zotero_api_key.secret")
    if secret.exists():
        # utf-8-sig so a BOM (Notepad/PowerShell Set-Content default) is stripped
        # rather than surviving .strip() and corrupting the key.
        return secret.read_text(encoding="utf-8-sig").strip()
    raise MissingSecretError(
        "Zotero API key not found. Set the ZOTERO_API_KEY environment variable, "
        "or create tools/config/zotero_api_key.secret (gitignored)."
    )


# NCBI E-utilities credentials. Unlike the Zotero key these are OPTIONAL:
# absent -> the anonymous 3 req/s tier still works, so the accessors return
# None / a default rather than raising.
NCBI_DEFAULT_EMAIL = "hippolytefrmenou@gmail.com"


def ncbi_api_key() -> str | None:
    """Return the NCBI E-utilities API key, or None if unconfigured.

    Env `NCBI_API_KEY` first, then the gitignored `tools/config/ncbi_api_key.secret`.
    Optional — a missing key just means the anonymous rate tier (3 req/s). Never
    raises (contrast zotero_api_key, which is mandatory).
    """
    key = os.environ.get("NCBI_API_KEY")
    if key:
        return key
    secret = Path(__file__).with_name("ncbi_api_key.secret")
    if secret.exists():
        return secret.read_text(encoding="utf-8-sig").strip()
    return None


def ncbi_email() -> str:
    """Return the contact email for NCBI E-utilities etiquette.

    Env `NCBI_EMAIL`, else the project's research contact. Not a secret — NCBI
    asks for an email so it can warn before rate-limiting.
    """
    return os.environ.get("NCBI_EMAIL") or NCBI_DEFAULT_EMAIL


def mistral_api_key() -> str | None:
    """Return the Mistral API key, or None if unconfigured.

    Env `MISTRAL_API_KEY` first, then the gitignored
    `tools/config/mistral_api_key.secret`. Optional — it is only needed by the
    OCR fallback in `bio_toolkit.pdf.mistral_ocr` (scanned/image-based PDFs the
    local text extractor cannot read), so a missing key must degrade to
    "no OCR fallback", not crash every conversion wave. Never raises.
    """
    key = os.environ.get("MISTRAL_API_KEY")
    if key:
        return key
    secret = Path(__file__).with_name("mistral_api_key.secret")
    if secret.exists():
        return secret.read_text(encoding="utf-8-sig").strip() or None
    return None


OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

# OpenRouter (and Cloudflare in front of it) rejects the default urllib
# User-Agent with HTTP 403 / error 1010 before auth is ever considered. Any
# client built on this module must send a real UA or every call fails in a way
# that looks like a bad key.
OPENROUTER_USER_AGENT = "literature-facts/1.0 (bio_toolkit)"


def openrouter_api_key() -> str | None:
    """Return the OpenRouter API key, or None if unconfigured.

    Env `OPENROUTER_API_KEY` first, then the gitignored
    `tools/config/openrouter_api_key.secret`. Optional and never raises, for the
    same reason as `mistral_api_key`: OpenRouter backs an alternative extraction
    path, and a missing key must degrade to "use the Task-subagent extractor",
    not crash a wave.

    OpenRouter is an OpenAI-compatible gateway (`OPENROUTER_BASE_URL` +
    /chat/completions) that resells many model families, often below first-party
    rates — e.g. `deepseek/deepseek-v4-flash-0731` at $0.09/$0.18 per MTok
    against DeepSeek's own $0.14/$0.28. Model ids are namespaced `vendor/model`.
    """
    key = os.environ.get("OPENROUTER_API_KEY")
    if key:
        return key
    secret = Path(__file__).with_name("openrouter_api_key.secret")
    if secret.exists():
        return secret.read_text(encoding="utf-8-sig").strip() or None
    return None


def firecrawl_api_key() -> str | None:
    """Return the Firecrawl API key, or None if unconfigured.

    Env `FIRECRAWL_API_KEY` first, then the gitignored
    `tools/config/firecrawl_api_key.secret`. Optional and never raises: the
    research index answers unauthenticated requests too, just at a much lower
    rate limit — so a missing key must degrade to "slow discovery pass", not
    crash a run. Keys are prefixed `fc-`.
    """
    key = os.environ.get("FIRECRAWL_API_KEY")
    if key:
        return key
    secret = Path(__file__).with_name("firecrawl_api_key.secret")
    if secret.exists():
        return secret.read_text(encoding="utf-8-sig").strip() or None
    return None


def openalex_email() -> str:
    """Return the contact email for the OpenAlex polite pool.

    Env `OPENALEX_EMAIL`, else the project's research contact. Not a secret —
    OpenAlex routes requests carrying a `mailto` to a faster, more consistently
    rate-limited pool, which is what keeps bulk resolution from 429-ing.
    """
    return os.environ.get("OPENALEX_EMAIL") or NCBI_DEFAULT_EMAIL
