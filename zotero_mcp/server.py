#!/usr/bin/env python3
"""MCP server for Zotero library operations.

Exposes Zotero Web API read and write operations as MCP tools so any
MCP-compatible client can search, add, update, move, and delete items
without shelling out to standalone scripts.

Usage:
    zotero-mcp          # run as MCP server (stdio transport)

Environment variables:
    ZOTERO_API_KEY   from https://www.zotero.org/settings/keys (read-write)
    ZOTERO_USER_ID   numeric ID from the same page
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# Load credentials before anything that needs them
from . import credentials as _credentials
_credentials.load(keys=["ZOTERO_API_KEY", "ZOTERO_USER_ID"], quiet=True)

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("zotero")

# ── Configuration ────────────────────────────────────────────────────────

ZOTERO_API_KEY = os.environ.get("ZOTERO_API_KEY", "").strip()
ZOTERO_USER_ID = os.environ.get("ZOTERO_USER_ID", "").strip()
API_BASE = f"https://api.zotero.org/users/{ZOTERO_USER_ID}"
NCBI_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"

MIN_ABSTRACT_LEN = 200

# ── HTTP session with retry ─────────────────────────────────────────────


def _make_session():
    s = requests.Session()
    retry = Retry(
        total=4, backoff_factor=1,
        status_forcelist=[429, 500, 502, 503, 504],
        respect_retry_after_header=True,
        raise_on_status=False,
    )
    s.mount("https://", HTTPAdapter(max_retries=retry))
    return s


SESSION = _make_session()


def _zotero_headers(**extra):
    h = {
        "Zotero-API-Key": ZOTERO_API_KEY,
        "Zotero-API-Version": "3",
        "Content-Type": "application/json",
    }
    h.update(extra)
    return h


def _check_credentials() -> str | None:
    """Return an error message if credentials are missing, else None."""
    if not ZOTERO_API_KEY or not ZOTERO_USER_ID:
        return ("ZOTERO_API_KEY and ZOTERO_USER_ID must be set. "
                "Add them to macOS Keychain or ~/.vault-env")
    return None


def _api_base(group_id: str = "") -> str:
    """Return the Zotero API base URL for the given library.

    If *group_id* is provided, targets that group library; otherwise uses the
    user's personal library (My Library).
    """
    if group_id:
        return f"https://api.zotero.org/groups/{group_id}"
    return API_BASE


# ── Internal helpers ─────────────────────────────────────────────────────

def _all_text(el) -> str:
    """Full text of a PubMed XML element, including any nested markup.

    PubMed marks up gene names, species and loci inline:

        <ArticleTitle><i>16p11.2</i> microdeletion enhances …</ArticleTitle>

    ElementTree's ``.text`` / ``findtext()`` return only the text before the
    first child element, so such a record yields an empty title (when the
    markup leads) or an abstract truncated mid-sentence. Joining ``itertext()``
    keeps the whole string.
    """
    if el is None:
        return ""
    return " ".join("".join(el.itertext()).split())


def _fetch_pubmed_metadata(pmids: list[str]) -> dict[str, dict]:
    """Fetch metadata from PubMed efetch for a batch of PMIDs.

    Returns {pmid: zotero_fields_dict}.
    """
    out = {}
    for i in range(0, len(pmids), 100):
        batch = pmids[i:i + 100]
        r = SESSION.get(
            f"{NCBI_BASE}efetch.fcgi",
            params={"db": "pubmed", "id": ",".join(batch),
                    "retmode": "xml", "rettype": "abstract"},
            headers={"User-Agent": "zotero-mcp/1.0"},
            timeout=30,
        )
        r.raise_for_status()
        root = ET.fromstring(r.content)

        for article in root.findall(".//PubmedArticle"):
            pmid_el = article.find(".//PMID")
            if pmid_el is None:
                continue
            pmid = pmid_el.text.strip()

            doi = None
            for aid in article.findall(".//ArticleId"):
                if aid.get("IdType") == "doi":
                    doi = aid.text.strip()
                    break

            title = _all_text(article.find(".//ArticleTitle"))
            # Detect a truncated or missing title: real titles end with punctuation
            # or a closing bracket/quote. The empty case must trigger the fallback
            # too — it previously did not, so a record whose title *began* with
            # markup was created in Zotero with no title at all.
            if (not title or title[-1] not in ".!?:\"'])") and doi:
                cr = _fetch_crossref_metadata(doi)
                if cr and cr.get("title"):
                    title = cr["title"]

            creators = []
            for au in article.findall(".//Author"):
                collective = au.findtext("CollectiveName")
                if collective:
                    creators.append({"creatorType": "author",
                                     "name": collective.strip()})
                else:
                    ln = (au.findtext("LastName") or "").strip()
                    fn = (au.findtext("ForeName") or "").strip()
                    if ln:
                        creators.append({"creatorType": "author",
                                         "lastName": ln, "firstName": fn})

            journal = (article.findtext(".//Journal/Title") or "").strip()
            year_el = article.find(".//PubDate/Year")
            year = year_el.text if year_el is not None else ""
            volume = (article.findtext(".//Volume") or "").strip()
            pages = (article.findtext(".//MedlinePgn") or "").strip()

            abstract_parts = []
            for node in article.findall(".//AbstractText"):
                label = node.get("Label", "")
                text = _all_text(node)
                if label and label.upper() not in ("UNLABELLED", "ABSTRACT"):
                    abstract_parts.append(f"{label}: {text}")
                elif text:
                    abstract_parts.append(text)
            abstract = " ".join(abstract_parts)

            out[pmid] = {
                "itemType": "journalArticle",
                "title": title,
                "creators": creators,
                "publicationTitle": journal,
                "date": year,
                "volume": volume,
                "pages": pages,
                "DOI": doi or "",
                "abstractNote": abstract,
                "extra": f"PMID: {pmid}",
            }

        time.sleep(0.4)
    return out


def _fetch_crossref_metadata(doi: str) -> dict | None:
    """Fetch metadata from CrossRef for a single DOI."""
    r = SESSION.get(
        f"https://api.crossref.org/works/{requests.utils.quote(doi, safe='')}",
        headers={"User-Agent": "zotero-mcp/1.0"},
        timeout=15,
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    msg = r.json().get("message", {})

    title = " ".join(msg.get("title", [""]))
    creators = []
    for a in msg.get("author", []):
        ln = a.get("family", "")
        fn = a.get("given", "")
        if ln:
            creators.append({"creatorType": "author",
                             "lastName": ln, "firstName": fn})
        elif a.get("name"):
            creators.append({"creatorType": "author", "name": a["name"]})

    journal = (msg.get("container-title", []) or [""])[0]
    issued = msg.get("issued", {}).get("date-parts", [[None]])
    year = str(issued[0][0]) if issued and issued[0] and issued[0][0] else ""
    volume = str(msg.get("volume", ""))
    pages = msg.get("page", "")
    raw_abstract = msg.get("abstract", "") or ""
    abstract = re.sub(r"<[^>]+>", "", raw_abstract).strip()

    return {
        "itemType": "journalArticle",
        "title": title,
        "creators": creators,
        "publicationTitle": journal,
        "date": year,
        "volume": volume,
        "pages": pages,
        "DOI": doi,
        "abstractNote": abstract,
    }


def _fetch_arxiv_metadata(doi_or_id: str) -> dict | None:
    """Fetch metadata from the arXiv API.

    Accepts either a DataCite-style arXiv DOI (10.48550/arXiv.XXXX.YYYYY) or a
    bare arXiv ID (XXXX.YYYYY). Returns a Zotero-ready preprint item dict, or
    None on failure.
    """
    # New-format arXiv ID (1234.56789) or old-format (cs/0102016, q-bio.NC/0407023).
    m = re.search(r"(?:arXiv[:\.\/])?(\d{4}\.\d{4,5})(?:v\d+)?", doi_or_id, re.IGNORECASE)
    if not m:
        m = re.search(r"(?:arXiv[:\.\/])?([a-z\-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?",
                      doi_or_id, re.IGNORECASE)
    if not m:
        return None
    arxiv_id = m.group(1)
    try:
        r = SESSION.get(
            f"http://export.arxiv.org/api/query?id_list={arxiv_id}",
            headers={"User-Agent": "zotero-mcp/1.0"},
            timeout=15,
        )
        r.raise_for_status()
    except Exception:
        return None
    ns = {"a": "http://www.w3.org/2005/Atom", "ax": "http://arxiv.org/schemas/atom"}
    root = ET.fromstring(r.content)
    entry = root.find("a:entry", ns)
    if entry is None:
        return None
    title = (entry.findtext("a:title", default="", namespaces=ns) or "").strip()
    title = re.sub(r"\s+", " ", title)
    abstract = (entry.findtext("a:summary", default="", namespaces=ns) or "").strip()
    abstract = re.sub(r"\s+", " ", abstract)
    published = entry.findtext("a:published", default="", namespaces=ns) or ""
    year = published[:4] if published else ""
    creators = []
    for author in entry.findall("a:author", ns):
        name = (author.findtext("a:name", default="", namespaces=ns) or "").strip()
        if not name:
            continue
        parts = name.rsplit(" ", 1)
        if len(parts) == 2:
            creators.append({"creatorType": "author", "firstName": parts[0], "lastName": parts[1]})
        else:
            creators.append({"creatorType": "author", "name": name})
    return {
        "itemType": "preprint",
        "title": title,
        "creators": creators,
        "repository": "arXiv",
        "archiveID": f"arXiv:{arxiv_id}",
        "date": year,
        "DOI": f"10.48550/arXiv.{arxiv_id}",
        "url": f"https://arxiv.org/abs/{arxiv_id}",
        "abstractNote": abstract,
    }


def _pmcid_to_pmid(pmcid: str) -> str | None:
    """Resolve a PMCID (e.g. 'PMC1234567') to a PMID via NCBI ID Converter."""
    try:
        r = SESSION.get(
            "https://www.ncbi.nlm.nih.gov/pmc/utils/idconv/v1.0/",
            params={"ids": pmcid, "format": "json", "tool": "zotero_mcp"},
            timeout=15,
        )
        if r.status_code != 200:
            return None
        records = r.json().get("records", [])
        if not records:
            return None
        pmid = records[0].get("pmid")
        return str(pmid) if pmid else None
    except Exception:
        return None


def _fetch_datacite_metadata(doi: str) -> dict | None:
    """Fetch metadata from DataCite for a DOI.

    DataCite issues DOIs for Zenodo, Figshare, arXiv, OSF, and many preprint
    servers that aren't in CrossRef. Used as a fallback when CrossRef returns
    nothing. Returns a Zotero-ready item dict, or None on failure.
    """
    try:
        r = SESSION.get(
            f"https://api.datacite.org/dois/{requests.utils.quote(doi, safe='')}",
            headers={"User-Agent": "zotero-mcp/1.0"},
            timeout=15,
        )
        if r.status_code != 200:
            return None
        attrs = r.json().get("data", {}).get("attributes", {}) or {}
    except Exception:
        return None
    if not attrs:
        return None

    titles = attrs.get("titles") or []
    title = (titles[0].get("title", "") if titles else "").strip()
    title = re.sub(r"\s+", " ", title)

    creators = []
    for c in attrs.get("creators", []) or []:
        ln = (c.get("familyName") or "").strip()
        fn = (c.get("givenName") or "").strip()
        if ln:
            creators.append({"creatorType": "author", "lastName": ln, "firstName": fn})
        elif c.get("name"):
            creators.append({"creatorType": "author", "name": c["name"].strip()})

    descriptions = attrs.get("descriptions") or []
    abstract = ""
    for d in descriptions:
        if (d.get("descriptionType") or "").lower() == "abstract":
            abstract = (d.get("description") or "").strip()
            break
    if not abstract and descriptions:
        abstract = (descriptions[0].get("description") or "").strip()
    abstract = re.sub(r"\s+", " ", abstract)

    pub_year = attrs.get("publicationYear")
    year = str(pub_year) if pub_year else (attrs.get("created") or "")[:4]
    publisher = (attrs.get("publisher") or "").strip()
    resource_type = (attrs.get("types") or {}).get("resourceTypeGeneral", "")
    is_preprint = "preprint" in (resource_type or "").lower() or \
                  "preprint" in (publisher or "").lower()

    item: dict = {
        "itemType": "preprint" if is_preprint else "journalArticle",
        "title": title,
        "creators": creators,
        "date": year,
        "DOI": doi,
        "url": attrs.get("url", "") or f"https://doi.org/{doi}",
        "abstractNote": abstract,
    }
    if is_preprint:
        item["repository"] = publisher
    else:
        item["publicationTitle"] = publisher
    return item


def _fetch_pubmed_abstract_by_doi(doi: str) -> str | None:
    """Look up a DOI's PMID via NCBI ID converter, then fetch its abstract."""
    r = SESSION.get(
        "https://www.ncbi.nlm.nih.gov/pmc/utils/idconv/v1.0/",
        params={"ids": doi, "format": "json", "tool": "zotero_mcp"},
        timeout=15,
    )
    if r.status_code != 200:
        return None
    records = r.json().get("records", [])
    if not records:
        return None
    pmid = records[0].get("pmid")
    if not pmid:
        return None
    meta = _fetch_pubmed_metadata([str(pmid)])
    if pmid in meta:
        return meta[pmid].get("abstractNote", "")
    return None


