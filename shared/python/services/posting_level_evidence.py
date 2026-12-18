"""Posting-specific qualifications. Never reuse these across identical teasers.

The reader is pure. It accepts a provider's detail text, or a reviewed excerpt
from the same requisition for a guarded backfill. A level is not a full JD.
"""
import re
from datetime import timezone
from urllib.parse import urlsplit

_BOARDS = {
    "eightfold-microsoft": "apply.careers.microsoft.com",
    "oracle_orc-eeho-cx_1": "eeho.fa.us2.oraclecloud.com",
    "job_sitemap-asml": "www.asml.com",
    "careers_page-axqcap-com": "axqcap.com",
    "careers_page-deel-com": "jobs.deel.com",
    "careers_page-luxoft-com": "career.luxoft.com",
    "icims-careers-steampunk": "careers-steampunk.icims.com",
}
_STEAMPUNK = {
    "drupal developer": r"(?<!\d)(\d{1,2})\+? years of experience with software development",
    "full stack developer": r"(?<!\d)(\d{1,2})\+? years of relevant experience",
    "mulesoft developer": r"(?<!\d)(\d{1,2})\+? years of experience with the mulesoft platform",
    "salesforce application developer": r"(?<!\d)(\d{1,2})\+? years of experience(?!\s+(?:with|in|developing)\b)",
}
_CONFLICT = re.compile(r"\b(?:equivalent combination|in lieu of|do not apply|test requisition|"
                       r"multiple (?:seniority )?levels|instead of (?:a degree|experience))\b", re.I)


def _statement(board, title, text):
    """Return the actual words, band (if explicit), years and requisition."""
    if _CONFLICT.search(text):
        return
    if board == "eightfold-microsoft":
        if (title.startswith("software engineer") and
                set(re.findall(r"\bIC\d+\b", text, re.I)) == {"IC2"}):
            m = re.search(r"Software Engineering IC2\s*[-–—]\s*The typical base pay range for this role", text)
            if m:
                return m[0], "entry", None, None
    elif board == "oracle_orc-eeho-cx_1":
        if re.search(r"\bsoftware engineer\s*[-–]\s*fresh graduated$", title):
            return title, "entry", None, None
    elif board == "careers_page-axqcap-com":
        m = re.search(r"欢迎应届毕业生及处于职业早期的候选人申请[，,]相关行业经验为加分项", text)
        if m and title.startswith("quantitative developer"):
            return m[0], "entry", None, None
    elif board == "job_sitemap-asml":
        m = re.search(r"\bWork experience\s+(\d{1,2})[-–](\d{1,2}) years?\b", text)
        if m and "software engineer" in title and "Technical field Software" in text:
            from services.fit_score import _level_from_years
            lo, hi = int(m[1]), int(m[2])
            if 0 < lo <= hi <= 30 and _level_from_years(lo) == _level_from_years(hi):
                return m[0], None, lo, None
    elif board == "careers_page-luxoft-com":
        ids = set(re.findall(r"\bReq\.\s*(VR-\d+)\b", text))
        m = re.search(r"\bRequires a bachelor['’]s degree[^.;]{0,115}? and (\d{1,2}) years? of experience\b", text, re.I)
        if len(ids) == 1 and m and "developer" in title:
            return m[0], None, int(m[1]), ids.pop()
    elif board == "careers_page-deel-com" and "backend engineer" in title:
        m = re.search(r"\bat least (\d{1,2})\+? years of experience (?:as a software engineer|"
                      r"shipping production systems)\b", text, re.I)
        if m and not re.search(r"preferred|nice to have", text[:m.start()], re.I):
            return m[0], None, int(m[1]), None
    elif board == "icims-careers-steampunk" and title in _STEAMPUNK:
        parts = re.split(r"\bQualifications\b", text, maxsplit=1, flags=re.I)
        if len(parts) != 2:
            return
        required = re.split(r"\b(?:preferred|nice to have)\b", parts[1], 1, flags=re.I)[0]
        matches = list(re.finditer(_STEAMPUNK[title], required, re.I))
        if len(matches) == 1:
            return matches[0][0], None, int(matches[0][1]), None


