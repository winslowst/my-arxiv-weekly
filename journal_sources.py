"""Read-only journal & working-paper metadata sources for the weekly digest.

Fetches metadata only (title / authors / journal / DOI / date / abstract):
no full text, no bulk harvesting, no repository writes. Uses ``requests``
(already in requirements.txt) and the Python standard library only.

Sources:
  * OpenAlex             -- journal articles only (free API key recommended)
  * Crossref             -- free, zero-key; covers Elsevier, Wiley, Springer,
                            Oxford, Chicago, INFORMS, SAGE, Taylor & Francis
                            via both keyword search and curated ISSN watch
  * NBER Working Papers  -- free, zero-key; Crossref DOI prefix 10.3386 + RSS
                            abstract supplement
  * Elsevier Scopus      -- optional official API (needs ELSEVIER_API_KEY)

A failed source raises ``SourceUnavailable`` so the weekly report can skip it
and still produce the digest with the remaining sources.
"""

import logging
import re
import time
import xml.etree.ElementTree as ET
from datetime import timedelta

try:
    import requests
except ImportError:
    requests = None

OPENALEX_URL = "https://api.openalex.org/works"
CROSSREF_WORKS_URL = "https://api.crossref.org/works"
CROSSREF_JOURNAL_URL = "https://api.crossref.org/journals/%s/works"
SCOPUS_URL = "https://api.elsevier.com/content/search/scopus"
NBER_RSS_URL = "https://back.nber.org/rss/new.xml"
ARXIV_API_URL = "https://export.arxiv.org/api/query"

USER_AGENT = "my-arxiv-weekly/2.0 (https://github.com/winslowst/my-arxiv-weekly)"

TAG_RE = re.compile(r"<[^>]+>")
SPACE_RE = re.compile(r"\s+")

log = logging.getLogger(__name__)


class SourceUnavailable(Exception):
    """One data source failed; the report should skip it, not abort."""


def normalize_title(title):
    """Lowercase and strip everything but letters/digits/CJK for dedup."""
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", (title or "").lower())


def clean_text(value):
    if not value:
        return ""
    text = TAG_RE.sub(" ", str(value))
    text = (text.replace("&amp;", "&").replace("&lt;", "<")
            .replace("&gt;", ">").replace("&quot;", '"')
            .replace("&nbsp;", " ").replace("&#39;", "'"))
    return SPACE_RE.sub(" ", text).strip()


def decode_abstract(inverted_index):
    """Reconstruct plain-text abstract from OpenAlex abstract_inverted_index."""
    if not isinstance(inverted_index, dict) or not inverted_index:
        return None
    positions = []
    for word, idxs in inverted_index.items():
        if not isinstance(idxs, list):
            continue
        for pos in idxs:
            if isinstance(pos, int):
                positions.append((pos, word))
    if not positions:
        return None
    positions.sort(key=lambda pair: pair[0])
    text = clean_text(" ".join(word for _, word in positions))
    return text if len(text) >= 30 else None


def format_authors(names):
    names = [n for n in (names or []) if n]
    if not names:
        return "Unknown"
    return names[0] if len(names) == 1 else names[0] + " et.al."


def parse_date(value):
    match = re.search(r"\d{4}-\d{2}-\d{2}", str(value or ""))
    return match.group(0) if match else None


def clean_doi(value):
    match = re.search(r"10\.\d{4,9}/\S+", str(value or ""))
    return match.group(0).rstrip(".,);").lower() if match else None


def dedup_key(record):
    """DOI wins, then arXiv id, then a normalized title."""
    doi = (record.get("doi") or "").lower()
    if doi:
        return "doi:" + doi
    arxiv_id = (record.get("arxiv_id") or "").lower()
    if arxiv_id:
        return "arxiv:" + arxiv_id
    return "title:" + normalize_title(record.get("title"))


def make_record(source, topic, title, authors, date_str, date_basis, url,
                journal=None, doi=None, arxiv_id=None, code_url=None,
                abstract=None, publisher=None, is_core_journal=False):
    record = {
        "source": source,
        "topic": topic,
        "title": clean_text(title or ""),
        "authors": authors,
        "date": date_str,
        "date_basis": date_basis,
        "journal": clean_text(journal) if journal else None,
        "publisher": clean_text(publisher) if publisher else None,
        "doi": doi,
        "arxiv_id": arxiv_id,
        "code_url": code_url,
        "abstract": clean_text(abstract) if abstract else None,
        "is_core_journal": bool(is_core_journal),
        "url": url or ("https://doi.org/" + doi if doi else ""),
    }
    record["dedup_key"] = dedup_key(record)
    return record