def _load_bib_ids(bib_paths: list[Path]) -> tuple[set, set]:
    """Extract all PMIDs and DOIs from BibTeX files."""
    pmids, dois = set(), set()
    for bib_path in bib_paths:
        if not bib_path or not bib_path.exists():
            continue
        text = bib_path.read_text(encoding="utf-8", errors="replace")
        for m in re.finditer(r"pmid\s*=\s*\{(\d+)\}", text, re.IGNORECASE):
            pmids.add(m.group(1))
        for m in re.finditer(r"doi\s*=\s*\{([^}]+)\}", text, re.IGNORECASE):
            dois.add(m.group(1).strip().lower())
    return pmids, dois


def _parse_id(s: str) -> tuple[str | None, str | None, str | None]:
    """Classify a string as PMID, DOI, or PMCID. Returns (pmid, doi, pmcid).

    Accepts a wide range of identifier shapes — bare IDs, prefixed forms
    (PMID:, doi:, PMC, arXiv:), URLs (pubmed.ncbi.nlm.nih.gov, doi.org,
    arxiv.org, biorxiv.org, medrxiv.org, europepmc.org), and arXiv old-format
    IDs (cs/0102016, q-bio.NC/0407023). URL fragments and query strings are
    stripped. The caller is responsible for resolving PMCID -> PMID.
    """
    s = s.strip()
    if not s or s.startswith("#"):
        return None, None, None
    # Drop URL fragment and query string to make matching more tolerant.
    s = s.split("#", 1)[0].split("?", 1)[0].rstrip("/")

    # PMID — bare digits, "PMID:NNN", or PubMed URL.
    pmid_prefix = re.fullmatch(r"(?:pmid[:\s]+)?(\d{5,9})", s, re.IGNORECASE)
    if pmid_prefix:
        return pmid_prefix.group(1), None, None
    m = re.search(r"pubmed\.ncbi\.nlm\.nih\.gov/(\d+)", s)
    if m:
        return m.group(1), None, None

    # europepmc.org/article/MED/<pmid> is a PMID, not a PMCID.
    m = re.search(r"europepmc\.org/(?:article|abstract)/MED/(\d+)", s, re.IGNORECASE)
    if m:
        return m.group(1), None, None

    # PMCID — "PMC1234567", "PMC:1234567", or NCBI/EuropePMC PMC URLs.
    m = re.fullmatch(r"pmc[:\s]?(\d{3,9})", s, re.IGNORECASE)
    if m:
        return None, None, f"PMC{m.group(1)}"
    m = re.search(r"(?:europepmc\.org|ncbi\.nlm\.nih\.gov)(?:/pmc)?/(?:article|articles)/"
                  r"(?:pmc/)?(PMC\d+)",
                  s, re.IGNORECASE)
    if m:
        return None, None, m.group(1).upper()

    # arXiv — bare new-format (1234.5678), bare old-format (cs/0102016),
    # prefixed forms ("arXiv:..."), or arxiv.org URLs.
    m = re.search(r"arxiv\.org/(?:abs|pdf)/([\w\-./]+?\d{4,7})", s, re.IGNORECASE)
    if not m:
        m = re.fullmatch(r"(?:arxiv[:/\s])?(\d{4}\.\d{4,5})(?:v\d+)?", s, re.IGNORECASE)
    if not m:
        # Old-format: <archive>[.<subj>]/NNNNNNN, e.g. cs/0102016 or q-bio.NC/0407023.
        m = re.fullmatch(r"(?:arxiv[:/\s])?([a-z\-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?",
                         s, re.IGNORECASE)
    if m:
        arxiv_id = m.group(1).removeprefix("v").rstrip("/")
        # Strip a trailing ".pdf" if the URL pointed at the PDF.
        arxiv_id = re.sub(r"\.pdf$", "", arxiv_id, flags=re.IGNORECASE)
        return None, f"10.48550/arXiv.{arxiv_id}", None

    # Generic DOI — bare ("10.xxx/..."), "doi:" prefix, doi.org URL,
    # or bioRxiv / medRxiv / chemRxiv / Research Square URL.
    if s.lower().startswith("doi:"):
        return None, s[4:].strip().rstrip("/"), None
    if s.startswith("10.") and "/" in s:
        return None, s, None
    m = re.search(r"doi\.org/(10\.\S+)", s, re.IGNORECASE)
    if m:
        return None, m.group(1).rstrip("/"), None
    # bioRxiv / medRxiv / chemRxiv / Research Square / ResearchGate URLs that
    # embed a DOI in the path (e.g. biorxiv.org/content/10.1101/2023.01.01.001234v1).
    m = re.search(r"(?:biorxiv|medrxiv|chemrxiv|researchsquare|researchgate)\.[a-z.]+/"
                  r"(?:content|articles?)/(10\.\d{4,9}/[^/\s?#v]+)",
                  s, re.IGNORECASE)
    if m:
        return None, m.group(1).rstrip("/"), None

    return None, None, None