def read(doc, body):
    board, _, rid = (doc.get("source_job_id") or "").partition(":")
    if board not in _BOARDS or not rid:
        return
    try:
        url = urlsplit(doc["canonical_url"])
    except ValueError:
        return
    if url.scheme != "https" or url.hostname != _BOARDS[board]:
        return
    path = url.path.rstrip("/")
    if board == "icims-careers-steampunk":
        if not path.startswith(f"/jobs/{rid}/"):
            return
    elif board == "job_sitemap-asml":
        if not path.endswith("-" + rid.lower().replace("-", "")):
            return
    elif board == "careers_page-deel-com":
        if path != f"/deel/job-details/{rid}/application":
            return
    elif path.split("/")[-1].replace(".", "-") != rid:
        return
    title = doc["title_raw"].lower().strip()
    result = _statement(board, title, " ".join(body.split()))
    if not result:
        return
    quote, level, years, req = result
    if years is not None:
        if not 1 <= years <= 20:
            return
        from services.fit_score import _level_from_years
        level = _level_from_years(years)
    # The non-IT degree route mentions two years. Both routes still
    # require the three years on the platform in the next bullet.
    education_route = (board == "icims-careers-steampunk" and title == "mulesoft developer"
                       and years == 3 and doc.get("seniority") == "entry"
                       and re.search(r"2\s+years\s+related IT experience", body, re.I))
    if not education_route and doc.get("seniority") not in (None, "unknown", level):
        return
    return {"level": level, "years": years, "quote": quote, "requisition": req,
            "content_hash": doc["content_hash"], "url": doc["canonical_url"],
            "title": doc["title_raw"], "source_job_id": doc["source_job_id"]}


def current(doc):
    e = doc.get("level_evidence") or {}
    if (e and e.get("content_hash") == doc.get("content_hash") and e.get("url") == doc.get("canonical_url")
            and e.get("title") == doc.get("title_raw") and e.get("source_job_id") == doc.get("source_job_id")):
        return e


def enrich_profile(doc, stored):
    """Reapply same-posting evidence to a fresh parse, keeping stronger requirements."""
    e = current(doc)
    if not e:
        return
    if (stored["required_years"] == 2 and e["years"] == 3
            and doc["source_job_id"].startswith("icims-careers-steampunk:")
            and doc["title_raw"].lower() == "mulesoft developer"
            and stored["job_level"] in (None, "entry")):
        # Two years applies only to the non-IT degree route.
        stored["required_years"] = stored["job_level"] = None
    if stored["job_level"] not in (None, e["level"]):
        return
    stored["job_level"] = e["level"]
    if e["years"] is not None and stored["required_years"] is None:
        stored["required_years"] = e["years"]
        stored["jd"].setdefault("experience", {})["min_years"] = e["years"]


def plan(doc, body, now):
    """Build a compare-and-set patch for an active, unclassified posting."""
    from services import job_inventory_service as inv
    tech = doc.get("tech") or {}
    r = doc.get("requirements") or {}
    expiry = doc.get("expire_at")
    if (doc.get("status") != "active" or doc.get("seniority") != "unknown"
            or tech.get("seniority") not in (None, "unknown")
            or "software_engineering" not in (tech.get("role_families") or [])
            or r.get("job_level") or r.get("required_years") is not None
            or current(doc) or (expiry and expiry.replace(tzinfo=timezone.utc) <= now)):
        return
    if r and (r.get("source_content_hash") != doc["content_hash"]
              or r.get("extractor_version") != inv.EXTRACTOR_VERSION):
        return
    e = read(doc, body)
    if not e:
        return
    band, years = e["level"], e["years"]
    exp = (r.get("jd") or {}).get("experience") or {}
    if (tech.get("required_years_min") not in (None, years)
            or exp.get("min_years") not in (None, years) or exp.get("max_years") is not None):
        return
    where = {k: doc.get(k) for k in (
        "_id", "job_id", "source", "source_job_id", "employer_name", "title_raw", "canonical_url",
        "status", "seniority", "posted_at", "first_seen_at", "body_state", "content_hash", "description_ref", "pinned", "expire_at",
        "level_evidence", "requirements", "tech")}
    patch = {"seniority": band, "tech.seniority": band, "level_evidence": e, "updated_at": now}
    if r:
        patch["requirements.job_level"] = band
    if years is not None:
        patch["tech.required_years_min"] = years
        if r:
            patch["requirements.required_years"] = years
            patch["requirements.jd.experience.min_years"] = years
    if expiry and not doc.get("pinned"):
        patch["expire_at"] = inv.retention_expiry(doc.get("posted_at") or doc.get("first_seen_at"), now, band)
    return where, patch