def _window_filter(start, end):
    """OpenAlex / Crossref date filters are inclusive; the report window is not."""
    return start.isoformat(), (end - timedelta(days=1)).isoformat()


def _get_json(url, params=None, headers=None, timeout=20, retries=3, source_name="API"):
    if requests is None:
        raise SourceUnavailable("requests is not installed (pip install -r requirements.txt)")
    hdrs = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if headers:
        hdrs.update(headers)
    response = None
    for attempt in range(retries):
        try:
            response = requests.get(url, params=params, headers=hdrs, timeout=timeout)
        except requests.RequestException as exc:
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise SourceUnavailable("%s request failed (%s)" % (source_name, type(exc).__name__)) from None
        if response.status_code in (429, 500, 502, 503, 504) and attempt < retries - 1:
            try:
                delay = min(float(response.headers.get("Retry-After", 2 * (attempt + 1))), 10.0)
            except (TypeError, ValueError):
                delay = 2.0 * (attempt + 1)
            time.sleep(delay)
            continue
        break
    if response is None:
        raise SourceUnavailable("%s no response" % source_name)
    if response.status_code == 429:
        raise SourceUnavailable("%s rate limited (HTTP 429)" % source_name)
    if response.status_code >= 400:
        raise SourceUnavailable("%s HTTP %s" % (source_name, response.status_code))
    try:
        return response.json()
    except ValueError:
        raise SourceUnavailable("%s returned non-JSON" % source_name) from None


def _crossref_authors(item):
    names = []
    for author in item.get("author") or []:
        given = (author.get("given") or "").strip()
        family = (author.get("family") or "").strip()
        full = (given + " " + family).strip() or (author.get("name") or "").strip()
        if full:
            names.append(full)
    return format_authors(names)


def _crossref_created_date(item):
    created = item.get("created") or {}
    date_str = parse_date(created.get("date-time"))
    if date_str:
        return date_str
    parts = (created.get("date-parts") or [[]])[0]
    if len(parts) >= 3:
        return "%04d-%02d-%02d" % (parts[0], parts[1], parts[2])
    return None


def _crossref_item_to_record(item, source, topic, start, end,
                             fallback_journal=None, fallback_publisher=None,
                             is_core_journal=False):
    date_str = _crossref_created_date(item)
    if not date_str or not (start.isoformat() <= date_str < end.isoformat()):
        return None
    titles = item.get("title") or []
    title = clean_text(titles[0]) if titles else ""
    if not title:
        return None
    containers = item.get("container-title") or []
    journal = clean_text(containers[0]) if containers else fallback_journal
    publisher = clean_text(item.get("publisher")) or fallback_publisher
    doi = clean_doi(item.get("DOI"))
    url = ("https://doi.org/" + doi) if doi else (item.get("URL") or "")
    abstract = clean_text(item.get("abstract"))
    if abstract.lower().startswith("abstract "):
        abstract = abstract[9:].strip()
    if len(abstract) < 30:
        abstract = None
    return make_record(
        source, topic, title, _crossref_authors(item),
        date_str, "created", url,
        journal=journal, doi=doi, abstract=abstract,
        publisher=publisher, is_core_journal=is_core_journal,
    )