# ── BBT citekey lookup ───────────────────────────────────────────────────

BBT_RPC_URL = "http://localhost:23119/better-bibtex/json-rpc"


def _bbt_citekeys(item_keys: list[str], retries: int = 3, delay: float = 1.5) -> dict[str, str]:
    """Look up BetterBibTeX citekeys for Zotero item keys.

    Retries a few times with a short delay to handle the sync lag between
    Web API item creation and local BBT indexing.
    """
    if not item_keys:
        return {}
    import time
    for attempt in range(retries):
        try:
            r = requests.post(
                BBT_RPC_URL,
                json={"jsonrpc": "2.0", "method": "item.citationkey",
                      "params": [item_keys]},
                timeout=3,
            )
            result = r.json().get("result", {})
            if all(result.get(k) for k in item_keys):
                return result
            if attempt < retries - 1:
                time.sleep(delay)
        except Exception:
            if attempt < retries - 1:
                time.sleep(delay)
    try:
        r = requests.post(
            BBT_RPC_URL,
            json={"jsonrpc": "2.0", "method": "item.citationkey",
                  "params": [item_keys]},
            timeout=3,
        )
        return r.json().get("result", {})
    except Exception:
        return {}


# ═══════════════════════════════════════════════════════════════════════════
# MCP Tools — Read operations
# ═══════════════════════════════════════════════════════════════════════════

@mcp.tool()
def search_items(
    query: str,
    item_type: str = "",
    limit: int = 25,
    group_id: str = "",
) -> dict:
    """Search the Zotero library by free text.

    Args:
        query: Search string (searches title, creator, tags, and full-text).
        item_type: Restrict to item type, e.g. "journalArticle", "book".
            Leave empty for all types.
        limit: Maximum results to return (default 25, max 100).
        group_id: If provided, search this group library instead of My Library.
            E.g. "123456".

    Returns:
        {"items": [{key, title, creators, date, DOI, ...}, ...], "total": N}
    """
    err = _check_credentials()
    if err:
        return {"error": err}

    base = _api_base(group_id)
    params = {"q": query, "limit": min(limit, 100)}
    if item_type:
        params["itemType"] = item_type

    r = SESSION.get(
        f"{base}/items",
        params=params,
        headers=_zotero_headers(),
        timeout=20,
    )
    r.raise_for_status()
    raw = r.json()
    total = int(r.headers.get("Total-Results", len(raw)))

    items = []
    for item in raw:
        d = item.get("data", {})
        items.append({
            "key": item.get("key"),
            "version": item.get("version"),
            "itemType": d.get("itemType"),
            "title": d.get("title"),
            "creators": d.get("creators", []),
            "date": d.get("date"),
            "publicationTitle": d.get("publicationTitle"),
            "DOI": d.get("DOI"),
            "extra": d.get("extra"),
            "tags": [t["tag"] for t in d.get("tags", [])],
            "collections": d.get("collections", []),
        })

    return {"items": items, "total": total}


@mcp.tool()
def get_item(item_key: str, group_id: str = "") -> dict:
    """Get a single Zotero item by its key.

    Args:
        item_key: The Zotero item key.
        group_id: If provided, look up in this group library instead of My Library.

    Returns all fields including abstractNote, tags, collections, and version.
    """
    err = _check_credentials()
    if err:
        return {"error": err}

    base = _api_base(group_id)
    r = SESSION.get(
        f"{base}/items/{item_key}",
        headers=_zotero_headers(),
        timeout=15,
    )
    if r.status_code == 404:
        return {"error": f"Item {item_key} not found"}
    r.raise_for_status()

    item = r.json()
    d = item.get("data", {})
    d["key"] = item.get("key")
    d["version"] = item.get("version")
    return d


@mcp.tool()
def get_children(item_key: str, group_id: str = "") -> dict:
    """Get child items (attachments, notes) for a Zotero item.

    Useful for finding PDFs attached to an item, or for the preprint merge
    workflow where you need to move attachments between items.

    Args:
        item_key: The Zotero item key.
        group_id: If provided, look up in this group library instead of My Library.

    Returns:
        {"children": [{key, itemType, title, filename, contentType, ...}]}
    """
    err = _check_credentials()
    if err:
        return {"error": err}

    base = _api_base(group_id)
    r = SESSION.get(
        f"{base}/items/{item_key}/children",
        headers=_zotero_headers(),
        timeout=15,
    )
    if r.status_code == 404:
        return {"error": f"Item {item_key} not found"}
    r.raise_for_status()

    children = []
    for item in r.json():
        d = item.get("data", {})
        children.append({
            "key": item.get("key"),
            "version": item.get("version"),
            "itemType": d.get("itemType"),
            "title": d.get("title"),
            "filename": d.get("filename"),
            "contentType": d.get("contentType"),
            "parentItem": d.get("parentItem"),
            "note": d.get("note", "")[:500] if d.get("itemType") == "note" else None,
        })

    return {"children": children}


@mcp.tool()
def list_collections(parent_key: str = "", group_id: str = "") -> dict:
    """List Zotero collections.

    Args:
        parent_key: If provided, list only sub-collections of this collection.
            Leave empty to list top-level collections.
        group_id: If provided, list collections in this group library instead
            of My Library. E.g. "123456".

    Returns:
        {"collections": [{key, name, parentCollection, numItems}, ...]}
    """
    err = _check_credentials()
    if err:
        return {"error": err}

    base = _api_base(group_id)
    if parent_key:
        url = f"{base}/collections/{parent_key}/collections"
    else:
        url = f"{base}/collections"

    r = SESSION.get(url, headers=_zotero_headers(), timeout=15)
    r.raise_for_status()

    collections = []
    for c in r.json():
        d = c.get("data", {})
        meta = c.get("meta", {})
        collections.append({
            "key": d.get("key"),
            "name": d.get("name"),
            "parentCollection": d.get("parentCollection"),
            "numItems": meta.get("numItems", 0),
        })

    return {"collections": collections}


@mcp.tool()
def get_collection_items(
    collection_key: str,
    item_type: str = "",
    limit: int = 50,
    group_id: str = "",
) -> dict:
    """Get items in a Zotero collection.

    Args:
        collection_key: The collection key.
        item_type: Restrict to item type (e.g. "journalArticle"). Leave empty
            for all types.
        limit: Maximum results (default 50, max 100).
        group_id: If provided, read from this group library instead of
            My Library. E.g. "123456".

    Returns:
        {"items": [{key, title, creators, date, DOI, ...}], "total": N}
    """
    err = _check_credentials()
    if err:
        return {"error": err}

    base = _api_base(group_id)
    params = {"limit": min(limit, 100)}
    if item_type:
        params["itemType"] = item_type

    r = SESSION.get(
        f"{base}/collections/{collection_key}/items",
        params=params,
        headers=_zotero_headers(),
        timeout=20,
    )
    r.raise_for_status()
    raw = r.json()
    total = int(r.headers.get("Total-Results", len(raw)))

    items = []
    for item in raw:
        d = item.get("data", {})
        items.append({
            "key": item.get("key"),
            "version": item.get("version"),
            "itemType": d.get("itemType"),
            "title": d.get("title"),
            "creators": d.get("creators", []),
            "date": d.get("date"),
            "publicationTitle": d.get("publicationTitle"),
            "DOI": d.get("DOI"),
            "extra": d.get("extra"),
            "tags": [t["tag"] for t in d.get("tags", [])],
        })

    return {"items": items, "total": total}


# ═══════════════════════════════════════════════════════════════════════════
# MCP Tools — Write operations
# ═══════════════════════════════════════════════════════════════════════════