def fetch_openalex(query, start, end, topic, api_key=None,
                   max_results=30, timeout=20, only_journal_articles=True):
    """Search OpenAlex works published inside [start, end)."""
    if end <= start:
        return []
    from_date, to_date = _window_filter(start, end)
    filters = [
        "from_publication_date:%s" % from_date,
        "to_publication_date:%s" % to_date,
    ]
    if only_journal_articles:
        filters.extend(["type:article", "primary_location.source.type:journal"])
    params = {
        "search": query,
        "filter": ",".join(filters),
        "per_page": max(1, min(int(max_results), 100)),
        "sort": "relevance_score:desc",
    }
    if api_key:
        # never log params: they may contain the api key
        params["api_key"] = api_key
    payload = _get_json(OPENALEX_URL, params=params, timeout=timeout, source_name="OpenAlex")

    records = []
    for work in payload.get("results", []) or []:
        date_str = parse_date(work.get("publication_date"))
        if not date_str or not (start.isoformat() <= date_str < end.isoformat()):
            continue
        location = work.get("primary_location") or {}
        src = location.get("source") or {}
        journal = src.get("display_name")
        publisher = src.get("host_organization_name")
        authors = [(a.get("author") or {}).get("display_name")
                   for a in (work.get("authorships") or [])]
        doi = clean_doi(work.get("doi"))
        url = (("https://doi.org/" + doi) if doi
               else (location.get("landing_page_url") or work.get("id") or ""))
        abstract = decode_abstract(work.get("abstract_inverted_index"))
        records.append(make_record(
            "openalex", topic, work.get("title") or work.get("display_name"),
            format_authors(authors), date_str, "publication_date", url,
            journal=journal, doi=doi, abstract=abstract, publisher=publisher))
    return records


def fetch_crossref_keyword(query, start, end, topic, max_results=30, timeout=20):
    """Search Crossref journal articles registered inside [start, end)."""
    if end <= start:
        return []
    from_date, to_date = _window_filter(start, end)
    params = {
        "query.bibliographic": query,
        "filter": "from-created-date:%s,until-created-date:%s,type:journal-article" % (from_date, to_date),
        "rows": max(1, min(int(max_results), 100)),
        "sort": "relevance",
        "order": "desc",
    }
    payload = _get_json(CROSSREF_WORKS_URL, params=params, timeout=timeout, source_name="Crossref")
    records = []
    for item in (payload.get("message") or {}).get("items") or []:
        rec = _crossref_item_to_record(item, "crossref", topic, start, end)
        if rec:
            records.append(rec)
    return records


def fetch_crossref_journal(issn, journal_name, start, end, topic,
                           publisher=None, max_results=30, timeout=20):
    """Fetch new DOI-registered articles from a specific journal ISSN via Crossref."""
    if end <= start:
        return []
    from_date, to_date = _window_filter(start, end)
    url = CROSSREF_JOURNAL_URL % issn
    params = {
        "filter": "from-created-date:%s,until-created-date:%s,type:journal-article" % (from_date, to_date),
        "rows": max(1, min(int(max_results), 100)),
        "sort": "created",
        "order": "desc",
    }
    payload = _get_json(url, params=params, timeout=timeout, source_name="Crossref(%s)" % issn)
    records = []
    for item in (payload.get("message") or {}).get("items") or []:
        rec = _crossref_item_to_record(
            item, "crossref", topic, start, end,
            fallback_journal=journal_name,
            fallback_publisher=publisher,
            is_core_journal=True,
        )
        if rec:
            records.append(rec)
    return records


def fetch_crossref_journals_batch(journal_cfgs, start, end, topic,
                                  max_results=100, timeout=20):
    """Fetch new DOI-registered articles for multiple ISSNs in one Crossref call.

    Crossref treats repeated ``issn:`` filter values as logical OR, turning 29
    per-journal calls into a handful of fast requests while preserving exact
    journal metadata.
    """
    if end <= start or not journal_cfgs:
        return []
    from_date, to_date = _window_filter(start, end)
    issn_map = {}
    filter_parts = []
    for cfg in journal_cfgs:
        issn = (cfg.get("issn") or "").strip()
        if not issn:
            continue
        filter_parts.append("issn:" + issn)
        issn_map[issn.lower()] = cfg
    if not filter_parts:
        return []
    filter_parts.extend([
        "from-created-date:" + from_date,
        "until-created-date:" + to_date,
        "type:journal-article",
    ])
    params = {
        "filter": ",".join(filter_parts),
        "rows": max(1, min(int(max_results), 100)),
        "sort": "created",
        "order": "desc",
    }
    payload = _get_json(CROSSREF_WORKS_URL, params=params, timeout=timeout,
                        source_name="Crossref(journals:%s)" % topic)
    records = []
    for item in (payload.get("message") or {}).get("items") or []:
        matched_cfg = None
        for raw_issn in (item.get("ISSN") or []):
            if str(raw_issn).lower() in issn_map:
                matched_cfg = issn_map[str(raw_issn).lower()]
                break
        rec = _crossref_item_to_record(
            item, "crossref", topic, start, end,
            fallback_journal=(matched_cfg or {}).get("name"),
            fallback_publisher=(matched_cfg or {}).get("publisher"),
            is_core_journal=True,
        )
        if rec:
            rec["_require_gate"] = bool((matched_cfg or {}).get("require_gate", False))
            records.append(rec)
    return records


def _fetch_nber_rss_abstracts(timeout=15):
    """Best-effort map of normalized NBER title / paper id -> abstract from official RSS."""
    if requests is None:
        return {}
    try:
        resp = requests.get(NBER_RSS_URL, timeout=timeout, headers={"User-Agent": USER_AGENT})
        if resp.status_code != 200:
            return {}
        root = ET.fromstring(resp.text)
    except Exception:
        return {}
    out = {}
    for item in root.findall(".//item"):
        raw_title = item.findtext("title") or ""
        title_only = raw_title.split(" -- by ")[0].strip()
        desc = clean_text(item.findtext("description") or "")
        link = (item.findtext("link") or "").strip()
        if len(desc) >= 30:
            if title_only:
                out[normalize_title(title_only)] = desc
            m = re.search(r"/w(\d+)", link)
            if m:
                out["w" + m.group(1)] = desc
    return out


def fetch_nber(start, end, topic_gates, max_results=120, timeout=20):
    """Fetch NBER working papers registered in [start, end) via Crossref prefix 10.3386."""
    if end <= start:
        return []
    from_date, to_date = _window_filter(start, end)
    params = {
        "filter": "prefix:10.3386,from-created-date:%s,until-created-date:%s" % (from_date, to_date),
        "rows": max(1, min(int(max_results), 200)),
        "sort": "created",
        "order": "desc",
    }
    payload = _get_json(CROSSREF_WORKS_URL, params=params, timeout=timeout, source_name="NBER")
    rss_abstracts = _fetch_nber_rss_abstracts(timeout=min(timeout, 15))

    records = []
    for item in (payload.get("message") or {}).get("items") or []:
        date_str = _crossref_created_date(item)
        if not date_str or not (start.isoformat() <= date_str < end.isoformat()):
            continue
        titles = item.get("title") or []
        title = clean_text(titles[0]) if titles else ""
        if not title:
            continue
        doi = clean_doi(item.get("DOI"))
        abstract = clean_text(item.get("abstract"))
        if len(abstract) < 30:
            paper_num = None
            if doi:
                m = re.search(r"10\.3386/(w\d+)", doi)
                if m:
                    paper_num = m.group(1)
            abstract = (rss_abstracts.get(paper_num)
                        or rss_abstracts.get(normalize_title(title))
                        or None)

        haystack = (title + " " + (abstract or "")).lower()
        best_topic, best_score = None, 0
        for topic, gate_words in (topic_gates or {}).items():
            title_l = title.lower()
            score = sum(3 for kw in gate_words if kw in title_l)
            if abstract:
                score += sum(1 for kw in gate_words if kw in haystack)
            if score > best_score:
                best_topic, best_score = topic, score
        if not best_topic or best_score < 3:
            continue

        url = ("https://doi.org/" + doi) if doi else (item.get("URL") or "")
        records.append(make_record(
            "nber", best_topic, title, _crossref_authors(item),
            date_str, "created", url,
            journal="NBER Working Paper", doi=doi, abstract=abstract,
            publisher="NBER", is_core_journal=True,
        ))
    return records