@mcp.tool()
def add_paper(
    identifier: str,
    tags: str = "",
    collections: str = "",
    skip_dedup: bool = False,
) -> dict:
    """Add a paper to Zotero by PMID or DOI.

    Fetches real metadata from PubMed or CrossRef (never LLM-generated),
    deduplicates against BibTeX exports and the Zotero API, and creates the
    item. This is the MCP equivalent of add_to_zotero.py.

    Args:
        identifier: A PMID, DOI, PMCID, or any of: PubMed/doi.org/arxiv.org/
            biorxiv.org/medrxiv.org/europepmc.org URL; "PMID:NNN"/"doi:..."/
            "PMC..."/"arXiv:..." prefix; bare arXiv ID (1902.09476 or cs/0102016).
        tags: Comma-separated tags to apply, e.g. "RA:schizophrenia,review".
        collections: Comma-separated Zotero collection keys to add to.
        skip_dedup: Skip deduplication checks (faster but may create duplicates).

    Returns:
        {"status": "created"|"duplicate"|"error", "key": "...", "citekey": "...",
         "title": "...", "message": "..."}
    """
    err = _check_credentials()
    if err:
        return {"error": err}

    pmid, doi, pmcid = _parse_id(identifier)
    if pmcid and not pmid:
        pmid = _pmcid_to_pmid(pmcid)
        if not pmid:
            return {"error": f"Could not resolve {pmcid} to a PMID"}
    if not pmid and not doi:
        return {"error": f"Cannot parse '{identifier}' as PMID, DOI, or PMCID"}

    label = pmid or doi

    # Dedup against BibTeX
    if not skip_dedup:
        zotero_dir = Path.home() / "Zotero"
        bib_paths = sorted(zotero_dir.glob("*.bib")) if zotero_dir.exists() else []
        if bib_paths:
            bib_pmids, bib_dois = _load_bib_ids(bib_paths)
            if pmid and pmid in bib_pmids:
                return {"status": "duplicate", "message": f"{label} already in BibTeX (PMID)"}
            if doi and doi.lower() in bib_dois:
                return {"status": "duplicate", "message": f"{label} already in BibTeX (DOI)"}

    # Dedup against Zotero API (title/creator search only — DOI/PMID not indexed)
    if not skip_dedup:
        if pmid:
            results = SESSION.get(
                f"{API_BASE}/items", params={"q": pmid, "limit": 5},
                headers=_zotero_headers(), timeout=20,
            ).json()
            for item in results:
                if pmid in item.get("data", {}).get("extra", ""):
                    return {"status": "duplicate",
                            "key": item["key"],
                            "message": f"{label} already in Zotero ({item['key']})"}
        if doi:
            results = SESSION.get(
                f"{API_BASE}/items", params={"q": doi, "limit": 5},
                headers=_zotero_headers(), timeout=20,
            ).json()
            for item in results:
                if item.get("data", {}).get("DOI", "").lower() == doi.lower():
                    return {"status": "duplicate",
                            "key": item["key"],
                            "message": f"{label} already in Zotero ({item['key']})"}

    # Fetch metadata
    meta = None
    if pmid:
        pm = _fetch_pubmed_metadata([pmid])
        meta = pm.get(pmid)
        if meta and doi and not meta.get("DOI"):
            meta["DOI"] = doi
    if not meta and doi:
        # arXiv DOIs aren't in CrossRef — go straight to the arXiv API.
        if doi.lower().startswith("10.48550/arxiv."):
            meta = _fetch_arxiv_metadata(doi)
        else:
            meta = _fetch_crossref_metadata(doi)
            # Try PubMed abstract if CrossRef abstract is short
            if meta and len(meta.get("abstractNote", "")) < MIN_ABSTRACT_LEN:
                pm_abstract = _fetch_pubmed_abstract_by_doi(doi)
                if pm_abstract and len(pm_abstract) > len(meta.get("abstractNote", "")):
                    meta["abstractNote"] = pm_abstract
            # Fallback: DataCite catches Zenodo, Figshare, OSF, preprint servers, etc.
            if not meta:
                meta = _fetch_datacite_metadata(doi)

    if not meta:
        return {"status": "error", "message": f"No metadata found for {label}"}

    # Post-fetch DOI dedup
    meta_doi = meta.get("DOI", "").strip()
    if meta_doi and not skip_dedup and not doi:
        zotero_dir = Path.home() / "Zotero"
        bib_paths = sorted(zotero_dir.glob("*.bib")) if zotero_dir.exists() else []
        if bib_paths:
            _, bib_dois = _load_bib_ids(bib_paths)
            if meta_doi.lower() in bib_dois:
                return {"status": "duplicate",
                        "message": f"{label} already in BibTeX (DOI from metadata: {meta_doi})"}

    # Assemble tags and collections
    if tags:
        meta["tags"] = [{"tag": t.strip()} for t in tags.split(",") if t.strip()]
    if collections:
        meta["collections"] = [c.strip() for c in collections.split(",") if c.strip()]

    # Create
    r = SESSION.post(
        f"{API_BASE}/items",
        json=[meta],
        headers=_zotero_headers(**{"Zotero-Write-Token": uuid.uuid4().hex}),
        timeout=30,
    )
    if r.status_code == 429:
        wait = int(r.headers.get("Retry-After", 10))
        time.sleep(wait)
        r = SESSION.post(
            f"{API_BASE}/items",
            json=[meta],
            headers=_zotero_headers(**{"Zotero-Write-Token": uuid.uuid4().hex}),
            timeout=30,
        )
    r.raise_for_status()
    result = r.json()

    success = result.get("success", {})
    failed = result.get("failed", {})
    if success:
        zot_key = list(success.values())[0]
        # Try BBT citekey lookup
        citekey = _bbt_citekeys([zot_key]).get(zot_key, "")
        return {
            "status": "created",
            "key": zot_key,
            "citekey": citekey,
            "title": meta.get("title", ""),
            "message": f"Created {zot_key}" + (f" [@{citekey}]" if citekey else ""),
        }
    elif failed:
        reason = list(failed.values())[0].get("message", "unknown")
        return {"status": "error", "message": f"Zotero API error: {reason}"}
    else:
        return {"status": "error", "message": "Unexpected API response"}


@mcp.tool()
def add_webpage(
    url: str,
    title: str,
    website_title: str = "",
    date: str = "",
    authors: str = "",
    item_type: str = "webpage",
    tags: str = "",
    collections: str = "",
) -> dict:
    """Add a web page or newspaper article to Zotero.

    Use this for non-journal content that doesn't have a DOI or PMID.
    Deduplicates by URL against existing Zotero items.

    For newspaper articles (NYT, Guardian, etc.), set item_type to
    "newspaperArticle" and provide the exact headline as title, the
    reporter(s) as authors, and the newspaper name as website_title.
    If the exact title cannot be confirmed, use a clear placeholder
    like "[NYT, 2026-04-22] Trump NIH funding — title unconfirmed".

    Args:
        url: The URL of the web page.
        title: Exact title/headline. Use a bracketed placeholder if unconfirmed.
        website_title: Publication name (e.g. "The Guardian", "The New York Times").
        date: Publication date (YYYY-MM-DD format preferred).
        authors: Comma-separated author/reporter names (e.g. "Jane Doe, John Smith").
        item_type: Zotero item type — "webpage" (default), "newspaperArticle",
            "blogPost" (Substack and other newsletter posts), or "magazineArticle".
        tags: Comma-separated tags to apply.
        collections: Comma-separated Zotero collection keys to add to.

    Returns:
        {"status": "created"|"duplicate"|"error", "key": "...", "message": "..."}
    """
    err = _check_credentials()
    if err:
        return {"error": err}

    # Dedup: check if URL already exists
    results = SESSION.get(
        f"{API_BASE}/items",
        params={"q": url, "limit": 5},
        headers=_zotero_headers(),
        timeout=20,
    ).json()
    if isinstance(results, list):
        for item in results:
            if item.get("data", {}).get("url", "") == url:
                return {
                    "status": "duplicate",
                    "key": item["key"],
                    "message": f"URL already in Zotero ({item['key']})",
                }

    valid_types = ("webpage", "newspaperArticle", "blogPost", "magazineArticle")
    if item_type not in valid_types:
        return {"status": "error",
                "message": f"item_type must be one of {valid_types}"}

    meta: dict = {
        "itemType": item_type,
        "title": title,
        "url": url,
        "date": date,
        "accessDate": time.strftime("%Y-%m-%d", time.localtime()),
    }
    # Field name depends on item type — Zotero rejects the wrong one outright
    # ("'websiteTitle' is not a valid field for type 'blogPost'"), so this map has
    # to cover every type in valid_types above.
    _CONTAINER_FIELD = {
        "webpage":          "websiteTitle",
        "blogPost":         "blogTitle",
        "newspaperArticle": "publicationTitle",
        "magazineArticle":  "publicationTitle",
    }
    if website_title:
        meta[_CONTAINER_FIELD.get(item_type, "websiteTitle")] = website_title

    if authors:
        creators = []
        for name in authors.split(","):
            name = name.strip()
            if not name:
                continue
            parts = name.rsplit(" ", 1)
            if len(parts) == 2:
                creators.append({"creatorType": "author",
                                 "firstName": parts[0], "lastName": parts[1]})
            else:
                creators.append({"creatorType": "author", "name": name})
        meta["creators"] = creators

    if tags:
        meta["tags"] = [{"tag": t.strip()} for t in tags.split(",") if t.strip()]
    if collections:
        meta["collections"] = [c.strip() for c in collections.split(",") if c.strip()]

    r = SESSION.post(
        f"{API_BASE}/items",
        json=[meta],
        headers=_zotero_headers(**{"Zotero-Write-Token": uuid.uuid4().hex}),
        timeout=30,
    )
    if r.status_code == 429:
        wait = int(r.headers.get("Retry-After", 10))
        time.sleep(wait)
        r = SESSION.post(
            f"{API_BASE}/items",
            json=[meta],
            headers=_zotero_headers(**{"Zotero-Write-Token": uuid.uuid4().hex}),
            timeout=30,
        )
    r.raise_for_status()
    result = r.json()

    success = result.get("success", {})
    failed = result.get("failed", {})
    if success:
        zot_key = list(success.values())[0]
        return {
            "status": "created",
            "key": zot_key,
            "title": title,
            "message": f"Created webpage {zot_key}",
        }
    elif failed:
        reason = list(failed.values())[0].get("message", "unknown")
        return {"status": "error", "message": f"Zotero API error: {reason}"}
    else:
        return {"status": "error", "message": "Unexpected API response"}


@mcp.tool()
def update_item(item_key: str, fields: str) -> dict:
    """Update fields on an existing Zotero item.

    Args:
        item_key: The Zotero item key to update.
        fields: JSON string of fields to update, e.g.
            '{"tags": [{"tag": "reviewed"}], "collections": ["Q2R5KZ4I"]}'
            Supports any Zotero item field.

    Returns:
        {"status": "updated"|"error", "key": "...", "message": "..."}
    """
    err = _check_credentials()
    if err:
        return {"error": err}

    try:
        patch_data = json.loads(fields)
    except json.JSONDecodeError as e:
        return {"error": f"Invalid JSON in fields: {e}"}

    # Get current version
    r = SESSION.get(
        f"{API_BASE}/items/{item_key}",
        headers=_zotero_headers(),
        timeout=15,
    )
    if r.status_code == 404:
        return {"error": f"Item {item_key} not found"}
    r.raise_for_status()
    version = r.json()["version"]

    # Patch
    r = SESSION.patch(
        f"{API_BASE}/items/{item_key}",
        json=patch_data,
        headers=_zotero_headers(**{"If-Unmodified-Since-Version": str(version)}),
        timeout=15,
    )
    if r.status_code == 412:
        # Version conflict — refetch and retry
        r2 = SESSION.get(
            f"{API_BASE}/items/{item_key}",
            headers=_zotero_headers(), timeout=15,
        )
        r2.raise_for_status()
        version = r2.json()["version"]
        r = SESSION.patch(
            f"{API_BASE}/items/{item_key}",
            json=patch_data,
            headers=_zotero_headers(**{"If-Unmodified-Since-Version": str(version)}),
            timeout=15,
        )
    if r.status_code == 409:
        # Zotero answers 409 when the patch references a collection that is not in this library (e.g. a group
        # library's collection key) as well as when the library is locked; name the collections so the cause is visible
        return {"status": "error", "key": item_key,
                "message": f"409 Conflict: check that every key in 'collections' {patch_data.get('collections')} "
                           f"is a My Library collection (group-library keys are rejected), else the library is locked; "
                           f"server said: {r.text[:200]}"}
    r.raise_for_status()

    return {"status": "updated", "key": item_key,
            "message": f"Updated {item_key} (fields: {list(patch_data.keys())})"}