def fetch_elsevier(query, start, end, topic, api_key=None,
                   max_results=25, timeout=20, view=""):
    """Search Elsevier Scopus metadata inside [start, end).

    Uses the official Scopus Search API with ``X-ELS-APIKey``. Free keys support
    the default view (bibliographic metadata without abstracts); institutional
    keys return richer metadata. Gracefully skips when no API key is set.
    """
    if not api_key:
        raise SourceUnavailable("ELSEVIER_API_KEY not set")
    if end <= start:
        return []
    min_year = start.year - 1
    params = {
        "query": 'TITLE-ABS-KEY("%s") AND PUBYEAR > %d' % (query, min_year - 1),
        "count": max(1, min(int(max_results), 100)),
        "sort": "-coverDate",
    }
    if view:
        params["view"] = view
    headers = {"X-ELS-APIKey": api_key, "Accept": "application/json"}
    payload = _get_json(SCOPUS_URL, params=params, headers=headers,
                        timeout=timeout, source_name="Elsevier Scopus")

    records = []
    entries = (payload.get("search-results") or {}).get("entry") or []
    for entry in entries:
        if entry.get("error"):
            continue
        date_str = parse_date(entry.get("prism:coverDate"))
        if not date_str or not (start.isoformat() <= date_str < end.isoformat()):
            continue
        doi = clean_doi(entry.get("prism:doi"))
        url = ("https://doi.org/" + doi) if doi else (entry.get("prism:url") or "")
        abstract = clean_text(entry.get("dc:description"))
        if len(abstract) < 30:
            abstract = None
        records.append(make_record(
            "elsevier", topic, entry.get("dc:title"),
            format_authors([entry.get("dc:creator")]), date_str, "coverDate", url,
            journal=entry.get("prism:publicationName"), doi=doi,
            abstract=abstract, publisher="Elsevier"))
    return records


def enrich_abstracts_openalex(records, api_key=None, timeout=20):
    """Batch-enrich missing abstracts for records with DOIs via OpenAlex."""
    if requests is None:
        return 0
    targets = [r for r in records if not r.get("abstract") and r.get("doi")]
    if not targets:
        return 0
    by_doi = {}
    for rec in targets:
        by_doi.setdefault(rec["doi"].lower(), []).append(rec)
    dois = list(by_doi.keys())
    filled = 0
    for i in range(0, len(dois), 25):
        batch = dois[i:i + 25]
        doi_filter = "|".join("https://doi.org/" + d for d in batch)
        params = {
            "filter": "doi:" + doi_filter,
            "per_page": len(batch),
            "select": "doi,abstract_inverted_index",
        }
        if api_key:
            params["api_key"] = api_key
        try:
            payload = _get_json(OPENALEX_URL, params=params, timeout=timeout,
                                retries=2, source_name="OpenAlex enrich")
        except SourceUnavailable as exc:
            log.warning("abstract enrichment skipped for batch: %s", exc)
            continue
        for work in payload.get("results") or []:
            doi = clean_doi(work.get("doi"))
            abs_text = decode_abstract(work.get("abstract_inverted_index"))
            if doi and abs_text and doi in by_doi:
                for rec in by_doi[doi]:
                    if not rec.get("abstract"):
                        rec["abstract"] = abs_text
                        filled += 1
        time.sleep(0.2)
    return filled


def enrich_abstracts_arxiv(records, timeout=20):
    """Batch-fetch abstracts for selected arXiv records via arXiv Atom API."""
    if requests is None:
        return 0
    targets = [r for r in records if not r.get("abstract") and r.get("arxiv_id")]
    if not targets:
        return 0
    by_id = {}
    for rec in targets:
        by_id.setdefault(rec["arxiv_id"].lower(), []).append(rec)
    ids = list(by_id.keys())
    filled = 0
    ns = {"atom": "http://www.w3.org/2005/Atom"}
    for i in range(0, len(ids), 40):
        batch = ids[i:i + 40]
        try:
            resp = requests.get(
                ARXIV_API_URL,
                params={"id_list": ",".join(batch), "max_results": len(batch)},
                headers={"User-Agent": USER_AGENT},
                timeout=timeout,
            )
            if resp.status_code != 200:
                continue
            root = ET.fromstring(resp.text)
        except Exception as exc:
            log.warning("arXiv abstract enrichment failed: %s", type(exc).__name__)
            continue
        for entry in root.findall("atom:entry", ns):
            raw_id = entry.findtext("atom:id", "", ns)
            m = re.search(r"abs/([^v\s]+)", raw_id)
            if not m:
                continue
            aid = m.group(1).lower()
            summary = clean_text(entry.findtext("atom:summary", "", ns))
            if aid in by_id and len(summary) >= 30:
                for rec in by_id[aid]:
                    if not rec.get("abstract"):
                        rec["abstract"] = summary
                        filled += 1
        time.sleep(0.5)
    return filled