@mcp.tool()
def move_attachment(attachment_key: str, new_parent_key: str) -> dict:
    """Move an attachment (PDF, note) from one parent item to another.

    This is the core operation for the preprint-publication merge workflow:
    move the preprint PDF to the published item.

    Args:
        attachment_key: Key of the attachment item to move.
        new_parent_key: Key of the item that should become the new parent.

    Returns:
        {"status": "moved"|"error", "message": "..."}
    """
    err = _check_credentials()
    if err:
        return {"error": err}

    # Get current attachment to find its version
    r = SESSION.get(
        f"{API_BASE}/items/{attachment_key}",
        headers=_zotero_headers(),
        timeout=15,
    )
    if r.status_code == 404:
        return {"error": f"Attachment {attachment_key} not found"}
    r.raise_for_status()
    item = r.json()
    version = item["version"]
    old_parent = item.get("data", {}).get("parentItem", "none")

    # Verify new parent exists
    r2 = SESSION.get(
        f"{API_BASE}/items/{new_parent_key}",
        headers=_zotero_headers(),
        timeout=15,
    )
    if r2.status_code == 404:
        return {"error": f"New parent {new_parent_key} not found"}

    # Patch parentItem
    r = SESSION.patch(
        f"{API_BASE}/items/{attachment_key}",
        json={"parentItem": new_parent_key},
        headers=_zotero_headers(**{"If-Unmodified-Since-Version": str(version)}),
        timeout=15,
    )
    if r.status_code == 412:
        r3 = SESSION.get(
            f"{API_BASE}/items/{attachment_key}",
            headers=_zotero_headers(), timeout=15,
        )
        r3.raise_for_status()
        version = r3.json()["version"]
        r = SESSION.patch(
            f"{API_BASE}/items/{attachment_key}",
            json={"parentItem": new_parent_key},
            headers=_zotero_headers(**{"If-Unmodified-Since-Version": str(version)}),
            timeout=15,
        )
    r.raise_for_status()

    return {
        "status": "moved",
        "message": f"Moved {attachment_key} from {old_parent} to {new_parent_key}",
    }


@mcp.tool()
def delete_item(item_key: str) -> dict:
    """Move a Zotero item to the trash.

    Does NOT permanently delete — items can be restored from the Zotero trash.
    Use this for the preprint merge workflow (trash the preprint after moving
    its PDF to the published version).

    Args:
        item_key: The Zotero item key to trash.

    Returns:
        {"status": "trashed"|"error", "message": "..."}
    """
    err = _check_credentials()
    if err:
        return {"error": err}

    # Get current version
    r = SESSION.get(
        f"{API_BASE}/items/{item_key}",
        headers=_zotero_headers(),
        timeout=15,
    )
    if r.status_code == 404:
        return {"error": f"Item {item_key} not found"}
    r.raise_for_status()
    item = r.json()
    version = item["version"]
    title = item.get("data", {}).get("title", item_key)

    # Move to trash (set deleted=1)
    r = SESSION.patch(
        f"{API_BASE}/items/{item_key}",
        json={"deleted": 1},
        headers=_zotero_headers(**{"If-Unmodified-Since-Version": str(version)}),
        timeout=15,
    )
    if r.status_code == 412:
        r2 = SESSION.get(
            f"{API_BASE}/items/{item_key}",
            headers=_zotero_headers(), timeout=15,
        )
        r2.raise_for_status()
        version = r2.json()["version"]
        r = SESSION.patch(
            f"{API_BASE}/items/{item_key}",
            json={"deleted": 1},
            headers=_zotero_headers(**{"If-Unmodified-Since-Version": str(version)}),
            timeout=15,
        )
    r.raise_for_status()

    return {"status": "trashed", "message": f"Trashed: {title}"}


@mcp.tool()
def delete_collection(collection_key: str) -> dict:
    """Permanently delete a Zotero collection (subcollection grouping only).

    Items in the collection are NOT deleted — they remain in the library and
    any parent collections. Only the collection grouping is removed.

    Args:
        collection_key: The Zotero collection key to delete.

    Returns:
        {"status": "deleted"|"not_found"|"error", "message": "..."}
    """
    err = _check_credentials()
    if err:
        return {"error": err}

    r = SESSION.get(
        f"{API_BASE}/collections/{collection_key}",
        headers=_zotero_headers(),
        timeout=15,
    )
    if r.status_code == 404:
        return {"status": "not_found", "message": f"Collection {collection_key} not found"}
    r.raise_for_status()
    data = r.json()
    version = data["version"]
    name = data.get("data", {}).get("name", collection_key)

    r = SESSION.delete(
        f"{API_BASE}/collections/{collection_key}",
        headers=_zotero_headers(**{"If-Unmodified-Since-Version": str(version)}),
        timeout=15,
    )
    if r.status_code == 412:
        r2 = SESSION.get(
            f"{API_BASE}/collections/{collection_key}",
            headers=_zotero_headers(), timeout=15,
        )
        r2.raise_for_status()
        version = r2.json()["version"]
        r = SESSION.delete(
            f"{API_BASE}/collections/{collection_key}",
            headers=_zotero_headers(**{"If-Unmodified-Since-Version": str(version)}),
            timeout=15,
        )
    r.raise_for_status()
    return {"status": "deleted", "message": f"Deleted collection: {name} ({collection_key})"}


@mcp.tool()
def add_to_collection(item_key: str, collection_key: str) -> dict:
    """Add an existing item to a collection (without removing from other collections).

    Args:
        item_key: The Zotero item key.
        collection_key: The collection key to add the item to.

    Returns:
        {"status": "added"|"already"|"error", "message": "..."}
    """
    err = _check_credentials()
    if err:
        return {"error": err}

    # Verify collection exists and is not trashed before writing
    cr = SESSION.get(
        f"{API_BASE}/collections/{collection_key}",
        headers=_zotero_headers(),
        timeout=15,
    )
    if cr.status_code == 404:
        return {"error": f"Collection {collection_key} not found (may have been deleted)"}
    cr.raise_for_status()
    cdata = cr.json().get("data", {})
    if cdata.get("deleted"):
        return {"error": f"Collection {collection_key} is in the trash"}

    r = SESSION.get(
        f"{API_BASE}/items/{item_key}",
        headers=_zotero_headers(),
        timeout=15,
    )
    if r.status_code == 404:
        return {"error": f"Item {item_key} not found"}
    r.raise_for_status()
    item = r.json()
    version = item["version"]
    current = set(item.get("data", {}).get("collections", []))

    if collection_key in current:
        return {"status": "already",
                "message": f"{item_key} already in collection {collection_key}"}

    current.add(collection_key)
    r = SESSION.patch(
        f"{API_BASE}/items/{item_key}",
        json={"collections": list(current)},
        headers=_zotero_headers(**{"If-Unmodified-Since-Version": str(version)}),
        timeout=15,
    )
    r.raise_for_status()

    return {"status": "added",
            "message": f"Added {item_key} to collection {collection_key}"}


@mcp.tool()
def create_child_note(
    parent_key: str,
    note_html: str,
    tags: str = "",
) -> dict:
    """Create an HTML note attached to an existing Zotero item.

    Used by the slack-sweep workflow to attach commentary to papers, and
    by any workflow that needs to annotate an existing item.

    Args:
        parent_key: Zotero item key to attach the note to.
        note_html: HTML content of the note (Zotero notes are HTML).
        tags: Comma-separated tags to apply to the note.

    Returns:
        {"status": "created"|"error", "key": "...", "message": "..."}
    """
    err = _check_credentials()
    if err:
        return {"error": err}

    # Verify parent exists
    r = SESSION.get(
        f"{API_BASE}/items/{parent_key}",
        headers=_zotero_headers(),
        timeout=15,
    )
    if r.status_code == 404:
        return {"error": f"Parent item {parent_key} not found"}
    r.raise_for_status()

    payload = [{
        "itemType": "note",
        "parentItem": parent_key,
        "note": note_html,
        "tags": [{"tag": t.strip()} for t in tags.split(",") if t.strip()] if tags else [],
    }]

    r = SESSION.post(
        f"{API_BASE}/items",
        json=payload,
        headers=_zotero_headers(**{"Zotero-Write-Token": uuid.uuid4().hex}),
        timeout=30,
    )
    r.raise_for_status()
    result = r.json()

    success = result.get("success", {})
    failed = result.get("failed", {})
    if success:
        note_key = list(success.values())[0]
        return {"status": "created", "key": note_key,
                "message": f"Created child note {note_key} on {parent_key}"}
    elif failed:
        reason = list(failed.values())[0].get("message", "unknown")
        return {"status": "error", "message": f"Zotero API error: {reason}"}
    return {"status": "error", "message": "Unexpected API response"}


@mcp.tool()
def attach_file(
    parent_key: str,
    file_path: str,
    title: str = "",
) -> dict:
    """Attach a local file (PDF, spreadsheet, etc.) to an existing Zotero item.

    Uploads the file to Zotero's cloud storage via the Web API.  The local
    connector is read-only, so this is the only programmatic way to attach
    files.

    Args:
        parent_key: Zotero item key to attach the file to.
        file_path: Absolute path to the local file.
        title: Display title for the attachment (default: filename).

    Returns:
        {"status": "created"|"exists"|"error", "key": "...", "message": "..."}
    """
    import hashlib
    import mimetypes

    err = _check_credentials()
    if err:
        return {"error": err}

    fp = Path(file_path)
    if not fp.exists():
        return {"error": f"File not found: {file_path}"}

    # Verify parent exists
    r = SESSION.get(
        f"{API_BASE}/items/{parent_key}",
        headers=_zotero_headers(),
        timeout=15,
    )
    if r.status_code == 404:
        return {"error": f"Parent item {parent_key} not found"}
    r.raise_for_status()

    filename = fp.name
    content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    display_title = title or filename
    file_bytes = fp.read_bytes()
    file_size = len(file_bytes)
    file_md5 = hashlib.md5(file_bytes).hexdigest()
    file_mtime = int(fp.stat().st_mtime * 1000)

    # Step 1: create the attachment item
    payload = [{
        "itemType": "attachment",
        "parentItem": parent_key,
        "linkMode": "imported_file",
        "title": display_title,
        "contentType": content_type,
        "filename": filename,
        "tags": [],
        "relations": {},
    }]
    r = SESSION.post(
        f"{API_BASE}/items",
        json=payload,
        headers=_zotero_headers(**{"Zotero-Write-Token": uuid.uuid4().hex}),
        timeout=30,
    )
    r.raise_for_status()
    result = r.json()
    success = result.get("success", {})
    if not success:
        reason = list(result.get("failed", {}).values() or [{}])[0].get("message", "unknown")
        return {"status": "error", "message": f"Failed to create attachment: {reason}"}
    attach_key = list(success.values())[0]

    # Step 2: get upload authorization
    r = SESSION.post(
        f"{API_BASE}/items/{attach_key}/file",
        data=f"md5={file_md5}&filename={filename}&filesize={file_size}&mtime={file_mtime}",
        headers={
            "Zotero-API-Key": ZOTERO_API_KEY,
            "Content-Type": "application/x-www-form-urlencoded",
            "If-None-Match": "*",
        },
        timeout=30,
    )
    r.raise_for_status()
    auth = r.json()

    if auth.get("exists"):
        return {"status": "exists", "key": attach_key,
                "message": f"Attached {filename} to {parent_key} (content already in Zotero storage)"}

    # Step 3: upload to S3
    upload_url = auth["url"]
    prefix = auth["prefix"].encode("latin-1")
    suffix = auth["suffix"].encode("latin-1")
    upload_content_type = auth["contentType"]
    upload_key = auth["uploadKey"]

    body = prefix + file_bytes + suffix
    r = SESSION.post(
        upload_url,
        data=body,
        headers={"Content-Type": upload_content_type},
        timeout=120,
    )
    if r.status_code not in (200, 201):
        return {"status": "error", "key": attach_key,
                "message": f"S3 upload failed: HTTP {r.status_code}"}

    # Step 4: register the upload with Zotero
    r = SESSION.post(
        f"{API_BASE}/items/{attach_key}/file",
        data=f"upload={upload_key}",
        headers={
            "Zotero-API-Key": ZOTERO_API_KEY,
            "Content-Type": "application/x-www-form-urlencoded",
            "If-None-Match": "*",
        },
        timeout=30,
    )
    if r.status_code == 204:
        return {"status": "created", "key": attach_key,
                "message": f"Uploaded and attached {filename} to {parent_key}"}
    return {"status": "error", "key": attach_key,
            "message": f"Upload registration failed: HTTP {r.status_code} — {r.text[:200]}"}


@mcp.tool()
def create_collection(
    name: str,
    parent_key: str = "",
) -> dict:
    """Create a new Zotero collection.

    Args:
        name: Name for the new collection.
        parent_key: If provided, create as a sub-collection of this parent.
            Leave empty for a top-level collection.

    Returns:
        {"status": "created"|"error", "key": "...", "name": "...", "message": "..."}
    """
    err = _check_credentials()
    if err:
        return {"error": err}

    payload = [{"name": name}]
    if parent_key:
        payload[0]["parentCollection"] = parent_key

    r = SESSION.post(
        f"{API_BASE}/collections",
        json=payload,
        headers=_zotero_headers(**{"Zotero-Write-Token": uuid.uuid4().hex}),
        timeout=15,
    )
    r.raise_for_status()
    result = r.json()
    success = result.get("success", {})
    if not success:
        reason = list(result.get("failed", {}).values() or [{}])[0].get("message", "unknown")
        return {"status": "error", "message": f"Failed to create collection: {reason}"}
    coll_key = list(success.values())[0]
    return {"status": "created", "key": coll_key, "name": name,
            "message": f"Created collection '{name}' ({coll_key})"}


# ═══════════════════════════════════════════════════════════════════════════
# Entry point
# ═══════════════════════════════════════════════════════════════════════════

def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
